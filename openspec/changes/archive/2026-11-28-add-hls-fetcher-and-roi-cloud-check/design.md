# Design

## Decisions

1. **One fetcher class, two products.** `HLSPlanetaryComputerFetcher` takes
   `product` (`"L30"` or `"S30"`) and derives `collection = "hls2-" +
   product.lower()`. Two thin subclasses (`HLSL30Fetcher`, `HLSS30Fetcher`) are
   exported for the GUI factory, avoiding duplicated download logic.

2. **Reuse the existing fetcher skeleton, not its pixel writer.** The parent
   `PlanetaryComputerLandsatFetcher` supplies `_normalize_geometry`,
   `_normalize_dates`, `_search_scenes_by_bbox`, `_filter_full_coverage` and
   `_find_existing_scene`. HLS overrides `BAND_MAPPING`, `REQUIRED_BANDS`,
   `download_and_clip_bands`, `_create_mtl_metadata` and `fetch_scenes`.

3. **QA is never reprojected with bilinear interpolation.** The current Landsat
   path at `planetary_computer_fetcher.py:595-600` uses `Resampling.bilinear`
   for every band, which would corrupt a bit-field Fmask. The HLS writer uses
   `Resampling.nearest` for `Fmask` and writes it with its **source dtype
   `uint8` and source nodata `255`** (both measured on real MPC assets).
   Reflectance uses `Resampling.bilinear` only when a CRS change is genuinely
   required.

4. **Scale and nodata explicitly.** HLS STAC assets in `hls2-l30` / `hls2-s30`
   carry no `raster:bands` scale/offset. Measured source arrays are `int16`
   with nodata `-9999`; the fetcher applies `SR_SCALE = 0.0001` (HLS v2.0
   surface reflectance) to reflectance/thermal bands and converts raw `-9999`
   to NaN **before** scaling, so it never becomes `-0.9999`. Fmask integers are
   copied unchanged. The constant lives in one place and is asserted in tests
   against sampled source pixel values.

5. **Dedicated Fmask masker.** `HlsFmaskMasker` in
   `src/data_engine/preprocess/cloud_mask.py` interprets HLS v2.0 Fmask flags
   (cloud, cloud shadow, snow/ice, water, fill). A real MPC probe over
   `sample/Extent.geojson` measured `uint8` values including 64, 96, 128, 160,
   192, 224 (plus low-bit variants 66/68/70/…/244 in S30) and `255` as nodata;
   bits 6 and 7 are set on every valid pixel. The exact class-to-bit map MUST be
   confirmed from the NASA HLS v2.0 User Guide in task 2.1 before it is encoded
   — no guessed bit definitions. Landsat QA_PIXEL semantics are not reused;
   `include_water` and `include_snow` follow the existing `CloudMasker` API.

6. **ROI cloud check before reflectance download.** Order per candidate:
   sign item → read/clip Fmask to ROI bounds → compute cloudy-pixel fraction
   with `HlsFmaskMasker` → reject if `> max_roi_cloud_cover` → otherwise
   download the remaining bands. This mirrors `min_coverage_ratio`: rejection
   deletes the partial scene directory, logs the measured fraction, and the
   loop continues to the next item. STAC `eo:cloud_cover` remains only a coarse
   catalog pre-filter.

7. **Masking is opt-in.** `fetch_scenes(..., mask_clouds: bool = False)`. When
   `False`, reflectance arrays are written as rescaled floats with no NaN
   injection; Fmask is always written unmodified. When `True`, reflectance is
   set to NaN wherever the HLS Fmask says bad, using the same mask already
   computed for the ROI check (cached per item). The GUI exposes a checkbox
   bound to this argument.

8. **No silent fallbacks.** Missing Fmask asset, unreadable Fmask, or an
   Fmask/reflectance grid mismatch raises `DownloadError`; no scene is accepted
   with an assumed cloud fraction.

## Integration points (verified in the current tree)

- `app/core/config.py:25-30` — satellite identifiers / `SATELLITES` tuple.
- `app/core/catalog.py:57-70` — `collection_for`; `:90-118` — `build_fetcher`.
- `app/ui/views.py:224` — satellite combobox; Download tab for the new flag.
- `app/help_text.py:43` — band list shown to users.
- `src/data_engine/io/planetary_computer_fetcher.py:133-176` — fetcher init;
  `:198-303` — `fetch_scenes` loop; `:525-660` — Landsat windowed download;
  `:660-740` — MTL writer.
- `src/data_engine/preprocess/cloud_mask.py:18-179` — existing masker API to
  mirror; `src/data_engine/preprocess/__init__.py` — export point.
- `sample/` — holds `sample.geojson` and `Farms_subset.geojson`; add
  `Extent.geojson` here.

## Verification strategy

Unit tests use synthetic Fmask arrays for bit semantics and stubbed STAC items
for the accept/reject loop — no network. One integration smoke test reads a
real HLS Fmask asset over `sample/Extent.geojson` and is marked slow/network.
The ROI file is committed so the test is reproducible on any machine.

## Risks

- HLS tiles are MGRS, not WRS-2; scene directories and `MTL.json` fields must
  use MGRS tile id and `proj:epsg`, with WRS path/row left `None`.
- L30/S30 overpasses need sun angles from item properties; angle assets (SZA,
  SAA, VZA, VAA) exist but are not required for the initial METRIC-compatible
  scene layout.
