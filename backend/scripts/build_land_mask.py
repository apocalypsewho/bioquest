"""Build the compact land/sea mask used by the QC sea test (run once, at image build time).

Source: GLOBE 1-km land mask (NOAA NGDC, Hastings & Dunbar 1999) as packaged by `global-land-mask`
(Karin 2019, MIT licence, https://github.com/toddkarin/global-land-mask). That package loads a 21600 x 43200
boolean array (~980 MB) into RAM; this script streams it row by row and writes it bit-packed (~116 MB) so the
API can memory-map it and read only the few bytes each lookup needs.

Usage:  pip install global-land-mask && python scripts/build_land_mask.py [--out data/landmask]
"""
import argparse
import json
import os
import zipfile

import numpy as np


def main():
    import importlib.util

    spec = importlib.util.find_spec("global_land_mask")
    if spec is None:
        raise SystemExit("global-land-mask is not installed (pip install global-land-mask)")
    src = os.path.join(os.path.dirname(spec.origin), "globe_combined_mask_compressed.npz")
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "data", "landmask"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    with np.load(src) as z:  # lat / lon axes are small
        lat, lon = z["lat"], z["lon"]
    with zipfile.ZipFile(src) as zf, zf.open("mask.npy") as f:
        version = np.lib.format.read_magic(f)
        read_header = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
        shape, fortran, dtype = read_header(f)
        assert not fortran and dtype == np.bool_ and shape == (len(lat), len(lon)), (shape, fortran, dtype)
        rows, cols = shape
        with open(os.path.join(a.out, "ocean.bits"), "wb") as out:
            for _ in range(rows):
                row = np.frombuffer(f.read(cols), dtype=np.uint8).astype(bool)
                out.write(np.packbits(row).tobytes())
    meta = {"rows": int(rows), "cols": int(cols), "row_bytes": int((cols + 7) // 8),
            "lat0": float(lat[0]), "dlat": float(lat[1] - lat[0]), "lon0": float(lon[0]), "dlon": float(lon[1] - lon[0]),
            "true_means": "ocean",
            "source": "GLOBE 1-km land mask (NOAA NGDC) via global-land-mask 1.0.0 (MIT)"}
    with open(os.path.join(a.out, "ocean.json"), "w") as fh:
        json.dump(meta, fh)
    print("land mask written to", a.out, meta)


if __name__ == "__main__":
    main()
