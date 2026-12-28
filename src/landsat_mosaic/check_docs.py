"""Run the documented Python examples and check the catalog against the published data.

Every python block in the catalog's product README and collection README is run as
written, in order, over the network. Then the claims a reader depends on: the
years, the NDVI examples leaving nodata out, and the catalog's data link opening.
Run portolan_catalog.py first. Reads are small; nothing is written.

Usage:
  uv run python src/landsat_mosaic/check_docs.py
"""
import json
import re
from pathlib import Path

import numpy as np
import xarray as xr

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "catalog"


def run(path: Path) -> list[dict]:
    """The names each python block leaves behind; blocks share one namespace."""
    space, after = {}, []
    for i, block in enumerate(re.findall(r"^```python\n(.*?)^```", path.read_text(), re.S | re.M), 1):
        exec(compile(block, f"{path.name} example {i}", "exec"), space)
        after.append(dict(space))
        print(f"ok  {path.relative_to(ROOT)} example {i}")
    assert after, f"no python examples in {path}"
    return after


def main() -> None:
    product = run(CATALOG / "README.md")
    first = next(s for s in product if "ndvi" in s)
    assert (np.isnan(first["ndvi"]) == ((first["red"] == 0) | (first["nir"] == 0))).all(), "NDVI is not NaN exactly at nodata"
    years = [int(y) for y in first["years"]]
    stated = f"Currently {years[0]} to {years[-1]}, {len(years)} years"
    assert stated in (CATALOG / "README.md").read_text(), f"README.md does not say {stated!r}"
    print(f"ok  {stated}, and nodata stays out of NDVI")

    quick = run(CATALOG / "composites/README.md")[-1]["ndvi"]
    assert 0.5 < float(quick.mean()) < 1, "White Mountains NDVI is out of range for summer forest"

    collection = json.loads((CATALOG / "composites/collection.json").read_text())
    asset = collection["assets"]["pyramid"]
    ds = xr.open_dataset(asset["href"], **asset["xarray:open_kwargs"], chunks=None)
    missing = set(collection["cube:variables"]) - set(ds.data_vars)
    assert not missing, f"the catalog's data link opens without {sorted(missing)}"
    assert [int(y) for y in ds["time"].values] == years, "the data link and README example disagree on years"
    print("ok  the catalog's data link opens with every variable")


if __name__ == "__main__":
    main()
