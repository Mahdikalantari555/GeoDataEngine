# Compression benchmark — evidence for the decision

Reproduce with the `geo` env:

```bash
/home/mahdi/micromamba/envs/geo/bin/python \
  openspec/changes/add-lossless-download-compression/benchmark.py
```

## Method

- ROI: `sample/sample.geojson` polygon (48.2065–48.2687 E, 30.9684–31.0383 N),
  transformed to UTM 39N, clipped grid **205 × 264 px @ 30 m**.
- Data: 7 synthetic Landsat-like `uint16` reflectance bands with smooth spatial
  structure, noise, a bright cloud patch and nodata border; one `uint16` QA bit
  field; one `float32` NDVI product with NaN nodata. Raw size = **1,082,400 B**.
  A 12-date stack of the red band tests time-series behaviour.
- Every candidate is accepted only after a byte-exact round-trip: values
  (`equal_nan` for floats), dtype, nodata, CRS and transform. All rows below
  marked "exact" passed.
- Sizes include GeoTIFF payloads or the full Zarr store (chunks + metadata).
  Timings are from this sandbox and are indicative, not absolute.

## Results — GeoTIFF (all 8 bands in one scene directory)

| Codec / layout | Size | Ratio | Write | Read | Exact |
|---|---:|---:|---:|---:|:---:|
| none, stripped | 1.04 MiB | 1.00× | 32 ms | 34 ms | yes |
| none, tiled 256 | 2.50 MiB | 0.41× | — | — | yes |
| LZW, stripped (current default) | 979 KiB | 1.08× | 46 ms | 28 ms | yes |
| LZW + predictor 2, tiled 256 | 899 KiB | 1.18× | 60 ms | 31 ms | yes |
| DEFLATE 6 + predictor 2 | 734 KiB | 1.44× | 51 ms | 30 ms | yes |
| DEFLATE 9 + predictor 2 | 734 KiB | 1.44× | 51 ms | 29 ms | yes |
| **ZSTD 3 + predictor 2** | **714 KiB** | **1.48×** | 72 ms | 25 ms | yes |
| **ZSTD 9 + predictor 2** | **714 KiB** | **1.48×** | 53 ms | 24 ms | yes |
| ZSTD 3 + predictor 3 (float band) | 705 KiB | 1.50× | 56 ms | 24 ms | yes |
| ZSTD 9 + predictor 2, COG | 714 KiB | 1.48× | 65 ms | 28 ms | yes |
| LZMA + predictor 2 | 822 KiB | 1.29× | 473 ms | 75 ms | yes |
| WEBP lossless | write failed in this GDAL build | — | — | — | no |

Notes: level 9/22 ZSTD gives no size gain over level 3 here; LZMA is both larger
and ~8× slower; COG adds no payload cost; a 256-px tile on a 205-px-wide ROI
pads uncompressed data to 2.5 MiB (tile only when the grid is large enough, or
use stripped/128-px tiles for small ROIs). Lossy JPEG/quantization are excluded
by the "data must not break" requirement.

## Results — Zarr (8 arrays in one group)

| Codec / chunks | Size | Ratio | Write | Read | Exact |
|---|---:|---:|---:|---:|:---:|
| Blosc ZSTD 5 + shuffle, 128 | 678 KiB | 1.56× | 112 ms | 48 ms | yes |
| **Blosc ZSTD 5 + shuffle, 256** | **659 KiB** | **1.60×** | 130 ms | 31 ms | yes |
| Blosc ZSTD 9 + shuffle, 256 | 631 KiB | 1.67× | 703 ms | 29 ms | yes |
| Blosc ZSTD 5 + shuffle, full ROI | 650 KiB | 1.63× | 113 ms | 24 ms | yes |
| Blosc ZSTD 9 + shuffle, full ROI | 626 KiB | 1.69× | 440 ms | 31 ms | yes |
| Blosc LZ4 5 + shuffle, 256 | 802 KiB | 1.32× | 67 ms | 25 ms | yes |
| GZip 6, 256 (no shuffle) | 755 KiB | 1.40× | 135 ms | 47 ms | yes |
| Zstd codec 9, 256 (no shuffle) | 761 KiB | 1.39× | 86 ms | 23 ms | yes |
| v2 Blosc ZSTD 5 + shuffle, 256 | 656 KiB | 1.61× | 154 ms | 40 ms | yes |
| **v2 Blosc ZSTD 9 + shuffle, 256** | **628 KiB** | **1.68×** | 703 ms | 50 ms | yes |
| v2 GZip 6 + shuffle filter, 256 | 646 KiB | 1.64× | 311 ms | 57 ms | yes |
| v3 sharding (64 chunks / 256 shard) | 696 KiB | 1.52× | — | — | yes |
| v3 ZipStore, 256 chunks (single file) | 661 KiB | 1.60× | — | — | yes |

Notes: shuffle (byte or bit) is what makes Blosc/GZip competitive; plain
`ZstdCodec`/`GzipCodec` without shuffle lag. Chunking at the full ROI gives the
smallest file but destroys partial-read performance — 256 px is the practical
sweet spot. ZSTD level 9 costs ~5× the write time for +0.07× ratio; level 5 is
the default, level 9 is opt-in. Zarr v2 is recommended as the interchange
format because every current reader understands it; v3 is available for new
stores. ZipStore gives a single downloadable archive at essentially the same
ratio.

## Multi-date stack (12 dates, red band)

| Layout | Size | Ratio | Write |
|---|---:|---:|---:|
| 12 × GeoTIFF ZSTD-9 | 897 KiB | 1.41× | 84 ms |
| 1 × Zarr group, chunks `(1, 256, 256)` | 819 KiB | 1.55× | 47 ms |

Zarr wins on both size and write time once scenes are accumulated into a time
series, and lets readers fetch a single date without opening 12 files.

## ROI GeoJSON itself

Raw 471 B → gzip-9 304 B (1.55×), zlib-9 292 B (1.61×), lzma 348 B (1.35×).
Worth doing because it is free, but irrelevant to total scene size.

## Decision

1. **Never use lossy codecs** for downloaded science data; verify exact
   round-trips in CI.
2. **Default GeoTIFF: ZSTD level 3, predictor 2 (integer) / 3 (float)** —
   1.48–1.50× with the fastest lossless decode and no reader changes. Keep
   LZW/DEFLATE as compatibility fallbacks; avoid LZMA.
3. **Zarr is mandatory and opt-in**: v2 Blosc+ZSTD level 5, shuffle, chunks
   `(256, 256)` (or `(1, 256, 256)` for stacks), v3 selectable, sharding /
   ZipStore optional to reduce object count. Level 9 when minimum size matters
   more than write speed.
4. **Georeferencing, dtype, NaN/nodata and MTL.json must survive** both paths.
5. Tile only when the grid is at least as large as the tile; otherwise use
   stripped or 128-px tiles to avoid padding overhead.
