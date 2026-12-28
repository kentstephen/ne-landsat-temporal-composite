# Appending a year

The product is one pyramid, appended in place, and one Icechunk store
that holds the published snapshot and its tags. A new year is appended
when the code that makes the pixels is unchanged: the test is whether
rerunning an old year would give the same bytes. A change to the
reducer, the mask, the window, the fill rule, the grid or the sensors is
a new method version, published under a new prefix (pyramid_v2/) and a
new tag, not an append.

2026 was the first append, on 2026-12-25, and the steps below are the
ones it took. The pixels are built on a local machine and staged as
files; the append then writes straight to the bucket, so neither the
store nor the pyramid has to be on a local drive.

## When

The window closes October 31 and Tier 1 scenes reach the Planetary
Computer some weeks after acquisition. Check that the catalog snapshot
runs well past October before planning the year.

## 1. Build the pixels, no credentials needed

    uv run python src/landsat_mosaic/fetch_catalog.py 2026
    uv run python src/landsat_mosaic/planner.py --years 2026-2026
    uv run python src/landsat_mosaic/scan_assets.py 2026
    uv run python src/landsat_mosaic/batch.py --years 2026-2026 --staged

First extend `YEARS` in `planner.py` and `init_store.py`. `--years` on
the planner plans only the years given and keeps the other rows of
`data/jobs.parquet`. `--staged` writes each tile-year to `data/trials/`
as an npz and a quicklook PNG and never opens the store; tiles already
staged are skipped, so it can be stopped and rerun.

The rule set is the v4 one: medoid, fallback window, min_clear 4. A year
with no Landsat 7 (2024 onward) needs no ladder. `append_year.py`
handles only such years: `source`, `pick_doy` and `borrowed_pct` grow by
one year at their fill values.

2026 was 474 scenes over 33 tiles, 3,318 assets scanned with none
corrupt. Two `batch.py` processes on separate `--jobs` lists took about
an hour. One process peaked at 23 GB.

Look at every quicklook before going on. A reddish patch near a path
edge can be real: where a pixel has fewer than four clear looks from
June to September the window opens to May through October, and the medoid
can land on fall color. In 2026 that shows along the northern edge of
r02c01 and r02c02, from September 26.

## 2. Check the credentials

    source-coop login
    uv run python src/landsat_mosaic/append_year.py check

This writes, commits to and deletes a throwaway Icechunk repo beside the
product. If the conditional writes are refused, add `--no-conditional`
to every step; that is safe with one writer. Sessions last about an
hour. Every step can be rerun after logging in again.

## 3. Store the year on a branch

    uv run python src/landsat_mosaic/append_year.py store 2026

The time axis of `build.icechunk` grows by one on a branch named for the
year, one commit per tile, and every tile is read back and compared.
`main` and the pyramid are untouched. About 10 minutes for 2026.

Read the branch anonymously before publishing. For 2026: all 33 tiles
identical to the staged files, the only chunks that differ from `main`
at the new time index, no pixel with a count and no band or the reverse,
water tiles empty, and a stripe score at the clean-year level (land
maximum 1.44, against 1.41 in 2025).

## 4. Publish

    uv run python src/landsat_mosaic/append_year.py publish 2026

`main` moves to the branch and is tagged `v4-2026`. The year then goes
into `pyramid_v1`: level 0 is read from the tag, levels 1 to 7 are
derived in memory. Chunk objects go first, each checked by md5 against
the ETag, array metadata next, the consolidated root last, so a reader
sees the old tree or the new one. A pixel chunk outside the new year
stops the run. 5.2 GiB and about 4 minutes for 2026.

Check it over https: 2026 matched the staged tiles at level 0 and the
recomputed means at levels 1 to 7 in all seven arrays, and none of the
21,214 older chunks had been rewritten.

## 5. The README and the catalog

Update the append line and the tag table in the product README
(`docs/product-readme.md`), then rebuild the STAC catalog from the live bucket and validate:

    uv run python src/landsat_mosaic/portolan_catalog.py
    uvx rashid check catalog
    uv run python src/landsat_mosaic/check_docs.py

The first command also rewrites the year range and size in the product
README from the store, and prints the upload command. The last one runs
every documented example. `.github/workflows/catalog.yml` does all three on
pull requests and once a week.

## The time coordinate

`time` is chunked 26 years at a time, unlike the data arrays, which are
one chunk per year. 2026 opened the second chunk, and 2027 to 2051 land
in that same one, so `publish` reads it, checks that it holds exactly the
years before the new one, adds the year and writes it back. It is the
only published chunk that is ever updated in place. A full 2027 append
was rehearsed on a local copy of the live metadata and time chunks.

The proxy can serve a cached object for up to 30 minutes. If the last
value of `time` reads 0 right after a publish, that is the old chunk;
wait and read it again.

## What stays fixed

The prefix `pyramid_v1/`, the group name `leafon`, the array names, the
chunking and the codecs. S3 has no rename.
