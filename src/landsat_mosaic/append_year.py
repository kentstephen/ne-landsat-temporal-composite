"""Append one staged year to the published stores, writing straight to the bucket.

The pixels come from batch.py --staged (data/trials/*.npz). Three steps:

  check    write, commit and delete a throwaway Icechunk repo beside the
           product, to prove the credentials and the proxy take the writes
  store    grow time by one on a branch named for the year in build.icechunk,
           one commit per tile, then read every tile back and compare. main
           and the pyramid are untouched
  publish  after looking at the branch: main moves to it, tag v4-YEAR, then
           the year goes into pyramid_v1. Level 0 is read from the tag, levels
           1-7 are derived in memory. New chunk objects first, each checked by
           md5 against the ETag, array metadata next, the consolidated root
           last, so a reader sees the old tree or the new one

All steps can be rerun. No published pixel chunk is ever rewritten: a chunk key
that is not at the new time index stops the run. The one object that is updated
in place is the chunk of the time coordinate that holds the new year (26 years
to a chunk), after its published years are checked. The year must follow the last one
in the store and must have no ladder tile-years (2024 on has no Landsat 7), so
source, pick_doy and borrowed_pct only grow, at their fill values.

Credentials: the source-coop CLI session, re-read as it expires, or the AWS_*
variables from the web UI (upload.py). Peak memory about 8 GB.

Usage:
  uv run python src/landsat_mosaic/append_year.py check
  uv run python src/landsat_mosaic/append_year.py store 2026
  uv run python src/landsat_mosaic/append_year.py publish 2026
  --local DIR runs against a directory instead of the bucket (for tests)
  --no-conditional turns off conditional PUTs, if check says they are refused
"""
import argparse
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import icechunk
import numpy as np
import pandas as pd
import zarr
from zarr.storage import MemoryStore

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from landsat_mosaic import grid, init_store, pyramid, upload

BUCKET, PRODUCT = "kentstephen", "landsat-mosaics-new-england"
GROUP = init_store.GROUP
ARRAYS = init_store.BANDS + ["clear_count"]
log = upload.log


# ---------------------------------------------------------------- access

def credentials() -> icechunk.S3StaticCredentials:
    d = upload.source_coop_creds()
    if d is None:
        if "AWS_ACCESS_KEY_ID" not in os.environ:
            raise RuntimeError("no credentials: run `source-coop login`")
        return icechunk.S3StaticCredentials(os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"],
                                            os.environ.get("AWS_SESSION_TOKEN"))
    expiry = datetime.fromisoformat(d["expiry_time"].replace("Z", "+00:00"))
    soon = datetime.now(timezone.utc) + timedelta(minutes=30)
    return icechunk.S3StaticCredentials(d["access_key"], d["secret_key"], d["token"], min(expiry, soon))


def storage(a, name: str) -> icechunk.Storage:
    if a.local:
        return icechunk.local_filesystem_storage(str(a.local / name))
    return icechunk.s3_storage(
        bucket=BUCKET, prefix=f"{PRODUCT}/{name}", region=upload.REGION, endpoint_url=upload.ENDPOINT,
        force_path_style=True, get_credentials=credentials, write_headers={"x-amz-acl": upload.ACL})


def config(a) -> icechunk.RepositoryConfig:
    c = icechunk.RepositoryConfig.default()
    if a.no_conditional:       # safe here: one writer
        c.storage = icechunk.StorageSettings(unsafe_use_conditional_create=False, unsafe_use_conditional_update=False)
    return c


class Objects:
    """get, put, list and delete of whole objects under the product prefix."""

    def __init__(self, local: Path | None):
        self.local = local
        self.s3 = None if local else upload.client(8)

    def get(self, key: str) -> bytes:
        if self.local:
            return (self.local / key).read_bytes()
        return self.s3.get_object(Bucket=BUCKET, Key=f"{PRODUCT}/{key}")["Body"].read()

    def put(self, key: str, body: bytes) -> None:
        if self.local:
            f = self.local / key
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(body)
            return
        ctype = "application/json" if key.endswith(".json") else "application/octet-stream"
        r = self.s3.put_object(Bucket=BUCKET, Key=f"{PRODUCT}/{key}", Body=body, ACL=upload.ACL, ContentType=ctype)
        etag = r["ETag"].strip('"')
        if etag != hashlib.md5(body).hexdigest():
            raise RuntimeError(f"{key}: ETag {etag} is not the md5 of what was sent")

    def delete_prefix(self, prefix: str) -> int:
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{PRODUCT}/{prefix}")
        keys = [o["Key"] for p in pages for o in p.get("Contents", [])]
        for k in keys:
            self.s3.delete_object(Bucket=BUCKET, Key=k)
        return len(keys)


# ----------------------------------------------------------------- check

def check(a) -> None:
    name = f"_writetest_{int(time.time())}.icechunk"
    log(f"writing a throwaway repo at {name}")
    try:
        repo = icechunk.Repository.create(storage(a, name), config=config(a))
        for i in range(2):       # the second commit is the conditional update
            s = repo.writable_session("main")
            z = zarr.open_array(s.store, path="x", mode="a", shape=(4,), chunks=(2,), dtype="uint8")
            z[:] = i + 1
            s.commit(f"write test {i}")
        got = zarr.open_array(repo.readonly_session("main").store, path="x", mode="r")[:]
        assert (got == 2).all(), got
        log("create, commit, commit again and read back: all work")
    finally:
        if not a.local:
            log(f"deleted {Objects(None).delete_prefix(name + '/')} test objects")


# ----------------------------------------------------------------- store

def staged(year: int) -> dict[str, Path]:
    jobs = pd.read_parquet(grid.ROOT / "data/jobs.parquet", columns=["tile", "year"])
    tiles = sorted(set(jobs[jobs.year == year].tile))
    files = {t: grid.ROOT / f"data/trials/{t}_{year}_medoid_fallback.npz" for t in tiles}
    missing = [t for t, f in files.items() if not f.with_suffix(".png").exists()]   # png is written last
    if missing or not files:
        sys.exit(f"{len(missing)} of {len(files)} tiles not staged: {missing}")
    return files


def tile_region(tile: str) -> tuple[slice, slice]:
    return grid.tile_slices(int(tile[1:3]), int(tile[4:6]))


def store(a) -> None:
    files = staged(a.year)
    branch = str(a.year)
    repo = icechunk.Repository.open(storage(a, "build.icechunk"), config=config(a))
    if branch not in repo.list_branches():
        repo.create_branch(branch, repo.lookup_branch("main"))
        log(f"branch {branch} from main {repo.lookup_branch('main')}")
    s = repo.writable_session(branch)
    g = zarr.open_group(s.store, mode="r+")[GROUP]
    years = [int(v) for v in g["time"][:]]
    if a.year not in years:
        assert a.year == years[-1] + 1, f"{a.year} does not follow {years[-1]}"
        for _, arr in g.arrays():
            if arr.metadata.dimension_names[0] == "time":
                arr.resize((len(years) + 1, *arr.shape[1:]))
        g["time"][len(years)] = a.year
        s.commit(f"{a.year}: time grown to {len(years) + 1}")
        years.append(a.year)
    t = years.index(a.year)
    for i, (tile, f) in enumerate(files.items(), 1):
        ys, xs = tile_region(tile)
        s = repo.writable_session(branch)
        g = zarr.open_group(s.store, mode="r+")[GROUP]
        with np.load(f) as z:
            bands, count = z["bands"], z["count"]
        if np.array_equal(g["clear_count"][t, ys, xs], count) and np.array_equal(g["red"][t, ys, xs], bands[2]):
            log(f"{i}/{len(files)} {tile} present")
            continue
        for k, b in enumerate(init_store.BANDS):
            g[b][t, ys, xs] = bands[k]
        g["clear_count"][t, ys, xs] = count
        snap = s.commit(f"{tile} {a.year} medoid fallback min_clear=4 l7_fill=True fill_min_clear=None "
                        f"neighbours=False span=0")
        log(f"{i}/{len(files)} {tile} committed {snap}")

    g = zarr.open_group(repo.readonly_session(branch).store, mode="r")[GROUP]

    def same(item):
        tile, f = item
        ys, xs = tile_region(tile)
        with np.load(f) as z:
            return all(np.array_equal(g[b][t, ys, xs], z["bands"][k]) for k, b in enumerate(init_store.BANDS)) \
                and np.array_equal(g["clear_count"][t, ys, xs], z["count"])
    with ThreadPoolExecutor(4) as ex:
        bad = [tile for tile, ok in zip(files, ex.map(same, files.items())) if not ok]
    if bad:
        sys.exit(f"read back differs: {bad}")
    log(f"{len(files)} tiles read back identical, branch {branch} at {repo.lookup_branch(branch)}")


# --------------------------------------------------------------- publish

def grow_attrs(attrs: dict, year: int) -> dict:
    out = dict(attrs)
    if "reducer_by_year" in out:
        out["reducer_by_year"] = {**out["reducer_by_year"], str(year): "medoid"}
    if "l7_fill_by_year" in out:
        out["l7_fill_by_year"] = {**out["l7_fill_by_year"], str(year): False}
    return out


def send(objects: Objects, mem: dict, keys: list[str]) -> int:
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda k: objects.put(f"pyramid_v1/{k}", mem[k].to_bytes()), keys))
    return sum(len(mem[k].to_bytes()) for k in keys)


def grow_time(objects: Objects, mem: dict, root: zarr.Group, years: list[int], t: int) -> list[str]:
    """Write years[t] into time at every level, in memory; returns the chunk keys
    to send. A chunk holds many years, so unless the new year opens one, the
    published chunk is read first and must hold exactly the years before it."""
    buf = zarr.core.buffer.default_buffer_prototype().buffer.from_bytes
    keys = []
    for lv in range(pyramid.NLEVELS):
        path = f"{GROUP}/{lv}/time"
        arr = root[path]
        i = t // arr.chunks[0]
        start, key = i * arr.chunks[0], f"{path}/c/{i}"
        if t > start:
            mem[key] = buf(objects.get(f"pyramid_v1/{key}"))
            have = [int(v) for v in arr[start:t]]
            assert have == years[start:t], f"{key} holds {have}, expected {years[start:t]}"
        arr[t] = years[t]
        keys.append(key)
    extra = {k for k in mem if not k.endswith("zarr.json")} - set(keys)
    assert not extra, f"chunk outside time: {sorted(extra)[:3]}"
    return keys


def publish(a) -> None:
    branch, tag = str(a.year), f"v4-{a.year}"
    repo = icechunk.Repository.open(storage(a, "build.icechunk"), config=config(a))
    if tag not in repo.list_tags():
        head, main_ = repo.lookup_branch(branch), repo.lookup_branch("main")
        if head != main_:
            assert main_ in {x.id for x in repo.ancestry(branch=branch)}, "main has moved since the branch was made"
            repo.reset_branch("main", head, from_snapshot_id=main_)
        repo.create_tag(tag, head)
        log(f"main and tag {tag} at {head}")
    src = zarr.open_group(repo.readonly_session(tag=tag).store, mode="r")[GROUP]
    t = [int(v) for v in src["time"][:]].index(a.year)

    objects = Objects(a.local)
    root_doc = json.loads(objects.get("pyramid_v1/zarr.json"))
    nodes = root_doc["consolidated_metadata"]["metadata"]
    mem: dict = {}
    ms = MemoryStore(mem)
    buf = zarr.core.buffer.default_buffer_prototype().buffer.from_bytes
    mem["zarr.json"] = buf(json.dumps({k: v for k, v in root_doc.items() if k != "consolidated_metadata"}).encode())
    for path, doc in nodes.items():
        doc = {k: v for k, v in doc.items() if k != "consolidated_metadata"}
        mem[f"{path}/zarr.json"] = buf(json.dumps(doc).encode())
    root = zarr.open_group(ms, mode="r+", use_consolidated=False)
    years = [int(v) for v in src["time"][:]]
    old_n = nodes[f"{GROUP}/0/time"]["shape"][0]
    if old_n == t + 1:
        log(f"pyramid already has {old_n} years, nothing to do")
        return
    assert old_n == t, f"pyramid has {old_n} years, expected {t}"

    for path, doc in nodes.items():
        if doc["node_type"] == "array" and doc["dimension_names"][0] == "time":
            arr = root[path]
            arr.resize((t + 1, *arr.shape[1:]))
    t0, total = time.time(), 0
    for name in ARRAYS:
        plane = src[name][t]
        assert plane.any(), f"{name} is empty"
        root[f"{GROUP}/0/{name}"][t] = plane
        for lv, p in pyramid.compute_levels(plane, name, "mean").items():
            root[f"{GROUP}/{lv}/{name}"][t] = p
        del plane
        keys = [k for k in mem if not k.endswith("zarr.json")]
        wrong = [k for k in keys if f"/{name}/c/{t}/" not in k]
        assert keys and not wrong, f"chunk outside the new year: {wrong[:3]}"
        total += send(objects, mem, keys)
        for k in keys:
            del mem[k]
        log(f"{name}: {len(keys)} objects, {total / 2**30:.2f} GiB so far, {(time.time() - t0) / 60:.1f} min")

    send(objects, mem, grow_time(objects, mem, root, years, t))
    for g in [root[GROUP]] + [root[f"{GROUP}/{lv}"] for lv in range(pyramid.NLEVELS)]:
        g.attrs.put(grow_attrs(dict(g.attrs), a.year))
    zarr.consolidate_metadata(ms)
    meta = [k for k in mem if k.endswith("zarr.json") and k != "zarr.json"]
    send(objects, mem, meta)
    send(objects, mem, ["zarr.json"])
    log(f"published {a.year}: {len(years)} years, {len(meta) + 1} metadata objects, consolidated root last")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["check", "store", "publish"])
    ap.add_argument("year", type=int, nargs="?")
    ap.add_argument("--local", type=Path, default=None)
    ap.add_argument("--no-conditional", action="store_true")
    a = ap.parse_args()
    if a.step != "check" and a.year is None:
        ap.error("give the year")
    {"check": check, "store": store, "publish": publish}[a.step](a)


if __name__ == "__main__":
    main()
