"""QC reference-layer tests (centroid, capital, sea) and the memory-safe outlier test."""
import numpy as np
import pytest

from app.services import gazetteer
from app.services.geo import haversine_km
from app.services.occurrence_qc import QCConfig, _mark_outliers, run_qc
from app.services.types import OccurrenceRecord


def rec(i, lat, lon, source="gbif", **kw):
    return OccurrenceRecord(source=source, source_record_id=str(i), scientific_name="X y", taxon_key="gbif:1",
                            lat=lat, lon=lon, **kw)


def test_centroid_flag_from_gbif_field():
    recs = [rec(1, -9.9876, -75.9876, distance_from_centroid_m=0.0), rec(2, -9.5123, -75.5123),
            rec(3, -9.4123, -75.4123, source="inaturalist")]
    s = run_qc(recs, QCConfig(country_check=False))
    assert recs[0].qc_status == "QUESTIONABLE" and "centroid" in recs[0].qc_reasons[0]
    assert recs[1].qc_status == "VALID"
    t = {x["test"]: x for x in s["tests"]}
    assert t["centroid"]["run"] and "1 non-GBIF records not checked" in t["centroid"]["detail"]


def test_capital_flag_skips_gps_records():
    recs = [rec(1, -12.0432, -77.0282), rec(2, -12.0433, -77.0283, uncertainty_m=8), rec(3, -12.2512, -76.9012)]
    run_qc(recs, QCConfig(country_check=False))
    assert "capital Lima" in " ".join(recs[0].qc_reasons)
    assert not any("capital" in x for x in recs[1].qc_reasons)
    assert not any("capital" in x for x in recs[2].qc_reasons)


@pytest.mark.skipif(not gazetteer.land_mask_available(), reason="land mask not built (scripts/build_land_mask.py)")
def test_sea_flag_offshore_but_not_coast():
    recs = [rec(1, -12.5123, -79.5123),   # Pacific, ~200 km off Peru
            rec(2, -12.0812, -77.0412),   # Lima, land
            rec(3, -9.5123, -75.5123), rec(4, -13.5123, -72.5123)]   # inland Peru
    s = run_qc(recs, QCConfig(country_check=False))
    assert any("in the sea" in x for x in recs[0].qc_reasons)
    assert not any("in the sea" in x for x in recs[1].qc_reasons)
    assert next(t for t in s["tests"] if t["test"] == "sea")["run"]


def test_sea_check_skipped_for_marine_taxa():
    if not gazetteer.land_mask_available():
        pytest.skip("land mask not built")
    recs = [rec(i, -14.0123 - i * 0.0137, -80.0123 - i * 0.0119) for i in range(5)]
    s = run_qc(recs, QCConfig(country_check=False))
    assert all(r.qc_status == "VALID" for r in recs)
    assert "treated as marine" in next(t for t in s["tests"] if t["test"] == "sea")["detail"]


def test_not_run_tests_are_listed():
    s = run_qc([rec(1, -9.5123, -75.5123)], QCConfig(country_check=False))
    assert "institution" in s["tests_not_run"]
    assert any(n.startswith("institution test NOT RUN") for n in s["notes"])


def test_blocked_outliers_match_full_matrix():
    rng = np.random.default_rng(3)
    lat = np.r_[rng.normal(-12, 0.5, 600), [5.0]]
    lon = np.r_[rng.normal(-76, 0.5, 600), [-50.0]]
    recs = [rec(i, float(a), float(b)) for i, (a, b) in enumerate(zip(lat, lon))]
    _mark_outliers(recs, QCConfig())
    d = haversine_km(lat[:, None], lon[:, None], lat[None, :], lon[None, :]).sum(1) / (len(lat) - 1)
    q1, q3 = np.percentile(d, [25, 75])
    expect = {i for i, m in enumerate(d) if m > q3 + 5 * (q3 - q1) and m > 100}
    got = {i for i, r in enumerate(recs) if any("outlier" in x for x in r.qc_reasons)}
    assert got == expect and 600 in got
