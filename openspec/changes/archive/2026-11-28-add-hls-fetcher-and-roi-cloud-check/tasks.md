# Tasks

## 1. ROI fixture

- [x] 1.1 Copy `/home/mahdi/RS/Thesis/Data/RoI/Extent.geojson` to `sample/Extent.geojson`
  - Done. Verify it parses as one polygon with `tests/gui/test_roi.py`-style loader.
- [x] 1.2 Add a test that loads `sample/Extent.geojson` and checks bounds and validity
  - File: `tests/gui/test_roi.py` or `tests/test_io.py`; no network.

## 2. HLS fetcher core

- [x] 2.1 Confirm HLS v2.0 Fmask encoding from the NASA HLS User Guide and record the exact bit map in `HlsFmaskMasker`
  - Confirmed from `HLS_User_Guide_V2.pdf` Table 9 / Appendix A (LP DAAC doc 1698):
    bit0 Cirrus (reserved, unused in V2.0), bit1 Cloud, bit2 Adjacent cloud/shadow,
    bit3 Cloud shadow, bit4 Snow/ice, bit5 Water, bits6-7 AOT level, 255 nodata.
  - A real MPC probe already measured: Fmask `uint8`, nodata 255, valid values 64/96/128/160/192/224 plus S30 low-bit variants (66, 68, 70, …, 244); reflectance `int16`, nodata -9999, scale 0.0001 confirmed. Bits 6 and 7 are set on every valid pixel. The class-to-bit meaning is still unverified — do not encode guessed bits.
- [x] 2.2 Add `HLS_SR_SCALE`, `HLS_L30_BAND_MAPPING`, `HLS_S30_BAND_MAPPING` and `HLS_REQUIRED_BANDS` to `src/data_engine/io/planetary_computer_fetcher.py`
- [x] 2.3 Implement `HLSPlanetaryComputerFetcher` plus `HLSL30Fetcher` / `HLSS30Fetcher`: collection selection, band validation, windowed clip, nearest resampling for Fmask, `uint8` Fmask output with nodata 255, explicit scale and pre-scale nodata conversion for reflectance
- [x] 2.4 Implement HLS `_create_mtl_metadata` with `product`, `tile`, `proj:epsg`, sun angles and `path`/`row = None`; record `mask_clouds`, `cloud_masker`, `roi_cloud_cover`
- [x] 2.5 Export the new classes from `src/data_engine/io/__init__.py`
- [x] 2.6 Unit tests: band mapping, scaling, Fmask dtype, no bilinear on Fmask, MTL fields
  - File: `tests/test_planetary_computer_fetcher.py` (new `TestHLSPlanetaryComputerFetcher` class); mocked STAC items, no network.

## 3. HLS Fmask masker

- [x] 3.1 Implement `HlsFmaskMasker` in `src/data_engine/preprocess/cloud_mask.py` mirroring the `CloudMasker` API (`create_mask`, `apply_mask`, `compute_cloud_coverage`) with HLS-specific flags
- [x] 3.2 Export it from `src/data_engine/preprocess/__init__.py`
- [x] 3.3 Unit tests on synthetic arrays: cloud, shadow, snow, water, fill, and mixed flags; verify no Landsat bit assumptions leak in
  - File: `tests/test_pipeline.py` or a new `tests/test_cloud_mask.py`.

## 4. ROI cloud-cover pre-check

- [x] 4.1 Add `max_roi_cloud_cover: float = 0.30` to the HLS fetcher constructor and `fetch_scenes`
- [x] 4.2 Add a Fmask-first download step that clips Fmask to the ROI and computes the flagged fraction before any reflectance band is fetched
- [x] 4.3 Implement rejection, directory cleanup, logging, and continuation to the next candidate; final `NoSceneFoundError` when all candidates fail
- [x] 4.4 Unit tests: low STAC cloud / high ROI cloud rejection, threshold override, cleanup, missing-Fmask error
  - File: `tests/test_planetary_computer_fetcher.py`.

## 5. Optional cloud masking

- [x] 5.1 Add `mask_clouds: bool = False` to HLS `fetch_scenes` and thread it into the band writer
- [x] 5.2 When `False`, write all bands unchanged; when `True`, apply the cached HLS Fmask mask to reflectance only
- [x] 5.3 Unit tests: default output has no introduced NaN; masked output has identical NaN pattern in all reflectance bands; Fmask always finite
  - File: `tests/test_planetary_computer_fetcher.py`.

## 6. GUI and docs

- [x] 6.1 Add `HLS_L30 = "hls-l30"` / `HLS_S30 = "hls-s30"` to `app/core/config.py` and both ids to `SATELLITES`
- [x] 6.2 Extend `collection_for` and `build_fetcher` in `app/core/catalog.py`
- [x] 6.3 Add the `mask_clouds` checkbox to the Download tab and bind it in `app/ui/views.py` / session config
- [x] 6.4 Update `app/help_text.py` band lists and the OpenSpec-linked user docs
- [x] 6.5 Update existing GUI tests for the new satellite choices and flag
  - Files: `tests/gui/test_catalog.py`, `test_views_search.py`, `test_views_download.py`, `test_help.py`.

## 7. Verification gates

- [x] 7.1 `PYTHONPATH=src python -m pytest tests/test_planetary_computer_fetcher.py tests/test_pipeline.py tests/gui/test_catalog.py tests/gui/test_views_download.py -q`
  - `134 passed, 80 warnings in 50.65s`
- [x] 7.2 `PYTHONPATH=src python -m pytest -q` (full suite)
  - First pass: `755 passed, 716 warnings in 74.16s (0:01:14)`.
  - Final pass after the smoke tests were added: `779 passed, 2 skipped, 726 warnings in 77.81s (0:01:17)` (the 2 skips are the opt-in slow/network smoke tests).
- [x] 7.3 One slow/network smoke test per product, using `sample/Extent.geojson`, writing to a hidden dot-directory under `/tmp/opencode`, verifying clipped shape, CRS, MTL fields and the `mask_clouds=False` byte-level rawness. Do not launch the full archive download.
  - `tests/test_hls_smoke.py` (opt-in with `HLS_SMOKE=1`), output under `/tmp/opencode/.hls-smoke/.{hls-l30,hls-s30}/`.
  - `HLS_SMOKE=1 PYTHONPATH=src python -m pytest tests/test_hls_smoke.py -q` → `2 passed, 31 warnings in 72.00s (0:01:11)`; after the grid check: `2 passed, 1 warning in 29.52s`.
  - L30: `HLS.L30.T39RTQ.2024153T071432.v2.0`, 2024-06-01, clipped `(471, 494)`, EPSG:32639, Fmask `uint8` nodata 255, `roi_cloud_cover=0.0`, `mask_clouds=False`.
  - S30: `HLS.S30.T39RTQ.2024155T072619.v2.0`, 2024-06-03, clipped `(471, 494)`, EPSG:32639, Fmask `uint8` nodata 255, `roi_cloud_cover=0.026483405967147156`, `mask_clouds=False`.
  - Reflectance compared against an independent raw COG window read: `np.testing.assert_allclose(..., equal_nan=True)` passed for both products.
- [x] 7.4 Report results verbatim; no scene is declared usable unless ROI cloud fraction, mask flag and provenance are present in its MTL.json.
  - Both scenes' `MTL.json` contain `product`, `tile=39RTQ`, `proj:epsg=32639`, `path=None`, `row=None`, `roi_cloud_cover`, `mask_clouds=False`, `cloud_masker=HlsFmaskMasker-hls-v2.0`, `sr_scale=0.0001`, `fmask_nodata=255`; see 7.3 for the measured fractions.
