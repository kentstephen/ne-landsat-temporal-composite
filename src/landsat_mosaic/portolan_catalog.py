"""Write the Portolan (STAC 1.1) catalog that describes the published pyramid.

Everything about the data is read from the live bucket, anonymously: the years,
the dtypes and nodata values, the total size, the thumbnail and the icon. So the
catalog says what is published, and this is rerun after each append_year.py
publish. The year range and size stated in the product README (PRODUCT_README) are
rewritten from the store too; commit that change.
Nothing is uploaded; the upload.py command is printed at the end.

  catalog/catalog.json AGENTS.md README.md     root (README.md is the product's)
  catalog/_assets/icon.png
  catalog/composites/collection.json AGENTS.md README.md thumbnail.png

Portolan's Zarr profile is incubating (portolan-spec specs/incubating/zarr.md),
so rules can move: rerun the validator before each upload.

Usage:
  uv run python src/landsat_mosaic/portolan_catalog.py
  uvx rashid check catalog
  uv run python src/landsat_mosaic/check_docs.py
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
from matplotlib import colormaps, font_manager
from PIL import Image, ImageDraw, ImageFont
from zarr.storage import ObjectStore

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from landsat_mosaic import append_year, grid, init_store, pyramid, upload

BASE = f"{upload.ENDPOINT}/{append_year.BUCKET}/{append_year.PRODUCT}"
PAGE = f"https://source.coop/{append_year.BUCKET}/{append_year.PRODUCT}"
CODE = "https://github.com/kentstephen/ne-landsat-temporal-composite"
OUT = grid.ROOT / "catalog"
JSON = "application/json"
BBOX = [round(v, 5) for v in (grid.WEST, grid.SOUTH, grid.EAST, grid.NORTH)]
# the README that ships with the data: its own file where README.md describes the code
PRODUCT_README = next(p for p in (grid.ROOT / "docs/product-readme.md", grid.ROOT / "README.md") if p.exists())
BASEMAP = Path(__file__).with_name("assets") / "basemap.json"   # Natural Earth 1:10m land and lakes, public domain
SEA, LAND, TEXT = (24, 32, 40), (58, 64, 70), (230, 233, 236)
PANEL_W = 600                     # two panels side by side make a 3:2 thumbnail
LOOKS_MAX = 20                    # clear looks drawn as the top of the ramp
ICON_BBOX = (-70.75, 41.45, -69.85, 42.13)   # Cape Cod
RGB_MAX = 0.15                    # reflectance drawn as white in true color; forest is dark
EXTENSIONS = ["https://schemas.portolan-sdi.org/portolan/v0.3.0/schema.json",
              "https://stac-extensions.github.io/datacube/v2.3.0/schema.json",
              "https://stac-extensions.github.io/render/v2.0.0/schema.json",
              "https://stac-extensions.github.io/raster/v2.0.0/schema.json",
              "https://stac-extensions.github.io/file/v2.1.0/schema.json",
              "https://stac-extensions.github.io/xarray-assets/v1.0.0/schema.json"]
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


def true_color(g: zarr.Group, t: int) -> tuple[np.ndarray, np.ndarray]:
    rgb = np.stack([g[b][t] for b in ("red", "green", "blue")], -1)
    v = (rgb * pyramid.SCALE + pyramid.OFFSET) / RGB_MAX
    return (np.clip(v, 0, 1) ** (1 / 1.4) * 255).astype("uint8"), ~(rgb == 0).any(-1)


def basemap(size: tuple[int, int]) -> Image.Image:
    img = Image.new("RGB", size, SEA)
    draw = ImageDraw.Draw(img)
    layers = json.loads(BASEMAP.read_text())
    for name, fill, hole in (("land", LAND, SEA), ("lakes", SEA, LAND)):
        for polygon in layers[name]:
            for i, ring in enumerate(polygon):
                draw.polygon([((x - BBOX[0]) / (BBOX[2] - BBOX[0]) * size[0], (BBOX[3] - y) / (BBOX[3] - BBOX[1]) * size[1])
                              for x, y in ring], fill=hole if i else fill)
    return img


def thumbnail(leafon: zarr.Group, t: int, year: int, path: Path) -> None:
    """True color beside clear looks, over a basemap where there is no data."""
    g = leafon["4"]
    looks = g["clear_count"][t]
    ramp = colormaps["viridis"]
    # degrees are narrower east-west than north-south at this latitude
    height = round(PANEL_W * (BBOX[3] - BBOX[1]) / ((BBOX[2] - BBOX[0]) * np.cos(np.radians((BBOX[1] + BBOX[3]) / 2))))
    base = basemap(looks.shape[::-1])
    out = Image.new("RGB", (2 * PANEL_W, height))
    layers = (true_color(g, t), ((ramp(np.clip(looks / LOOKS_MAX, 0, 1))[..., :3] * 255).astype("uint8"), looks > 0))
    for i, (pixels, valid) in enumerate(layers):
        panel = base.copy()
        panel.paste(Image.fromarray(pixels), (0, 0), Image.fromarray((valid * 255).astype("uint8")))
        out.paste(panel.resize((PANEL_W, height), Image.LANCZOS), (i * PANEL_W, 0))
    draw = ImageDraw.Draw(out)
    face = font_manager.findfont("DejaVu Sans")
    title, small = ImageFont.truetype(face, 22), ImageFont.truetype(face, 17)
    x, w = PANEL_W + 18, 180
    draw.text((18, 16), f"True color, {year}", font=title, fill=TEXT)
    draw.text((x, 16), "Clear looks per pixel", font=title, fill=TEXT)
    bar = (ramp(np.linspace(0, 1, w))[:, :3] * 255).astype("uint8")
    out.paste(Image.fromarray(np.repeat(bar[None], 12, 0)), (x, 54))
    for at, label, anchor in ((0, "0", "la"), (w / 2, str(LOOKS_MAX // 2), "ma"), (w, f"{LOOKS_MAX}+", "ra")):
        draw.text((x + at, 71), label, font=small, fill=TEXT, anchor=anchor)
    out.save(path, optimize=True)


def icon(leafon: zarr.Group, t: int, path: Path) -> None:
    pixels, _ = true_color(leafon["3"], t)
    res = grid.RES * 2 ** 3
    w, s, e, n = ICON_BBOX
    crop = pixels[round((BBOX[3] - n) / res):round((BBOX[3] - s) / res), round((w - BBOX[0]) / res):round((e - BBOX[0]) / res)]
    Image.fromarray(crop).resize((256, 256), Image.LANCZOS).save(path, optimize=True)


def restate(readme: str, years: list[int], size: int) -> str:
    """The product README with its year range and pyramid size taken from the store."""
    for pattern, text in ((r"Currently \d{4} to \d{4}, \d+ years", f"Currently {years[0]} to {years[-1]}, {len(years)} years"),
                          (r"about \d+ GB with \d+ years in it", f"about {size / 1e9:.0f} GB with {len(years)} years in it")):
        readme, n = re.subn(pattern, text, readme)
        assert n == 1, f"{PRODUCT_README.name}: {n} matches for {pattern!r}, expected 1"
    return readme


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
    for d in ("composites", "_assets"):
        (OUT / d).mkdir(parents=True, exist_ok=True)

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
                   "title": "Annual leaf-on composites"},
                  {"rel": "icon", "href": "./_assets/icon.png", "type": "image/png", "title": "Cape Cod from the composites"},
                  {"rel": "vcs", "href": CODE, "type": "text/html", "title": "Source repository"},
                  {"rel": "issues", "href": f"{CODE}/issues", "type": "text/html", "title": "Report a problem"},
                  {"rel": "about", "href": PAGE, "type": "text/html", "title": "Product page on Source Cooperative"},
                  *documents()]}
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
            "clear-count": {"title": "Clear looks", "assets": ["pyramid"], "bidx": [7], "rescale": [[0, LOOKS_MAX]],
                            "colormap_name": "viridis", "nodata": 0}},
        "assets": {
            "pyramid": {"href": f"{BASE}/pyramid_v1/{init_store.GROUP}", "type": "application/vnd.zarr; version=3",
                        "roles": ["data"], "title": "Zarr v3 pyramid, 30 m to 3840 m",
                        "description": "Eight levels, groups 0 (30 m) to 7 (3840 m); arrays are [time, y, x]. "
                                       "Name the level as the group when opening.",
                        "xarray:open_kwargs": {"engine": "zarr", "group": "0",
                                               "consolidated": True, "mask_and_scale": False},
                        "file:size": total_bytes(), "bands": bands},
            "thumbnail": {"href": "./thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                          "title": f"True color and clear looks, {y1}",
                          "description": f"The {y1} composite in true color, beside the clear looks behind each pixel."}},
        "links": [{"rel": "root", "href": "../catalog.json", "type": JSON},
                  {"rel": "parent", "href": "../catalog.json", "type": JSON},
                  {"rel": "self", "href": f"{BASE}/composites/collection.json", "type": JSON},
                  {"rel": "describedby", "href": f"{BASE}/pyramid_v1/{init_store.GROUP}/zarr.json",
                   "type": JSON, "title": "Consolidated Zarr metadata of the pyramid"},
                  {"rel": "about", "href": CODE, "type": "text/html", "title": "The code that built it"},
                  *documents()]}
    thumb = OUT / "composites/thumbnail.png"
    thumbnail(leafon, len(years) - 1, y1, thumb)
    icon(leafon, len(years) - 1, OUT / "_assets/icon.png")
    raw = thumb.read_bytes()
    collection["assets"]["thumbnail"] |= {"file:size": len(raw), "file:checksum": "1220" + hashlib.sha256(raw).hexdigest()}
    for path, doc in ((OUT / "catalog.json", catalog), (OUT / "composites/collection.json", collection)):
        path.write_text(json.dumps(doc, indent=2) + "\n")

    size = collection["assets"]["pyramid"]["file:size"]
    readme = restate(PRODUCT_README.read_text(), years, size)
    PRODUCT_README.write_text(readme)
    (OUT / "README.md").write_text(readme)
    (OUT / "composites/README.md").write_text(f"""# Annual leaf-on composites

One composite a year for New England at 30 m, {y0} to {y1}, from Landsat
Collection 2 surface reflectance. Each pixel is one real observation from the
growing season, the clear look nearest the per-pixel median, never a blend of
dates. Six bands, the number of clear looks behind each pixel, and planes that say
where a pixel was borrowed from a neighboring year.

- **License:** CC0-1.0.
- **Provenance:** USGS Landsat Collection 2 Level-2 Tier 1, read through the
  Microsoft Planetary Computer. Code: {CODE}
- **For agents:** [AGENTS.md](./AGENTS.md)

## Quickstart

NDVI for the White Mountains in {y1}, at 240 m. Needs `xarray`, `zarr`, `dask` and `aiohttp`.

```python
import xarray as xr

ds = xr.open_zarr("{BASE}/pyramid_v1", group="leafon/3", mask_and_scale=False)
dn = ds[["red", "nir"]].sel(time={y1}, y=slice(44.5, 44.0), x=slice(-71.5, -71.0))
sr = dn.where(dn != 0) * 0.0000275 - 0.2      # 0 is nodata
ndvi = ((sr.nir - sr.red) / (sr.nir + sr.red)).compute()
print(ndvi.shape, float(ndvi.mean()))
```

## Styles

Both are `renders` in `collection.json`. True color is the default.

| Style | Shows | Bands | Range |
|---|---|---|---|
| `true-color` (default) | The land as a photo would | red, green, blue | reflectance 0 to {RGB_MAX} |
| `clear-count` | How many clear looks each pixel had; few looks means less trust | clear_count | 0 to {LOOKS_MAX}, viridis |

## Known limitations

- Some pixels come from the year before or after (2003 to 2023), so a change can
  show a year early or late. Check `borrowed_pct` before dating one.
- 2012 pools 2011 to 2013, because only Landsat 7 was flying.
- 2003 has small holes with no data, about 0.05% of the area.
- Water is not masked, and its reflectance can be negative.
- The grid is finer than the 30 m source; there is no detail beyond 30 m.

The [product README](../README.md#known-limitations) has the measurements behind
these, the Icechunk store and the layout.
""")
    (OUT / "AGENTS.md").write_text("""# New England Landsat composites: agent guide

One collection: [composites](./composites/collection.json), a Zarr v3 pyramid.
How to open it, and what to check before using it, is in
[composites/AGENTS.md](./composites/AGENTS.md).

Outside the STAC tree, described in [README.md](./README.md): `build.icechunk/`
(level 0 with version tags) and `supplemental/` (state boundaries, wildlands and
water bodies as GeoParquet, for clipping and masking).
""")
    (OUT / "composites/AGENTS.md").write_text(f"""# Annual leaf-on composites: agent guide

A runnable example is in [README.md](./README.md#quickstart).

- Open `{BASE}/pyramid_v1` with group `leafon/N`. Do not open a level's own URL:
  https cannot list, so readers find the levels through the consolidated metadata.
  Leave `consolidated` at its default.
- Level 0 is 30 m, level 7 is 3840 m. Start coarse; one year of one band at level 0
  is 26200 x 27600 pixels.
- `time` is the integer year. Read it, do not assume its length.
- `y` runs north to south, EPSG:4326, so slice `y` from high to low. Pixels are
  narrower east-west than north-south; reproject before measuring area.
- Reflectance is `DN * 0.0000275 - 0.2`. 0 is nodata in the bands: mask before scaling.
- `borrowed_pct`, `source` and `pick_doy` say where a pixel came from a neighboring
  year. 255 in the first two means the tile did not borrow.
""")
    print(f"{OUT}: {len(years)} years ({y0} to {y1}), {size / 2**30:.2f} GiB described")
    print(f"""validate:  uvx rashid check catalog
upload:    uv run python src/landsat_mosaic/upload.py --prefix {append_year.BUCKET}/{append_year.PRODUCT} \\
               catalog/README.md catalog/composites catalog/_assets catalog/AGENTS.md catalog/catalog.json""")


if __name__ == "__main__":
    build()
