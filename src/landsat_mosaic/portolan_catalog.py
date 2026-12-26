"""Write the Portolan (STAC 1.1) catalog that describes the published pyramid.

Everything about the data is read from the live bucket, anonymously: the years,
the dtypes and nodata values, the total size and the thumbnail. So the catalog
says what is published, and this is rerun after each append_year.py publish.
Nothing is uploaded; the upload.py command is printed at the end.

  catalog/catalog.json AGENTS.md README.md     root (README.md is the product's)
  catalog/composites/collection.json AGENTS.md README.md thumbnail.png

Portolan's Zarr profile is incubating (portolan-spec specs/incubating/zarr.md),
so rules can move: rerun the validator before each upload.

Usage:
  uv run python src/landsat_mosaic/portolan_catalog.py
  uvx rashid check catalog
"""
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import obstore
import zarr
from obstore.store import HTTPStore, S3Store
from PIL import Image
from zarr.storage import ObjectStore

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from landsat_mosaic import append_year, grid, init_store, pyramid, upload

BASE = f"{upload.ENDPOINT}/{append_year.BUCKET}/{append_year.PRODUCT}"
PAGE = f"https://source.coop/{append_year.BUCKET}/{append_year.PRODUCT}"
CODE = "https://github.com/kentstephen/ne-landsat-temporal-composite"
OUT = grid.ROOT / "catalog"
JSON = "application/json"
BBOX = [round(v, 5) for v in (grid.WEST, grid.SOUTH, grid.EAST, grid.NORTH)]
RGB_MAX = 0.15                    # reflectance drawn as white in true color; forest is dark
EXTENSIONS = ["https://schemas.portolan-sdi.org/portolan/v0.3.0/schema.json",
              "https://stac-extensions.github.io/datacube/v2.3.0/schema.json",
              "https://stac-extensions.github.io/render/v2.0.0/schema.json",
              "https://stac-extensions.github.io/raster/v2.0.0/schema.json",
              "https://stac-extensions.github.io/file/v2.1.0/schema.json"]
ABOUT = {b: f"{b} surface reflectance; reflectance = DN * 0.0000275 - 0.2" for b in init_store.BANDS} | {
    "clear_count": "clear observations behind each pixel's composite; mean over the block above level 0",
    "borrowed_pct": "percent of the pixel taken from a neighboring year; 255 outside the tile-years that borrow",
    "source": "level 0 only: 0 own-year Landsat 5/8/9, 1 year before, 2 year after, 3 own-year Landsat 7, "
              "4 nodata, 5 unmatched, 255 outside the tile-years that borrow",
    "pick_doy": "day of year of the stored observation, in the tile-years that borrow",
}


def dn(reflectance: float) -> int:
    return round((reflectance - pyramid.OFFSET) / pyramid.SCALE)


def total_bytes() -> int:
    """Bytes of every object under the pyramid group the asset points at."""
    s = S3Store(append_year.BUCKET, prefix=f"{append_year.PRODUCT}/pyramid_v1", endpoint=upload.ENDPOINT,
                region=upload.REGION, skip_signature=True, virtual_hosted_style_request=False)
    return sum(o["size"] for page in obstore.list(s, prefix=init_store.GROUP, chunk_size=1000) for o in page)


def thumbnail(leafon: zarr.Group, t: int, path: Path) -> None:
    g = leafon["5"]
    rgb = np.stack([g[b][t] for b in ("red", "green", "blue")], -1)
    empty = (rgb == 0).any(-1)
    v = (rgb * pyramid.SCALE + pyramid.OFFSET) / RGB_MAX
    out = (np.clip(v, 0, 1) ** (1 / 1.4) * 255).astype("uint8")
    out = np.dstack([out, np.where(empty, 0, 255).astype("uint8")])
    img = Image.fromarray(out)
    # degrees are narrower east-west than north-south at this latitude
    img.resize((round(img.width * np.cos(np.radians((BBOX[1] + BBOX[3]) / 2))), img.height), Image.LANCZOS).save(path)


def documents() -> list[dict]:
    return [{"rel": "agents", "href": "./AGENTS.md", "type": "text/markdown", "title": "Notes for agents"},
            {"rel": "describedby", "href": "./README.md", "type": "text/markdown", "title": "README"}]


def build() -> None:
    root = zarr.open_group(ObjectStore(HTTPStore(f"{BASE}/pyramid_v1"), read_only=True), mode="r", use_consolidated=True)
    leafon = root[init_store.GROUP]
    level0 = leafon["0"]
    years = [int(y) for y in level0["time"][:]]
    y0, y1 = years[0], years[-1]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (OUT / "composites").mkdir(parents=True, exist_ok=True)

    variables, bands = {}, []
    for name, about in ABOUT.items():
        a = level0[name]
        fill = int(a.fill_value)
        variables[name] = {"dimensions": ["time", "y", "x"], "description": about, "data_type": str(a.dtype),
                           "nodata": fill, "type": "data" if name in append_year.ARRAYS else "auxiliary"}
        band = {"name": name, "description": about, "data_type": str(a.dtype), "nodata": fill}
        if name in init_store.BANDS:
            band |= {"raster:scale": pyramid.SCALE, "raster:offset": pyramid.OFFSET, "unit": "1"}
        bands.append(band)

    def axis(name, lo, hi):
        return {"type": "spatial", "axis": name, "extent": [lo, hi], "step": grid.RES, "reference_system": 4326}

    catalog = {
        "type": "Catalog", "stac_version": "1.1.0", "stac_extensions": EXTENSIONS[:1],
        "id": append_year.PRODUCT, "title": "New England Landsat composites",
        "description": f"Annual leaf-on Landsat composites for New England, {y0} to {y1}, 30 m, as a Zarr pyramid.",
        "updated": now,
        "links": [{"rel": "root", "href": "./catalog.json", "type": JSON},
                  {"rel": "self", "href": f"{BASE}/catalog.json", "type": JSON},
                  {"rel": "child", "href": "./composites/collection.json", "type": JSON,
                   "title": "Annual leaf-on composites"}, *documents()]}
    collection = {
        "type": "Collection", "stac_version": "1.1.0", "stac_extensions": EXTENSIONS,
        "id": "composites", "title": "Annual leaf-on composites", "license": "CC0-1.0",
        "description": "One composite a year from Landsat Collection 2 Level-2 surface reflectance. Each pixel is one "
                       "real observation, the clear look nearest the per-pixel median (the medoid), with the count of "
                       "clear looks and, where the build borrowed from a neighboring year, which year and day.",
        "keywords": ["Landsat", "composite", "surface reflectance", "New England", "Zarr"], "updated": now,
        "extent": {"spatial": {"bbox": [BBOX]},
                   "temporal": {"interval": [[f"{y0}-05-01T00:00:00Z", f"{y1}-10-31T23:59:59Z"]]}},
        # derived data: the composites are produced here, so producer and host are one
        "providers": [{"name": "USGS", "roles": ["licensor"], "url": "https://www.usgs.gov/landsat-missions",
                       "description": "Source scenes: Landsat Collection 2 Level-2 Tier 1, public domain"},
                      {"name": "ne-landsat-temporal-composite", "roles": ["producer", "processor", "host"],
                       "url": PAGE}],
        "cube:dimensions": {
            "time": {"type": "temporal", "description": "composite year; the store holds the integer year",
                     "extent": [f"{y0}-01-01T00:00:00Z", f"{y1}-01-01T00:00:00Z"],
                     "values": [f"{y}-01-01T00:00:00Z" for y in years]},
            "y": axis("y", BBOX[1], BBOX[3]), "x": axis("x", BBOX[0], BBOX[2])},
        "cube:variables": variables,
        "renders": {
            "true-color": {"title": "True color", "assets": ["pyramid"], "bidx": [3, 2, 1],
                           "rescale": [[dn(0), dn(RGB_MAX)]] * 3, "nodata": 0},
            "clear-count": {"title": "Clear looks", "assets": ["pyramid"], "bidx": [7], "rescale": [[0, 20]],
                            "colormap_name": "viridis", "nodata": 0}},
        "assets": {
            "pyramid": {"href": f"{BASE}/pyramid_v1/{init_store.GROUP}", "type": "application/vnd.zarr; version=3",
                        "roles": ["data"], "title": "Zarr v3 pyramid, 30 m to 3840 m",
                        "description": "Eight levels, one group each (0 is 30 m); arrays are [time, y, x]. "
                                       "Consolidated metadata is one directory up, at pyramid_v1/zarr.json.",
                        "file:size": total_bytes(), "bands": bands},
            "thumbnail": {"href": "./thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                          "title": f"True color, {y1}", "description": f"The {y1} composite in true color."}},
        "links": [{"rel": "root", "href": "../catalog.json", "type": JSON},
                  {"rel": "parent", "href": "../catalog.json", "type": JSON},
                  {"rel": "self", "href": f"{BASE}/composites/collection.json", "type": JSON},
                  {"rel": "about", "href": CODE, "type": "text/html", "title": "The code that built it"},
                  *documents()]}
    thumb = OUT / "composites/thumbnail.png"
    thumbnail(leafon, len(years) - 1, thumb)
    raw = thumb.read_bytes()
    collection["assets"]["thumbnail"] |= {"file:size": len(raw), "file:checksum": "1220" + hashlib.sha256(raw).hexdigest()}
    for path, doc in ((OUT / "catalog.json", catalog), (OUT / "composites/collection.json", collection)):
        path.write_text(json.dumps(doc, indent=2) + "\n")

    readme = (grid.ROOT / "README.md").read_text()
    (OUT / "README.md").write_text(readme)
    (OUT / "composites/README.md").write_text(f"""# Annual leaf-on composites

Annual leaf-on Landsat composites for New England, {y0} to {y1}, at 30 m, as a
Zarr v3 pyramid with eight levels.

- **License:** CC0-1.0.
- **Provenance:** USGS Landsat Collection 2 Level-2 Tier 1 surface reflectance,
  read through the Microsoft Planetary Computer, reduced to one real observation
  per pixel per year. Code: {CODE}
- **Contact:** {PAGE}

The [product README]({BASE}/README.md) has the layout, reading examples and
known limitations. Read the limitations before comparing years.
""")
    agents = f"""# Working with the New England Landsat composites

Data: `{BASE}/pyramid_v1` (Zarr v3, public, https, no credentials).

```python
import xarray as xr
ds = xr.open_zarr("{BASE}/pyramid_v1", group="leafon/3", mask_and_scale=False)
```

- Open `pyramid_v1`, not a level's own URL: https cannot list, so readers find the
  levels through the consolidated metadata at that root. Leave `consolidated` at its default.
- Levels are `leafon/0` (30 m) to `leafon/7` (3840 m). Start coarse; one year of one
  band at level 0 is 26200 x 27600 pixels.
- `time` is the integer year, {y0} to {y1} today. Read it, do not assume its length.
- `y` runs north to south, EPSG:4326, 0.00025 degrees at level 0.
- Reflectance is `DN * 0.0000275 - 0.2`. 0 is nodata in the bands: mask before scaling.
- `clear_count` is how many clear looks a pixel had. Few looks means less trust.
- `borrowed_pct`, `source` and `pick_doy` say where a pixel came from a neighboring
  year (some tiles, 2003 to 2023). 255 means the tile did not borrow. Check them
  before dating a change.
- 2012 pools 2011 to 2013. Ocean and lakes are not masked.
"""
    for d in (OUT, OUT / "composites"):
        (d / "AGENTS.md").write_text(agents)
    size = collection["assets"]["pyramid"]["file:size"]
    print(f"{OUT}: {len(years)} years ({y0} to {y1}), {size / 2**30:.2f} GiB described")
    if not re.search(rf"Currently {y0} to {y1}", readme):
        print(f"README.md does not say 'Currently {y0} to {y1}': update it before uploading")
    print(f"""validate:  uvx rashid check catalog
upload:    uv run python src/landsat_mosaic/upload.py --prefix {append_year.BUCKET}/{append_year.PRODUCT} \\
               README.md catalog/composites catalog/AGENTS.md catalog/catalog.json""")


if __name__ == "__main__":
    build()
