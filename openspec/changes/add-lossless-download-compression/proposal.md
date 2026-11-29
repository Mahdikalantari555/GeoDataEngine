# Proposal

## Why

ROI-clipped downloads currently write one LZW-compressed GeoTIFF per band; LZW
is the weakest lossless codec in the benchmark (1.18× on a realistic 8-band
scene from `sample/sample.geojson`), and dense time-series scenes are stored as
many independent files. The user requires the smallest lossless footprint
without altering pixel values, and Zarr support is mandatory. A benchmark of
GeoTIFF codecs, Zarr codecs/chunking, sharding and vector compression was run
first; its evidence is in `benchmark.md` and drives the decisions below.

## What Changes

- Establish a single lossless compression policy for downloaded raster data:
  GeoTIFF with ZSTD + predictor (2 for integer bands, 3 for float products)
  as the default; keep LZW/DEFLATE as opt-in fallbacks; explicitly reject
  lossy codecs (JPEG, lossy WEBP, quantization/bitround) for scientific data.
- Add optional Zarr output (v2 by default for ecosystem compatibility, v3
  selectable) with Blosc+ZSTD shuffle and 256×256 chunks; time-chunked groups
  for multi-date stacks, optional sharding/ZipStore to reduce object count.
  Zarr is a **must-support** output, not a replacement for the default
  GeoTIFF that downstream METRIC/index readers consume.
- Add an explicit `output_format` flag to the downloader (`geotiff` | `zarr`,
  default `geotiff`) on every fetcher/scene-download entry point, the desktop
  Download tab and the CLI download command where exposed, plus a compression
  profile/level flag. Persist the GUI choice in `config.json`. Defaults
  preserve today's on-disk `.tif` contract, so no existing reader breaks.
- Preserve data fidelity and georeferencing for every format: exact values,
  dtype, NaN/nodata, CRS, transform and MTL.json metadata; add round-trip
  acceptance tests built from `sample/sample.geojson`.
- Compress the ROI GeoJSON sidecar with gzip (small but free win) and document
  the benchmark methodology plus the codec selection rules in design.md.

## Capabilities

### New Capabilities
- `download-compression`: lossless compression policy and optional Zarr /
  GeoTIFF output for downloaded ROI-clipped scenes, including codec selection,
  chunking, georeferencing preservation and round-trip verification.

### Modified Capabilities
<!-- none: no main spec exists yet, and the GUI's compression setting is owned by the new capability -->

## Impact

- Affected code: `src/data_engine/io/planetary_computer_fetcher.py` (all
  download-and-clip paths and their GeoTIFF creation options), new
  `src/data_engine/io/compression.py` (codec policy + Zarr writer/reader),
  `src/data_engine/output/writer.py` (product compression), `app/core/{config,session}.py`
  and `app/ui/views.py` (settings), `app/requirements.txt`, `pyproject.toml`,
  `tests/`, `sample/sample.geojson`.
- Dependencies: add `zarr>=2.14` (and `numcodecs`) to the lite stack so Zarr
  output never requires the full/heavy stack; GDAL/rasterio must expose ZSTD
  (verified in the benchmark environment).
- Data: Zarr stores are directories (or one ZipStore archive) rather than one
  `.tif` per band; keep `MTL.json` and band names identical so downstream
  discovery still works. No existing scenes are rewritten.
- Systems: Fedora dev machine and Windows desktop GUI; no network change.
- Breaking: none — GeoTIFF/ZSTD-on-write is a storage-level change that keeps
  the same file names, dtypes and values; Zarr is opt-in.
