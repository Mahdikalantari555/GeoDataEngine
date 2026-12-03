# Data Engine — Remote Sensing & Energy Balance Pipeline

`data_engine` is the scientific remote sensing processing engine of the GeoFoundation platform. It provides automated processing pipelines for Landsat (METRIC evapotranspiration model) and Sentinel-2 imagery, including surface radiation balance, aerodynamic roughness, and energy flux estimation.

## Capabilities

- **METRIC ETa Pipeline**: Full implementation of Mapping Evapotranspiration with Internalized Calibration (Allen et al., 2007) for Landsat 4-9 imagery.
- **Surface Properties & Radiation Balance**:
  - Albedo, NDVI, SAVI, EVI, NDWI calculation.
  - Surface emissivity and roughness length ($z_{0m}$) modeling.
  - Shortwave and longwave net radiation ($R_n$).
- **Energy Balance & Turbulent Fluxes**:
  - Soil heat flux ($G$).
  - Sensible heat flux ($H$) with aerodynamic resistance and CIMEC iteration.
  - Latent heat flux ($\lambda ET$) and actual evapotranspiration ($ET_a$, $ET_r F$).
- **Automated Anchor Pixel Selection**:
  - Cold pixel (well-watered alfalfa/crop reference) and hot pixel (dry bare agricultural soil).
- **Sentinel-2 Processing**:
  - Scene querying, tile downloads, multi-band preprocessing, and vegetation index timeseries.
- **Sentinel-1 Processing**:
  - GRD scene querying and ROI-clipped downloads from the Planetary Computer.
  - The GRD COGs carry ground control points rather than a CRS, so bands are
    warped to UTM with a thin-plate spline. This needs the GDAL Python
    bindings (`conda install -c conda-forge gdal`).

## Architecture

```text
src/data_engine/
  core/            DataCube abstraction, physical constants, quality control
  io/              Landsat and meteorological data readers (GeoTIFF, NetCDF, CSV)
  preprocess/      Cloud/shadow masking, nodata handling, radiometric calibration
  surface/         Vegetation indices (NDVI, SAVI), albedo, emissivity, roughness
  radiation/       Net radiation, shortwave and longwave components
  energy_balance/  Soil, sensible, and latent heat fluxes
  calibration/     Anchor pixel selection (hot/cold) and dT calibration
  et/              Daily and instantaneous ET calculation, reference ET fraction
  landsat/         Landsat-specific METRIC pipeline orchestrator
  sentinel/        Sentinel-2 querying, processing, and pipeline
  weather/         Meteorological data interpolation and fetchers
  validation/      Energy balance closure and flux sanity checks
  cli/             Click CLI command interface (`data-engine`)

app/                 Tkinter desktop GUI (search / download / indices / settings)
  core/              toolkit-free logic: config, ROI, indices, presets, bootstrap
  ui/                Tkinter views plus the testable toolkit abstraction
```

## Installation

Run in the **`geospatial` conda environment**:

```bash
conda run -n geospatial pip install -e libs/data_engine
```

Optional extras:
```bash
pip install -e ".[gui]"   # pyshp, for the desktop GUI's Shapefile support
pip install -e ".[rs]"    # plotting, cartopy, sentinelsat
pip install -e ".[dev]"   # pytest, pytest-cov
```

## Python API Usage

```python
from data_engine.io import LandsatReader, MeteoReader
from data_engine.pipeline import METRICPipeline

# Initialize METRIC pipeline with configuration and area of interest
pipeline = METRICPipeline(
    config={"elevation": 1200.0, "latitude": 29.5},
    roi_path="path/to/aoi.geojson",
)

# Run end-to-end processing on a Landsat scene
results = pipeline.run(
    landsat_dir="path/to/LC08_L1TP_...",
    meteo_path="path/to/hourly_meteo.csv",
    output_dir="output/metric/",
)

print(f"ETa calculated. Mean daily ET: {results['et_24h'].mean():.2f} mm/day")
```

## CLI Usage

```bash
# Run METRIC ETa pipeline from terminal
data-engine run-metric \
  --scene-dir /path/to/LC08_scene/ \
  --weather /path/to/weather.csv \
  --output /path/to/output/ \
  --roi /path/to/field.geojson
```


## Lossless scene downloads

The Planetary Computer downloaders write **lossless** scene data by default.
GeoTIFF bands use ZSTD level 3 with a dtype-aware predictor (2 for integer,
3 for float) and are only tiled for grids ≥256 px; when ZSTD is unavailable
GDAL silently falls back to DEFLATE level 6. Zarr output uses Blosc + ZSTD +
byte shuffle with `(256, 256)` chunks, v2 by default (v3 selectable). No codec
changes pixel values: dtype, NaN/nodata positions, CRS, transform and the
`MTL.json` sidecar are preserved byte-for-byte.

Select the format and named profile in Python, on the CLI or in the GUI:

```python
from data_engine.io.planetary_computer_fetcher import PlanetaryComputerLandsatFetcher

fetcher = PlanetaryComputerLandsatFetcher()
fetcher.fetch_scenes(
    roi_geometry, ("2024-06-01", "2024-06-30"), "scenes/",
    output_format="zarr",            # or "geotiff" (default)
    compression_profile="maximum",   # fast | default | maximum
)
```

```bash
# Download to a single Zarr store with the fastest profile
data-engine download --roi sample/sample.geojson -o scenes/ \
  --satellite landsat-8 -s 2024-06-01 -e 2024-06-30 \
  --format zarr --compression-profile fast
```

For downstream code that requires `<band>.tif` paths, use
`data_engine.io.compression.materialize_geotiff(scene_dir, band, target)` —
it writes a temporary GeoTIFF copy and leaves the Zarr store untouched.
The ROI is stored alongside the scenes as gzip-compressed GeoJSON
(`roi.geojson.gz`), readable with `read_roi_sidecar()`.

Benchmarks on the `sample/sample.geojson` ROI: GeoTIFF ZSTD+predictor is
~1.48× smaller than LZW and Zarr Blosc-ZSTD+shuffle ~1.60–1.68×, all with
exact round-trips. See
`openspec/changes/add-lossless-download-compression/benchmark.md`.

## HLS S30 red-edge bands

HLS v2.0 S30 (Sentinel-2) scenes carry four bands that are **not** in the
default download set: red-edge 1/2/3 (`B05`, `B06`, `B07`) and narrow NIR
(`B8A`). The fetcher exposes them as `rededge05`, `rededge06`, `rededge07`
and `nir08a` via `HLS_S30_RED_EDGE_BANDS`. They are opt-in — pass a custom
`bands` list so default download size and L30 behaviour are unchanged:

```python
from data_engine.io.planetary_computer_fetcher import (
    HLS_S30_RED_EDGE_BANDS, HLS_S30_REQUIRED_BANDS, HLSS30Fetcher,
)

bands = list(HLS_S30_REQUIRED_BANDS) + list(HLS_S30_RED_EDGE_BANDS)
fetcher = HLSS30Fetcher(max_cloud_cover=100.0, bands=bands)
# fetcher.BAND_MAPPING maps: blue->B02, green->B03, red->B04, nir08->B08,
# swir16->B11, swir22->B12, rededge05->B05, rededge06->B06,
# rededge07->B07, nir08a->B8A, fmask->Fmask.
```

`examples/download_hls_s30_red_edge.py` is a complete, runnable example that
screens scenes on the ROI-clipped Fmask (never on the whole-tile STAC
`eo:cloud_cover`) and writes only the reflectance of scenes that pass:

```bash
python examples/download_hls_s30_red_edge.py \
  --roi sample/Farms_subset.geojson \
  --start 2023-01-01 --end 2023-03-01 \
  --max-cloud-pixels 0.10 \
  --out /tmp/opencode/hls_s30_red_edge
```

## Desktop GUI

`app/` provides a Tkinter desktop app for users who do not want a terminal:
STAC search over Planetary Computer, ROI-clipped downloads, spectral indices
and optional METRIC presets, with a self-bootstrapping `.venv`.

```bash
python -m app.main            # first run creates .venv and installs essentials
python -m app.main --version  # print the version
python -m app.main --help     # all launcher flags
```

See [`app/README.md`](app/README.md) for the first-run flow, the mirror
fallback, the portable-folder packaging (`pyinstaller app/GeoDataEngine.spec`)
and the output layout. The GUI reuses the engine's fetchers and vendored
spectral helpers and never requires a conda environment.

## Invariants & Design Principles

1. **Independent scientific engine**: `data_engine` never imports `geomemory`, `geoagent`, or server layers.
2. **Numeric stability**: All band math guards against division by zero and propagates nodata masks explicitly.
3. **Pure processing**: Functional or DataCube-based operations without side effects on source raster files.
