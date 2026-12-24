"""Occurrence quality-control pipeline.

Every record ends with qc_status VALID / QUESTIONABLE / EXCLUDED and the list of reasons.
Nothing is deleted: EXCLUDED records stay visible (greyed) in the UI and in exports.

Checks are inspired by CoordinateCleaner (Zizka et al. 2019, Methods Ecol Evol 10:744) and
GBIF interpretation flags (https://gbif.github.io/gbif-api/apidocs/org/gbif/api/vocabulary/OccurrenceIssue.html).
Reference-layer tests (offline, see services/gazetteer.py). Each is reported in the summary as run / NOT RUN:
- country: country of the nearest GeoNames place (≥1000 inhabitants). Fills the country of records that have
  none (e.g. iNaturalist) and flags a mismatch with the reported country as QUESTIONABLE (nearest place is not a
  border polygon, so it can be wrong near borders; never EXCLUDED on this alone).
- centroid: GBIF's distanceFromCentroidInMeters (GBIF centroid catalogue of countries and provinces); records
  within `centroid_m` are QUESTIONABLE. Only GBIF records carry this field.
- capital: within `capital_km` of the GeoNames point of a national capital → QUESTIONABLE. CoordinateCleaner
  uses 10 km; 1 km is used here so genuine urban records are not mass-flagged. Records whose reported
  uncertainty is small (< 100 m, i.e. a GPS fix) are not flagged.
- sea: the point and its 8 neighbouring 1-km cells are all ocean in the GLOBE land mask → QUESTIONABLE
  (coastal records are not flagged). If most records fall at sea the taxon is treated as marine and the test is
  not applied.
- institution (records at herbaria/museums/zoos): NOT RUN — no offline institution gazetteer is bundled.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .geo import haversine_km
from .types import OccurrenceRecord

ORDER = {"VALID": 0, "QUESTIONABLE": 1, "EXCLUDED": 2}
RANK_LEVEL = {"kingdom": 0, "phylum": 1, "class": 2, "order": 3, "family": 4, "genus": 5, "species": 6,
              "subspecies": 7, "variety": 7, "form": 7, "hybrid": 6, "complex": 5.5, "section": 5.5}

GBIF_EXCLUDE = {
    "ZERO_COORDINATE": "GBIF flag ZERO_COORDINATE",
    "COORDINATE_INVALID": "GBIF flag COORDINATE_INVALID",
    "COORDINATE_OUT_OF_RANGE": "GBIF flag COORDINATE_OUT_OF_RANGE",
    "COUNTRY_COORDINATE_MISMATCH": "coordinates fall outside the reported country (GBIF flag)",
}
GBIF_QUESTION = {
    "PRESUMED_SWAPPED_COORDINATE": "GBIF had to swap lat/lon (presumed error)",
    "PRESUMED_NEGATED_LATITUDE": "GBIF negated latitude (presumed error)",
    "PRESUMED_NEGATED_LONGITUDE": "GBIF negated longitude (presumed error)",
    "TAXON_MATCH_FUZZY": "fuzzy taxonomic name match (GBIF)",
    "TAXON_MATCH_HIGHERRANK": "name only matched at a higher rank (GBIF)",
    "COORDINATE_REPROJECTION_FAILED": "coordinate reprojection failed (GBIF)",
}


@dataclass
class QCConfig:
    # Target taxon per source prefix, e.g. {"inat": "inat:48662", "gbif": "gbif:2435099"}
    target_keys: dict[str, str] = field(default_factory=dict)
    target_rank: Optional[str] = None
    expected_countries: list[str] = field(default_factory=list)  # ISO-2; empty = not checked
    max_uncertainty_m: float = 10_000  # > → EXCLUDED
    warn_uncertainty_m: float = 2_000  # > → QUESTIONABLE
    min_decimals: int = 2
    outlier_multiplier: float = 5.0
    outlier_min_records: int = 7
    thin_res_deg: Optional[float] = None
    country_check: bool = True
    centroid_m: float = 1000
    capital_km: float = 1.0
    sea_check: bool = True


def _decimals(x: float) -> int:
    s = repr(float(x))
    if "e" in s:
        return 6
    return len(s.split(".")[1].rstrip("0")) if "." in s else 0


def _flag(rec: OccurrenceRecord, status: str, reason: str):
    if ORDER[status] > ORDER[rec.qc_status]:
        rec.qc_status = status
    if reason not in rec.qc_reasons:
        rec.qc_reasons.append(f"[{status}] {reason}")


def run_qc(records: list[OccurrenceRecord], cfg: QCConfig) -> dict:
    today = dt.date.today().isoformat()
    for r in records:
        r.qc_status, r.qc_reasons, r.duplicate_of, r.thinned = "VALID", [], None, False

        # --- coordinates ---
        if r.lat is None or r.lon is None:
            _flag(r, "EXCLUDED", "missing coordinates")
            continue
        if not (-90 <= r.lat <= 90 and -180 <= r.lon <= 180):
            _flag(r, "EXCLUDED", "impossible coordinates (out of range)")
            continue
        if r.lat == 0 and r.lon == 0:
            _flag(r, "EXCLUDED", "coordinates 0,0")
        elif r.lat == 0 or r.lon == 0:
            _flag(r, "QUESTIONABLE", "latitude or longitude exactly 0")
        if r.lat == r.lon:
            _flag(r, "QUESTIONABLE", "latitude equals longitude (possible data-entry error)")
        dec = min(_decimals(r.lat), _decimals(r.lon))
        if dec == 0:
            _flag(r, "EXCLUDED", "integer-degree coordinates (very low precision)")
        elif dec < cfg.min_decimals:
            _flag(r, "QUESTIONABLE", f"low coordinate precision ({dec} decimal place)")
        for issue in r.issues:
            if issue in GBIF_EXCLUDE:
                _flag(r, "EXCLUDED", GBIF_EXCLUDE[issue])
            elif issue in GBIF_QUESTION:
                _flag(r, "QUESTIONABLE", GBIF_QUESTION[issue])
        if r.uncertainty_m is not None:
            if r.uncertainty_m > cfg.max_uncertainty_m:
                _flag(r, "EXCLUDED", f"coordinate uncertainty {r.uncertainty_m:.0f} m > {cfg.max_uncertainty_m:.0f} m")
            elif r.uncertainty_m > cfg.warn_uncertainty_m:
                _flag(r, "QUESTIONABLE", f"coordinate uncertainty {r.uncertainty_m:.0f} m")
        if r.coordinates_obscured:
            _flag(r, "QUESTIONABLE", "coordinates obscured by source (~0.2° cell); unsuitable for fine-scale models")

        # --- record nature ---
        if r.captive_or_cultivated:
            _flag(r, "EXCLUDED", "captive / cultivated / living specimen")
        if r.basis_of_record == "FOSSIL_SPECIMEN":
            _flag(r, "EXCLUDED", "fossil specimen")
        if r.event_date and r.event_date[:10] > today:
            _flag(r, "QUESTIONABLE", "event date in the future")

        # --- identification / taxonomy ---
        if r.quality_grade == "casual":
            _flag(r, "EXCLUDED", "iNaturalist 'casual' grade (missing evidence/date/location, or captive)")
        elif r.quality_grade == "needs_id":
            _flag(r, "QUESTIONABLE", "identification not yet community-supported (iNaturalist 'needs ID')")
        tk = cfg.target_keys.get(r.source_prefix)
        if tk and r.taxon_ancestor_keys:
            if tk not in r.taxon_ancestor_keys:
                _flag(r, "EXCLUDED", f"record taxon '{r.scientific_name}' is not within the target taxon")
        if cfg.target_rank and r.taxon_rank:
            if RANK_LEVEL.get(r.taxon_rank, 9) < RANK_LEVEL.get(cfg.target_rank, 0):
                _flag(r, "QUESTIONABLE", f"identified only to {r.taxon_rank}")

    tests: list[dict] = []
    tests.append(_country_check(records) if cfg.country_check else _test("country", False, "disabled"))
    tests.append(_centroid_check(records, cfg))
    tests.append(_capital_check(records, cfg))
    tests.append(_sea_check(records) if cfg.sea_check else _test("sea", False, "disabled"))
    tests.append(_test("institution", False, "no offline gazetteer of herbaria/museums/zoos is bundled; check "
                                             "specimen records at institution coordinates manually"))
    if cfg.expected_countries:
        exp = {c.upper() for c in cfg.expected_countries}
        n = 0
        for r in records:
            cc = r.country_code or r.derived_country_code
            if r.lat is not None and cc and cc.upper() not in exp:
                _flag(r, "QUESTIONABLE", f"outside expected countries ({cc})")
                n += 1
        tests.append(_test("expected_countries", True, f"{n} records outside {sorted(exp)}"))
    else:
        tests.append(_test("expected_countries", False, "no expected countries set"))
    summary_notes = [t["note"] for t in tests]

    _mark_duplicates(records)
    _mark_outliers(records, cfg)
    if cfg.thin_res_deg:
        _thin(records, cfg.thin_res_deg)
    out = summarise(records, summary_notes)
    out["tests"] = tests
    out["tests_not_run"] = [t["test"] for t in tests if not t["run"]]
    return out


def _test(name: str, run: bool, detail: str) -> dict:
    return {"test": name, "run": run, "detail": detail,
            "note": f"{name} test: {detail}" if run else f"{name} test NOT RUN: {detail}"}


def _active(records):
    return [r for r in records if r.lat is not None and r.lon is not None and r.qc_status != "EXCLUDED"]


def _centroid_check(records, cfg: QCConfig) -> dict:
    gb = [r for r in _active(records) if r.source == "gbif"]
    n = 0
    for r in gb:
        if r.distance_from_centroid_m is not None and r.distance_from_centroid_m <= cfg.centroid_m:
            n += 1
            _flag(r, "QUESTIONABLE", f"within {r.distance_from_centroid_m:.0f} m of a country/province centroid "
                                     "(GBIF centroid catalogue): possibly georeferenced to the centroid")
    others = len(_active(records)) - len(gb)
    detail = f"{len(gb)} GBIF records checked (≤ {cfg.centroid_m:.0f} m), {n} flagged"
    if others:
        detail += f"; {others} non-GBIF records not checked (field only provided by GBIF)"
    return _test("centroid", True, detail) if gb else _test("centroid", False, "no GBIF records to check")


def _capital_check(records, cfg: QCConfig) -> dict:
    from .gazetteer import capitals
    from .geo import haversine_km as hk

    caps = capitals()
    if caps is None:
        return _test("capital", False, "capitals table missing")
    iso, name, clat, clon = caps
    pts = _active(records)
    n = 0
    for r in pts:
        d = hk(r.lat, r.lon, clat, clon)
        i = int(np.argmin(d))
        if d[i] <= cfg.capital_km and not (r.uncertainty_m is not None and r.uncertainty_m < 100):
            n += 1
            _flag(r, "QUESTIONABLE", f"within {d[i] * 1000:.0f} m of the capital {name[i]} ({iso[i]}): possibly "
                                     "georeferenced to the capital, or a genuine urban record")
    return _test("capital", True, f"{len(pts)} records checked (≤ {cfg.capital_km:g} km of {len(iso)} national "
                                  f"capitals), {n} flagged")


def _sea_check(records) -> dict:
    from .gazetteer import ocean_within

    pts = _active(records)
    if not pts:
        return _test("sea", False, "no records with coordinates")
    sea = ocean_within([r.lat for r in pts], [r.lon for r in pts])
    if sea is None:
        return _test("sea", False, "land mask not installed (scripts/build_land_mask.py)")
    frac = float(sea.mean())
    if frac > 0.5:
        return _test("sea", True, f"{sea.sum()} of {len(pts)} records at sea (>50%): taxon treated as marine, "
                                  "nothing flagged")
    for r, s_ in zip(pts, sea):
        if s_:
            _flag(r, "QUESTIONABLE", "in the sea, >1 km from the coast (GLOBE 1-km land mask): coordinate error, or "
                                     "a marine/at-sea record")
    return _test("sea", True, f"{len(pts)} records checked, {int(sea.sum())} at sea >1 km offshore flagged")


def _country_check(records: list[OccurrenceRecord]) -> dict:
    from .gazetteer import nearest_country

    pts = _active(records)
    if not pts:
        return _test("country", False, "no records with coordinates")
    ccs = nearest_country([r.lat for r in pts], [r.lon for r in pts])
    if ccs is None:
        return _test("country", False, "GeoNames table (reverse_geocoder package) not installed")
    mism = filled = 0
    for r, cc in zip(pts, ccs):
        r.derived_country_code = cc
        if not cc:
            continue
        if not r.country_code:
            filled += 1
        elif r.source == "gbif":
            # GBIF already tests the reported country against country polygons (COUNTRY_COORDINATE_MISMATCH,
            # handled above); nearest-place gives false mismatches along borders such as the Andes (CL/AR).
            continue
        elif r.country_code.upper() != cc.upper():
            mism += 1
            _flag(r, "QUESTIONABLE", f"reported country {r.country_code} but nearest GeoNames place is in "
                                     f"{cc} (offline check; can be wrong near borders)")
    return _test("country", True, f"nearest GeoNames place: {len(pts)} records checked, {filled} without reported "
                                  f"country assigned one, {mism} mismatches flagged (GBIF records: GBIF's own polygon check is used instead)")


def _mark_duplicates(records: list[OccurrenceRecord]):
    # 1) Cross-source: GBIF mirrors iNaturalist research-grade observations.
    inat_ids = {r.source_record_id: r.uid for r in records if r.source == "inaturalist"}
    for r in records:
        if r.source == "gbif" and r.inat_observation_id and r.inat_observation_id in inat_ids:
            r.duplicate_of = inat_ids[r.inat_observation_id]
            _flag(r, "EXCLUDED", f"duplicate of {r.duplicate_of} (same iNaturalist observation shared via GBIF)")
    # 2) Same coordinates (≈11 m) + same date, any source.
    seen: dict[tuple, str] = {}
    for r in sorted(records, key=lambda x: ORDER[x.qc_status]):
        if r.lat is None or r.duplicate_of or r.qc_status == "EXCLUDED":
            continue
        k = (round(r.lat, 4), round(r.lon, 4), (r.event_date or "")[:10])
        if k in seen:
            r.duplicate_of = seen[k]
            _flag(r, "EXCLUDED", f"duplicate of {seen[k]} (same coordinates and date)")
        else:
            seen[k] = r.uid


def _mark_outliers(records: list[OccurrenceRecord], cfg: QCConfig):
    pool = [r for r in records if r.qc_status != "EXCLUDED" and r.lat is not None]
    if len(pool) < cfg.outlier_min_records:
        return
    lat = np.array([r.lat for r in pool])
    lon = np.array([r.lon for r in pool])
    # Row blocks keep memory at O(N·block) instead of an N×N matrix (N=6000 would need >1 GB).
    mean_d = np.empty(len(pool))
    for i in range(0, len(pool), 256):
        mean_d[i:i + 256] = haversine_km(lat[i:i + 256, None], lon[i:i + 256, None], lat[None, :],
                                         lon[None, :]).sum(1) / (len(pool) - 1)
    q1, q3 = np.percentile(mean_d, [25, 75])
    lim = q3 + cfg.outlier_multiplier * (q3 - q1)
    for r, m in zip(pool, mean_d):
        if m > lim and m > 100:  # ignore tight clusters where IQR≈0
            _flag(r, "QUESTIONABLE",
                  f"geographic outlier (mean distance {m:.0f} km > {lim:.0f} km): data error OR genuine range "
                  "extension — needs review, not removed")


def _thin(records: list[OccurrenceRecord], res: float):
    taken = set()
    for r in sorted(records, key=lambda x: (ORDER[x.qc_status], x.uncertainty_m or 0)):
        if r.qc_status != "VALID":
            continue
        cell = (int(np.floor(r.lat / res)), int(np.floor(r.lon / res)))
        if cell in taken:
            r.thinned = True
        else:
            taken.add(cell)


def summarise(records: list[OccurrenceRecord], notes: list[str] | None = None) -> dict:
    counts = defaultdict(int)
    reasons = defaultdict(int)
    by_source = defaultdict(lambda: defaultdict(int))
    for r in records:
        counts[r.qc_status] += 1
        by_source[r.source][r.qc_status] += 1
        for reason in r.qc_reasons:
            reasons[re.sub(r"\d+(\.\d+)?", "N", reason.split("] ", 1)[-1].split(" (")[0])] += 1
    return {
        "total": len(records),
        "VALID": counts["VALID"],
        "QUESTIONABLE": counts["QUESTIONABLE"],
        "EXCLUDED": counts["EXCLUDED"],
        "thinned": sum(1 for r in records if r.thinned),
        "by_source": {k: dict(v) for k, v in by_source.items()},
        "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        "notes": notes or [],
    }
