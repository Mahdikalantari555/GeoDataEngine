# Tasks

## 1. Dependency and compression policy foundation

- [x] 1.1 Add `zarr>=2.14,<4` and `numcodecs` to `pyproject.toml` and `app/requirements.txt`; verify `zarr` imports under both the `geo` env and a clean lite venv built from `app/requirements.txt`.
  - Verified: `lite zarr 3.1.6 numcodecs 0.16.6` in a clean Python 3.11 venv installed from `app/requirements.txt`.
- [x] 1.2 Create `src/data_engine/io/compression.py` with `CompressionProfile` (fast/default/maximum), format validation, a ZSTD capability probe with DEFLATE-6 fallback, dtype-aware predictor selection and GeoTIFF creation options; verify unit tests cover all profiles, fallback and rejection of lossy codecs.
  - `tests/test_compression.py::TestPolicyValidation` and `TestFallback` (23 tests total in the module).
- [x] 1.3 Add a tile policy (tile only when grid ≥ tile size, otherwise stripped/128-px tiles); verify a unit test asserts no 256-px padding on a 205×264 grid derived from `sample/sample.geojson`.
  - `tests/test_compression.py::TestTiling`; default for the 205×264 ROI grid is stripped.

## 2. Route all GeoTIFF writes through the policy

- [x] 2.1 Replace the hard-coded `compress='lzw'` writes in `planetary_computer_fetcher.py` (Landsat, Sentinel-2, HLS Fmask, HLS reflectance, Sentinel-1 GRD and RTC) with the shared creation options; verify tests stub each path and assert `zstd`, predictor by dtype, and unchanged nodata/CRS/transform.
  - Landsat/Sentinel-2/HLS use `create_geotiff`; Sentinel-1 GRD/RTC use `gdal_warp_creation_options` derived from the same policy. Verified by `tests/test_fetcher_compression.py` and existing fetcher tests.
- [x] 2.2 Update `src/data_engine/output/writer.py` to use the same profile defaults while keeping callers' `compression` argument as an override; verify existing product-writer tests pass and a new test asserts the default becomes ZSTD.
  - Verified by `tests/test_writer_compression.py` (11 tests), existing writer tests unchanged.
- [x] 2.3 Document ZSTD fallback logging in the fetcher; verify a test with ZSTD support disabled asserts a DEFLATE-6 fallback and a clear log message.
  - `compression.py` logs one warning mentioning ZSTD→DEFLATE; `tests/test_writer_compression.py` asserts it with `caplog`.

## 3. Zarr download output

- [x] 3.1 Implement Zarr scene writing (v2 default, v3 selectable) with Blosc+ZSTD+shuffle, 256×256 chunks, CRS/transform/nodata attributes and the existing `MTL.json` sidecar; verify byte-exact round-trip tests for all eight sample bands, including NaN positions, pass for both v2 and v3.
  - `tests/test_compression.py::TestZarrRoundTrip` covers both formats with all 8 sample bands, NaN nodata and MTL sidecar.
- [x] 3.2 Map compression profiles to codec levels and add optional sharding / ZipStore layout plus time-chunked `(1, 256, 256)` stacks for multi-date downloads; verify tests assert profile levels, single-file readability and that reading one date returns exactly that date's pixels.
  - `tests/test_compression.py` asserts profile levels, ZipStore readability, sharding validation and `(1, 256, 256)` time chunks.
- [x] 3.3 Add a band-resolution adapter that reads `<band>.tif` or the Zarr array and materialises temporary GeoTIFFs for METRIC presets; verify GUI index generation and preset tests run unchanged against a Zarr-only scene.
  - `compression.read_band`/`materialize_geotiff`; `app/core/indices.py` resolves Zarr logical paths; `tests/gui/test_zarr_indices.py` verifies NDVI equality with GeoTIFF.

## 4. Output-format flag across downloader surfaces

- [x] 4.1 Add `output_format` and `compression_profile` flags to `fetch_scenes` / `download_and_clip_bands` on every fetcher, validating before any directory is written and keeping `band_files` result shape intact; verify tests for `zarr`, default `geotiff` and invalid-value rejection.
  - `tests/test_fetcher_compression.py::TestFormatFlagValidation` and round-trip tests cover all five fetchers.
- [x] 4.2 Expose `--format` and `--compression-profile` on the CLI downloader command; verify `CliRunner` tests pass the flags through to the fetcher and reject unknown choices.
  - New `data-engine download` command; `tests/test_cli_download.py` (16 tests).
- [x] 4.3 Add the format selector and profile field to the GUI Download/Settings tabs, wire them through `Session`/`LiveEngineBridge` and persist them in `config.json`; verify `tests/gui` assertions for binding, persistence across restart and that the selected flag reaches the fake bridge.
  - `tests/gui` (550 tests) including new config, binding, restart and fake-bridge forwarding tests.

## 5. Fidelity, integration and documentation

- [x] 5.1 Add gzip-compressed ROI GeoJSON sidecar writing with transparent decompression on read; verify round-trip test against `sample/sample.geojson` passes.
  - `compression.write_roi_sidecar`/`read_roi_sidecar` with deterministic mtime; wired into all four `fetch_scenes` success paths; `tests/test_compression.py::TestRoiSidecar` and fetcher round-trip tests.
- [x] 5.2 Add an end-to-end download test over `sample/sample.geojson` for each format/profile combination that checks values, dtype, nodata, CRS, transform and MTL.json, using the benchmark script as the size baseline; verify full `pytest` suite passes.
  - `tests/test_fetcher_compression.py` covers all six format/profile combinations plus HLS and Sentinel-1 Zarr paths; benchmark results in `benchmark.md`.
- [x] 5.3 Update help text and READMEs with format/flag usage, lossless guarantee and benchmark summary; verify documented commands execute as written and `ruff check` / `mypy` pass.
  - README + app README updated; `ruff check` clean on all touched files; new `compression.py` is mypy-clean (repo-wide strict mypy has a pre-existing 794-error baseline in 42 untouched modules).
