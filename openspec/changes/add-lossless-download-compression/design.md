# Design

## Context

All ROI download paths in `planetary_computer_fetcher.py` write single-band
GeoTIFFs with `compress='lzw'` (Landsat, Sentinel-2, HLS Fmask/reflectance,
Sentinel-1 GRD/RTC). `output/writer.py` also defaults products to LZW. The GUI
lite stack installs only `numpy`, `rasterio`, `pyproj`, `shapely` and the STAC
clients; the desktop index/METRIC workflows discover bands by `<band>.tif`
name under `scenes/<scene>/`. No main OpenSpec specs exist yet; this change
introduces the `download-compression` capability.

Evidence: `benchmark.md` (run via `benchmark.py`) measured every codec on a
205×264 ROI grid derived from `sample/sample.geojson`, with byte-exact
round-trip checks. Headline: LZW 1.18×, DEFLATE-6 1.44×, ZSTD+predictor 1.48–1.50×,
Zarr/Blosc-ZSTD+shuffle 1.60–1.68×; ZSTD level 9 adds ~0.07× for ~5× write time;
LZMA is slower and larger; lossy codecs are unacceptable. See proposal.md for
motivation and specs for the behaviour contract.

## Goals / Non-Goals

**Goals:**
- One reusable compression policy shared by every download path and the
  product writer; no duplicated magic `compress=` strings.
- Zarr is a supported output of downloads in both engine and GUI, with
  georeferencing and exact values preserved.
- Default GeoTIFF output keeps current file names and readers intact.
- CI tests that prove losslessness, not just successful writes.

**Non-Goals:**
- Rewriting previously downloaded scenes or changing STAC search behaviour.
- Changing the METRIC numerical pipeline or its product formulas.
- Lossy/quantized compression for any scientific band or product.
- Adding a GUI preview/visualization of Zarr stores.

## Decisions

1. **GeoTIFF default: ZSTD level 3 + predictor.** Predictor 2 for integer
   bands (Landsat/Sentinel reflectance, QA/Fmask), predictor 3 for float
   products (HLS reflectance, NDVI/ET). Benchmark: 714 KiB vs 899 KiB for LZW
   on the same 8-band scene (1.48× vs 1.18×), with the fastest decode of the
   lossless options. Keep `deflate`/`lzw` selectable; reject lossy names.
   Alternatives: LZMA (larger, ~8× slower) and WEBP (not reliably available,
   lossy variants unsafe) rejected; DEFLATE kept only as fallback.
   Implement as creation options from one helper in a new
   `src/data_engine/io/compression.py` and call it from all six `rasterio.open`
   write sites plus `output/writer.py`.

2. **Zarr v2 default, v3 selectable.** Zarr 2 metadata is understood by the
   widest set of readers (xarray, dask, GDAL); v3 is newer but not universal.
   Support both through a thin compatibility layer that picks the correct
   create/codec API. Library constraint: `zarr>=2.14,<4` so Python 3.10 installs
   v2 and newer environments can use v3. Add `zarr` and `numcodecs` to both the
   package dependencies and `app/requirements.txt` so the GUI's lite stack can
   write Zarr without the heavy stack.

3. **Zarr codec and chunk policy.** Blosc + ZSTD + byte shuffle, `clevel=5`,
   chunks `(256, 256)` for 2-D bands; time-chunk `(1, 256, 256)` for stacks.
   Rationale: 1.60× at 130 ms write / 31 ms read on the ROI; level 9 reaches
   1.67× but costs ~700 ms, so expose it as "maximum" profile only. Plain
   `ZstdCodec`/`GzipCodec` without shuffle only reach ~1.40×. Full-ROI chunks
   give the absolute minimum (1.69×) but remove partial reads — rejected as
   default. Sharding and ZipStore are optional layouts for object-heavy or
   single-file-download use cases.

4. **Fidelity over format convenience.** Every writer stores dtype, nodata
   (`0`, `65535`, or `NaN` as today), CRS and transform; Zarr stores them as
   attributes and keeps the `MTL.json` sidecar. Acceptance tests compare
   `np.array_equal(..., equal_nan=True)`, dtype, nodata, CRS and transform on
   data generated from `sample/sample.geojson`, for both v2 and v3. No pixel
   scaling, rounding or bit-rounding is introduced.

5. **Format flag plumbing without breaking readers.** Every downloader entry
   point (`fetch_scenes`, `download_and_clip_bands`, the GUI bridge and the CLI
   download command) gains `output_format: "geotiff" | "zarr" = "geotiff"`
   and `compression_profile: "fast" | "default" | "maximum" = "default"`;
   CLI surfaces them as `--format` / `--compression-profile`. Values are
   validated before a scene directory is created. When Zarr is selected the
   returned `band_files` mapping contains paths to the Zarr group plus an
   index file so the existing `DownloadResult` shape is unchanged. A
   `read_band(scene, band)` adapter resolves `<band>.tif` or the Zarr array,
   used by GUI index generation. METRIC presets keep working for Zarr scenes
   by materialising temporary GeoTIFFs for the pipeline call; the stored Zarr
   remains untouched. The GUI Download tab selector and Settings profile field
   bind to these same flag values and persist in `config.json`.

6. **ROI sidecar.** Store the ROI as gzip-compressed GeoJSON (`*.geojson.gz`)
   alongside downloaded data, with a reader that decompresses transparently.
   Benefit is small (471 B → 304 B) but it is free and keeps one code path for
   all ROI inputs.

7. **Capability boundary.** All requirements live in the new
   `download-compression` capability; no existing main spec is modified,
   because the GUI setting is an observable part of this same capability.

## Risks / Trade-offs

- [GDAL without ZSTD] → detect support once and fall back to DEFLATE-6 with a
  logged warning; tests cover both branches with a stubbed capability probe.
- [Zarr API drift between v2/v3] → pin `<4`, isolate all codec construction in
  the compatibility layer, and test both formats in CI.
- [Many small chunk files] → default 256-px chunks plus optional sharding or
  ZipStore; document that single-file layout is for transfer, not random access.
- [Downstream code expects `.tif`] → default stays GeoTIFF; `read_band` adapter
  and temporary GeoTIFFs cover Zarr scenes in GUI workflows.
- [Predictor 3 on non-float data] → select predictor from dtype; invalid
  combinations raise a clear error instead of producing unreadable files.
- [Level 9 write cost] → default level 5 for Zarr / 3 for GeoTIFF; "maximum"
  profile is explicit and documented in help text.
- [Environment divergence] → benchmark script is checked in with the change
  so results can be reproduced against the project's actual `geo` env.

## Migration Plan

No data migration: existing `.tif` scenes are discovered and read exactly as
before, and `_find_existing_scene` is unchanged. Rollout is additive — new
dependency, new writer options, new GUI fields. Rollback = revert the change;
scenes written with ZSTD remain readable by any GDAL with ZSTD support, and
Zarr stores remain independent directories/archives. Update `README.md` and
`app/README.md` with the format options and the benchmark summary.
