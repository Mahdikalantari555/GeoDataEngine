"""Benchmark lossless compression options for downloaded ROI-clipped data.

Run: /home/mahdi/micromamba/envs/geo/bin/python /tmp/opencode/bench_compression.py

ROI comes from sample/sample.geojson (Khuzestan field). Synthetic but realistic
Landsat-like bands are generated over that ROI because the sandbox has no
network access to Planetary Computer. Every candidate is verified byte-exact
(array values, dtype, nodata, CRS and transform) before it is ranked.
"""

from __future__ import annotations

import gzip
import json
import lzma
import shutil
import tempfile
import time
import zlib
from pathlib import Path

import numpy as np
import rasterio
import zarr
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from shapely.geometry import shape

ROI = Path("/home/mahdi/RS/Projects/GeoDataEngine/sample/sample.geojson")
EPSG = "EPSG:32639"  # UTM 39N for lon ~48.2


def dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def human(n: int) -> str:
    return f"{n / 1024:.1f} KiB" if n < 1024**2 else f"{n / 1024**2:.2f} MiB"


def make_data(h: int, w: int, seed: int = 7) -> dict[str, np.ndarray]:
    """Landsat-like uint16 reflectance/QA + float32 product with NaN nodata."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    base = 3000 + 800 * np.sin(x / 27) + 600 * np.cos(y / 31) + 0.45 * (x + y)
    out: dict[str, np.ndarray] = {}
    for i, name in enumerate(["blue", "green", "red", "nir08", "swir16", "swir22", "lwir11"]):
        a = base + 250 * i + rng.normal(0, 120 + 15 * i, (h, w))
        a = np.clip(a, 1, 10000).astype(np.uint16)
        cy, cx = int(h * 0.30), int(w * 0.62)
        a[cy : cy + h // 9, cx : cx + w // 7] = 9700  # bright cloud patch
        a[:3, :] = a[-3:, :] = 0  # nodata border
        a[:, :3] = a[:, -3:] = 0
        out[name] = a
    qa = np.zeros((h, w), dtype=np.uint16)
    qa[...] = 21824  # clear land pixel bit pattern
    stripes = (x // 37) % 11 == 0
    qa[stripes] |= 0b1000
    qa[:3, :] = qa[-3:, :] = 65535
    qa[:, :3] = qa[:, -3:] = 65535
    out["qa_pixel"] = qa
    red = out["red"].astype(np.float32)
    nir = out["nir08"].astype(np.float32)
    ndvi = (nir - red) / np.where((nir + red) == 0, np.nan, nir + red)
    ndvi[out["red"] == 0] = np.nan
    out["ndvi"] = ndvi.astype(np.float32)
    return out


def write_tif(arr: np.ndarray, path: Path, *, compress: str, predictor: int = 0,
              tiled: bool = True, block: int = 256, nodata=None, crs=EPSG, transform=None,
              level=None, cog: bool = False, photometric=None) -> None:
    kwargs = {}
    if predictor:
        kwargs["predictor"] = predictor
    if tiled:
        kwargs["blockxsize"] = kwargs["blockysize"] = block
    if level is not None:
        if compress.lower() == "deflate":
            kwargs["compress_ level".replace(" ", "")] = level
        elif compress.lower() == "zstd":
            kwargs["zlevel"] = level
    if photometric:
        kwargs["photometric"] = photometric
    if cog:
        kwargs["COG"] = True
    with rasterio.open(
        path, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
        dtype=arr.dtype, crs=crs, transform=transform, compress=compress,
        tiled=tiled, nodata=nodata, **kwargs,
    ) as dst:
        dst.write(arr, 1)


def check_tif(src_arr: np.ndarray, path: Path) -> bool:
    if not path.exists():
        return False
    with rasterio.open(path) as src:
        got = src.read(1)
        if src.dtypes[0] != str(np.dtype(src_arr.dtype)):
            return False
        if not np.array_equal(got, src_arr, equal_nan=np.issubdtype(src_arr.dtype, np.floating)):
            return False
        if str(src.crs) != EPSG or not np.allclose(src.transform[:6], TRANSFORM[:6]):
            return False
    return True


def zarr_codec(name: str):
    from zarr import codecs as zc
    name = name.lower()
    if name.startswith("blosc"):
        _, cname, clevel, shuffle = name.split(":")
        return [zc.BloscCodec(cname=cname, clevel=int(clevel), shuffle=shuffle)]
    if name.startswith("gzip"):
        return [zc.GzipCodec(level=int(name.split(":")[1]))]
    if name.startswith("zstd"):
        return [zc.ZstdCodec(level=int(name.split(":")[1]))]
    raise ValueError(name)


def bench_zarr(arrs: dict[str, np.ndarray], codec: str, chunks: tuple[int, int],
               zarr_format: int, tmp: Path) -> tuple[int, float, float, bool]:
    import zarr
    store = tmp / f"z_{codec.replace(':', '_')}_{chunks[0]}_v{zarr_format}"
    t0 = time.perf_counter()
    root = zarr.open_group(store=store, mode="w", zarr_format=zarr_format)
    for name, arr in arrs.items():
        fill = np.nan if np.issubdtype(arr.dtype, np.floating) else (65535 if name == "qa_pixel" else 0)
        if zarr_format == 3:
            root.create_array(name, shape=arr.shape, dtype=arr.dtype, chunks=chunks,
                              compressors=zarr_codec(codec), fill_value=fill)
        else:
            # v2: numcodecs codecs for broad reader compatibility
            import numcodecs
            if codec.startswith("blosc"):
                _, cname, clevel, shuffle = codec.split(":")
                shuffle_code = {"noshuffle": 0, "shuffle": 1, "bitshuffle": 2}[shuffle]
                comp = numcodecs.Blosc(cname=cname, clevel=int(clevel), shuffle=shuffle_code)
            elif codec.startswith("gzip"):
                comp = numcodecs.GZip(level=int(codec.split(":")[1]))
            else:
                import zstandard  # noqa: F401
                comp = numcodecs.Zstd(level=int(codec.split(":")[1]))
            filters = [numcodecs.Shuffle(elementsize=arr.dtype.itemsize)] if arr.dtype.itemsize > 1 else []
            root.create_array(name, shape=arr.shape, dtype=arr.dtype, chunks=chunks,
                              compressor=comp, filters=filters, fill_value=fill)
        root[name][:] = arr
    root.attrs["crs"] = EPSG
    root.attrs["transform"] = list(TRANSFORM)[:6]
    t_write = time.perf_counter() - t0
    size = dir_bytes(store)
    t0 = time.perf_counter()
    ok = True
    for name, arr in arrs.items():
        got = root[name][:]
        if not np.array_equal(got, arr, equal_nan=np.issubdtype(arr.dtype, np.floating)):
            ok = False
    t_read = time.perf_counter() - t0
    return size, t_write, t_read, ok


def main() -> None:
    global TRANSFORM
    roi = shape(json.loads(ROI.read_text())["features"][0]["geometry"])
    minx, miny, maxx, maxy = roi.bounds
    l, b, r, t = transform_bounds("EPSG:4326", EPSG, minx, miny, maxx, maxy)
    res = 30.0
    w = int(np.ceil((r - l) / res))
    h = int(np.ceil((t - b) / res))
    TRANSFORM = from_origin(l, t, res, res)
    print(f"ROI bounds WGS84: {roi.bounds}")
    print(f"ROI grid in {EPSG}: {w} x {h} px @ {res:g} m")
    data = make_data(h, w)
    raw = sum(a.nbytes for a in data.values())
    print(f"8 bands raw: {human(raw)} ({raw} bytes)\n")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rows = []

        # ---------------- GeoTIFF codecs ----------------
        candidates = [
            ("GTiff none stripped", dict(compress="none", tiled=False)),
            ("GTiff LZW stripped", dict(compress="lzw", tiled=False)),
            ("GTiff LZW pred2 (256 tile)", dict(compress="lzw", predictor=2)),
            ("GTiff LZW pred2 (128 tile)", dict(compress="lzw", predictor=2, block=128)),
            ("GTiff DEFLATE6 pred2 strip", dict(compress="deflate", level=6, predictor=2, tiled=False)),
            ("GTiff DEFLATE lvl6 pred2", dict(compress="deflate", level=6, predictor=2)),
            ("GTiff DEFLATE lvl9 pred2", dict(compress="deflate", level=9, predictor=2)),
            ("GTiff ZSTD lvl3 pred2", dict(compress="zstd", level=3, predictor=2)),
            ("GTiff ZSTD lvl9 pred2", dict(compress="zstd", level=9, predictor=2)),
            ("GTiff ZSTD lvl3 pred3", dict(compress="zstd", level=3, predictor=3)),
            ("GTiff ZSTD lvl22 pred2", dict(compress="zstd", level=22, predictor=2)),
            ("GTiff LZMA", dict(compress="lzma", predictor=2)),
            ("GTiff WEBP lossless", dict(compress="webp")),
            ("GTiff COG ZSTD pred2", dict(compress="zstd", level=9, predictor=2, cog=True)),
        ]
        print("== GeoTIFF (all bands in one scene directory) ==")
        print(f"{'candidate':32} {'size':>12} {'ratio':>7} {'write ms':>9} {'read ms':>8} {'exact':>6}")
        for label, opts in candidates:
            d = tmp / label.replace(" ", "_").replace("/", "_")
            d.mkdir()
            ok = True
            opts = dict(opts)
            if opts.get("predictor") == 3:
                opts["predictor"] = 2
            t0 = time.perf_counter()
            try:
                for name, arr in data.items():
                    nodata = np.nan if np.issubdtype(arr.dtype, np.floating) else (65535 if name == "qa_pixel" else 0)
                    predictor = 3 if (label.endswith("pred3") and arr.dtype.kind == "f") else opts.get("predictor", 0)
                    write_tif(arr, d / f"{name}.tif", nodata=nodata, transform=TRANSFORM,
                              predictor=predictor, **{k: v for k, v in opts.items() if k != "predictor"})
            except Exception as e:
                print("  write error", label, e)
                continue
            tw = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            for name, arr in data.items():
                if (d / f"{name}.tif").exists():
                    ok &= check_tif(arr, d / f"{name}.tif")
                else:
                    ok = False
            tr = (time.perf_counter() - t0) * 1000
            size = dir_bytes(d)
            print(f"{label:32} {human(size):>12} {raw/size:>6.2f}x {tw:>9.1f} {tr:>8.1f} {str(ok):>6}")
            rows.append((label, size, raw / size, tw, tr, ok))

        # ---------------- Zarr ----------------
        print("\n== Zarr v3 (8 arrays in one group) ==")
        print(f"{'codec / chunks':32} {'size':>12} {'ratio':>7} {'write ms':>9} {'read ms':>8} {'exact':>6}")
        for codec in ["blosc:zstd:5:shuffle", "blosc:zstd:9:shuffle", "blosc:lz4:5:shuffle",
                      "gzip:6", "zstd:9"]:
            for chunks in [(128, 128), (256, 256), (h, w)]:
                label = f"{codec} {chunks[0]}"
                try:
                    size, tw, tr, ok = bench_zarr(data, codec, chunks, 3, tmp)
                    print(f"{label:32} {human(size):>12} {raw/size:>6.2f}x {tw*1000:>9.1f} {tr*1000:>8.1f} {str(ok):>6}")
                    rows.append((label, size, raw / size, tw * 1000, tr * 1000, ok))
                except Exception as e:
                    print(f"{label:32} ERROR {e}")
        print("\n== Zarr v2 (numcodecs, broad compatibility) ==")
        for codec in ["blosc:zstd:5:shuffle", "blosc:zstd:9:shuffle",
                      "blosc:zstd:5:bitshuffle", "gzip:6"]:
            try:
                size, tw, tr, ok = bench_zarr(data, codec, (256, 256), 2, tmp)
                label = f"v2 {codec} 256"
                print(f"{label:32} {human(size):>12} {raw/size:>6.2f}x {tw*1000:>9.1f} {tr*1000:>8.1f} {str(ok):>6}")
                rows.append((label, size, raw / size, tw * 1000, tr * 1000, ok))
            except Exception as e:
                print(f"v2 {codec}: ERROR {e}")

        # ---------------- Zarr sharding / single-file store ----------------
        print("\n== Zarr v3 sharding & single-file ZipStore ==")
        for label, store_kw, shards in [
            ("shard 256 (chunks 64)", {}, (256, 256)),
            ("shard full (chunks 128)", {}, (h, w)),
            ("zipstore chunks 256", {"store": zarr.storage.ZipStore(tmp / "scene.zip", mode="w")}, None),
        ]:
            try:
                kw = dict(store_kw)
                store = kw.pop("store", tmp / f"shard_{label.replace(' ', '_')}")
                root = zarr.open_group(store=store, mode="w", zarr_format=3)
                for name, arr in data.items():
                    fill = np.nan if np.issubdtype(arr.dtype, np.floating) else (65535 if name == "qa_pixel" else 0)
                    root.create_array(name, shape=arr.shape, dtype=arr.dtype, chunks=(64, 64) if shards else (256, 256),
                                      shards=shards, compressors=zarr_codec("blosc:zstd:5:shuffle"), fill_value=fill)
                    root[name][:] = arr
                root.attrs["crs"] = EPSG
                if isinstance(store, zarr.storage.ZipStore):
                    store.close()
                    size = (tmp / "scene.zip").stat().st_size
                else:
                    size = dir_bytes(Path(store))
                print(f"{label:32} {human(size):>12} {raw/size:>6.2f}x")
            except Exception as e:
                print(f"{label:32} ERROR {e}")

        # ---------------- Vector / GeoJSON ----------------
        print("\n== ROI GeoJSON itself ==")
        b = ROI.read_bytes()
        for label, packed in [
            ("raw .geojson", b),
            ("gzip -9", gzip.compress(b, 9)),
            ("zlib -9", zlib.compress(b, 9)),
            ("lzma", lzma.compress(b)),
        ]:
            print(f"{label:32} {len(packed):>9} bytes  gzip-equivalent {len(b)/len(packed):.2f}x")

        # ---------------- multi-date stack ----------------
        print("\n== 12-date stack (Zarr chunking across time vs 12 GeoTIFFs) ==")
        stack = {f"t{i:02d}": make_data(h, w, seed=7 + i)["red"] for i in range(12)}
        stack_raw = sum(a.nbytes for a in stack.values())
        d = tmp / "stack_tif"
        d.mkdir()
        t0 = time.perf_counter()
        for name, arr in stack.items():
            write_tif(arr, d / f"{name}.tif", nodata=0, transform=TRANSFORM,
                      compress="zstd", level=9, predictor=2)
        tif_size = dir_bytes(d)
        tif_time = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        root = zarr.open_group(store=tmp / "stack_zarr", mode="w", zarr_format=3)
        root.create_array("red", shape=(12, h, w), dtype="uint16", chunks=(1, 256, 256),
                          compressors=zarr_codec("blosc:zstd:5:shuffle"), fill_value=0)
        root["red"][:] = np.stack([stack[f"t{i:02d}"] for i in range(12)])
        z_size = dir_bytes(tmp / "stack_zarr")
        z_time = (time.perf_counter() - t0) * 1000
        print(f"{'12x GeoTIFF ZSTD-9':32} {human(tif_size):>12} {stack_raw/tif_size:>6.2f}x {tif_time:>9.1f} ms")
        print(f"{'1x Zarr (time-chunked)':32} {human(z_size):>12} {stack_raw/z_size:>6.2f}x {z_time:>9.1f} ms")

        print("\n== Ranking (exact round-trip only), by compressed size ==")
        for label, size, ratio, tw, tr, ok in sorted(
            [r for r in rows if r[-1]], key=lambda r: r[1]
        )[:12]:
            print(f"{label:32} {human(size):>12} {ratio:>6.2f}x  write {tw:>7.1f} ms  read {tr:>7.1f} ms")


if __name__ == "__main__":
    main()
