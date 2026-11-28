# hls-fetcher Specification

## Purpose

GeoDataEngine SHALL be able to search, clip and download HLS v2.0 L30 and S30
scenes from Planetary Computer, producing scene folders compatible with the
existing downstream reader/METRIC layout without reusing Landsat QA semantics.

## Requirements

### Requirement: HLS collections and band mapping
The system SHALL expose `HLSPlanetaryComputerFetcher` for MPC collections
`hls2-l30` and `hls2-s30`, mapping the internal bands
`blue`, `green`, `red`, `nir08`, `swir16`, `swir22` and the quality band
`fmask` to the asset names defined by each product (L30: B02/B03/B04/B05/B06/B07;
S30: B02/B03/B04/B08/B11/B12), plus `lwir11` = B10 for L30.

#### Scenario: L30 band names
- **WHEN** an L30 fetcher is constructed with the default band set
- **THEN** it requests assets `B02`, `B03`, `B04`, `B05`, `B06`, `B07`, `B10` and `Fmask`

#### Scenario: S30 band names
- **WHEN** an S30 fetcher is constructed with the default band set
- **THEN** it requests assets `B02`, `B03`, `B04`, `B08`, `B11`, `B12` and `Fmask`, and does not request `B10`

### Requirement: HLS reflectance scaling, nodata and Fmask dtype
The system SHALL apply the HLS v2.0 surface-reflectance scale (`0.0001`) to
reflectance and thermal assets, SHALL convert the source nodata value `-9999`
to NaN before scaling, SHALL write reflectance as floating-point GeoTIFFs, and
SHALL write `Fmask` with its source `uint8` dtype, integer values and nodata
`255` preserved exactly.

#### Scenario: reflectance values
- **WHEN** a reflectance asset with raw value 1000 is downloaded
- **THEN** the stored pixel value is 0.1

#### Scenario: reflectance nodata
- **WHEN** a reflectance pixel has the raw value -9999
- **THEN** the stored value is NaN, not -0.9999

#### Scenario: Fmask values unchanged
- **WHEN** an Fmask asset with raw value 192 is downloaded
- **THEN** the stored pixel value is exactly 192, the raster dtype is `uint8`, and nodata is 255

### Requirement: Fmask reprojection preserves bit values
The system SHALL use nearest-neighbour resampling whenever `Fmask` is
reprojected to the ROI grid, and SHALL NOT use bilinear or cubic resampling on
that asset.

#### Scenario: reprojected Fmask
- **WHEN** the source tile CRS differs from the ROI target CRS
- **THEN** every stored Fmask value equals a value present in the source asset

### Requirement: HLS scene metadata
The system SHALL write an `MTL.json` per downloaded scene containing the scene
id, datetime, product (`L30` or `S30`), MGRS tile, `proj:epsg`, sun angles and a
plain-language note that WRS path/row do not apply to HLS.

#### Scenario: HLS MTL
- **WHEN** an HLS scene is downloaded
- **THEN** `MTL.json` exists and contains `product`, `tile` and `proj:epsg`, with `path`/`row` set to `None`

### Requirement: GUI exposes HLS
The system SHALL offer `hls-l30` and `hls-s30` in the GUI satellite selector and
SHALL route them to the matching fetcher through `catalog.build_fetcher`.

#### Scenario: GUI search
- **WHEN** the user selects `hls-s30` and searches the ROI
- **THEN** search results come from collection `hls2-s30`
