# Proposal

## Why

The thesis needs a denser, harmonised time series over the Khuzestan sugarcane
ROI. HLS v2.0 delivers L30 and S30 observations on one 30 m MGRS grid every
2–3 days, but GeoDataEngine has no HLS fetcher at all (zero references to HLS
in `src/`, `app/`, config or docs).

The existing Landsat archive also exposed a concrete selection defect: scenes
were accepted on scene-level `eo:cloud_cover` (< 30 %) while the clipped ROI was
100 % cloud (7 of 606 scenes ended up fully NaN after masking). Cloud cover
must therefore be evaluated **inside the ROI**, not from the STAC footprint
metadata.

Finally, post-hoc masking destroyed raw reflectance values. A download must be
able to leave pixels untouched when masking is not requested, so raw and masked
outputs can coexist and be compared.

## What Changes

- New `HLSPlanetaryComputerFetcher` with L30 and S30 variants for MPC
  collections `hls2-l30` and `hls2-s30`; ROI-clipped download of reflectance,
  thermal and Fmask assets with correct HLS scaling and `uint8` Fmask dtype
  (nodata 255), both measured on real MPC assets.
- New `HlsFmaskMasker` implementing NASA HLS v2.0 Fmask semantics. Landsat
  `CloudMasker` (QA_PIXEL bits) is explicitly **not** reused for HLS.
- ROI cloud-cover pre-check: fetch and clip Fmask first, compute the cloudy
  fraction over the ROI, and reject the scene when it exceeds
  `max_roi_cloud_cover` (default 0.30). Rejection follows the existing
  `min_coverage_ratio` behaviour: clean up the partial scene directory, log the
  reason, and try the next candidate.
- New download flag `mask_clouds` (default `False`). When `False`, no band is
  modified and Fmask stays intact; when `True`, reflectance bands are masked to
  NaN with `HlsFmaskMasker`. The flag is exposed on `fetch_scenes` and on the GUI
  Download tab.
- Add `sample/Extent.geojson` (Khuzestan ROI from `Data/RoI/Extent.geojson`) and
  use it in ROI/clipping/cloud-filter tests.
- Register `hls-l30` and `hls-s30` in GUI constants, catalog collection mapping,
  fetcher factory, help text and test fixtures.

## Capabilities

### New Capabilities
- `hls-fetcher`: HLS L30/S30 STAC search, ROI-clipped download, scaling, MTL
  metadata and GUI registration.
- `roi-cloud-cover-filter`: ROI-based cloud-cover acceptance check using Fmask,
  with scene rejection and cleanup.
- `optional-cloud-masking`: `mask_clouds` flag controlling whether reflectance
  pixels are set to NaN.

### Modified Capabilities
- `gui-desktop`: adds two satellite choices and the cloud-mask toggle; existing
  search/download behaviour for Landsat and Sentinel is unchanged.

## Impact

- Affected code: `src/data_engine/io/planetary_computer_fetcher.py`,
  `src/data_engine/preprocess/cloud_mask.py` (+ `hls` masker),
  `src/data_engine/io/__init__.py`, `app/core/{config,catalog,views,help_text}.py`,
  `tests/`, `sample/Extent.geojson`.
- Dependencies: none new — `rasterio`, `pystac-client`, `planetary-computer`,
  `shapely` and `numpy` are already in the lite stack.
- Data: one extra small Fmask asset is read per candidate scene.
- Systems: Fedora dev machine and Windows GUI; no change to existing scenes.
- Breaking: none. Defaults preserve current Landsat/Sentinel behaviour.
