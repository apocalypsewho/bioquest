"""Offline reference layers for occurrence QC, kept small in memory (the free server has 512 MB).

- Nearest GeoNames place (country): the `reverse_geocoder` package's bundled GeoNames cities1000 table, but
  loaded with only the coordinates and country code into a scipy KD-tree on unit vectors (≈15 MB instead of the
  ≈110 MB that `reverse_geocoder` itself keeps in RAM).
- Capitals: app/data/capitals.csv, the GeoNames point of each country's capital (GeoNames via geonamescache,
  CC BY 4.0). Built with the GeoNames country table: capital name matched to the most populous place of that name.
- Land/sea: GLOBE 1-km land mask, bit-packed and memory-mapped (see scripts/build_land_mask.py). Only the bytes
  a lookup touches are read, so it costs almost no RAM.

Each loader returns None when its data file is missing, and QC then reports the test as NOT RUN.
"""
from __future__ import annotations

import csv
import functools
import json
import os
from pathlib import Path

import numpy as np

from ..config import get_settings

DATA = Path(__file__).resolve().parent.parent / "data"


def _unit(lat, lon):
    la, lo = np.radians(np.asarray(lat, float)), np.radians(np.asarray(lon, float))
    return np.c_[np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)]


@functools.lru_cache(maxsize=1)
def _places():
    import importlib.util

    spec = importlib.util.find_spec("reverse_geocoder")
    if spec is None:
        return None
    path = os.path.join(os.path.dirname(spec.origin), "rg_cities1000.csv")
    if not os.path.exists(path):
        return None
    lat, lon, cc = [], [], []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            lat.append(float(row["lat"]))
            lon.append(float(row["lon"]))
            cc.append(row["cc"])
    from scipy.spatial import cKDTree

    return cKDTree(_unit(lat, lon).astype(np.float64)), np.array(cc, dtype="U2")


def nearest_country(lat, lon) -> list[str | None] | None:
    """ISO-2 country of the nearest GeoNames place (≥1000 inhabitants) for each point; None if unavailable."""
    p = _places()
    if p is None:
        return None
    tree, cc = p
    _, idx = tree.query(_unit(lat, lon))
    return [str(c) or None for c in cc[np.atleast_1d(idx)]]


@functools.lru_cache(maxsize=1)
def capitals():
    path = DATA / "capitals.csv"
    if not path.exists():
        return None
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return ([r["iso2"] for r in rows], [r["capital"] for r in rows],
            np.array([float(r["lat"]) for r in rows]), np.array([float(r["lon"]) for r in rows]))


@functools.lru_cache(maxsize=1)
def _ocean_mask():
    d = Path(get_settings().landmask_dir)
    meta_p, bits_p = d / "ocean.json", d / "ocean.bits"
    if not (meta_p.exists() and bits_p.exists()):
        return None
    meta = json.loads(meta_p.read_text())
    bits = np.memmap(bits_p, dtype=np.uint8, mode="r", shape=(meta["rows"], meta["row_bytes"]))
    return meta, bits


def land_mask_available() -> bool:
    return _ocean_mask() is not None


def is_ocean(lat, lon) -> np.ndarray | None:
    """True where the 1-km GLOBE mask is ocean (most lakes count as land); None if the mask is not installed."""
    m = _ocean_mask()
    if m is None:
        return None
    meta, bits = m
    lat = np.clip(np.asarray(lat, float), -90, 90)
    lon = np.clip(np.asarray(lon, float), -180, 180)
    r = np.clip(((lat - meta["lat0"]) / meta["dlat"]).astype(int), 0, meta["rows"] - 1)
    c = np.clip(((lon - meta["lon0"]) / meta["dlon"]).astype(int), 0, meta["cols"] - 1)
    byte = bits[r, c // 8]
    return ((byte >> (7 - (c % 8))) & 1).astype(bool)  # np.packbits is big-endian within each byte


def ocean_within(lat, lon, radius_cells: int = 1) -> np.ndarray | None:
    """True only if the point AND its neighbours within `radius_cells` (≈1 km each) are all ocean.

    Keeps coastal records (cliffs, beaches, mangroves, mask/coordinate rounding) from being flagged."""
    lat = np.asarray(lat, float)
    lon = np.asarray(lon, float)
    out = is_ocean(lat, lon)
    if out is None:
        return None
    step = 1 / 120
    for dy in range(-radius_cells, radius_cells + 1):
        for dx in range(-radius_cells, radius_cells + 1):
            if dx or dy:
                out &= is_ocean(lat + dy * step, lon + dx * step)
    return out
