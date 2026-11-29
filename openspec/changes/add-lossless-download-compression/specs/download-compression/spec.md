# Spec Delta

## Purpose

Defines how downloaded ROI-clipped scenes are compressed on disk so that
scientific pixel values stay intact while storage stays minimal, with Zarr
supported as a first-class output alongside the existing GeoTIFF contract.

## ADDED Requirements

### Requirement: Lossless compression is the default for downloaded rasters
Every downloaded band SHALL be stored with a lossless codec; the default
profile SHALL use ZSTD level 3 with a predictor (2 for integer bands, 3 for
floating-point products). Lossy codecs and value quantization SHALL NOT be
used for downloaded scientific data.

#### Scenario: Default band download
- **WHEN** a scene is downloaded with no compression options specified
- **THEN** each band is written as ZSTD-compressed GeoTIFF with the appropriate predictor and the original band name

#### Scenario: Lossy codec rejected
- **WHEN** a caller requests JPEG or another lossy/quantizing codec for a downloaded band
- **THEN** the request is rejected with a clear error and no data is written

#### Scenario: ZSTD unavailable
- **WHEN** the raster library does not offer ZSTD compression
- **THEN** the system falls back to DEFLATE level 6 with predictor 2 and reports the fallback, without losing data

### Requirement: Downloader exposes an explicit output-format flag
The downloader SHALL accept an `output_format` flag with the values `geotiff`
and `zarr`, defaulting to `geotiff`, on every fetcher/scene-download entry
point, on the desktop Download tab and on the CLI download command; invalid
values SHALL be rejected before any download starts.

#### Scenario: Engine flag selects Zarr
- **WHEN** a download is requested with the output-format flag set to `zarr`
- **THEN** the scene is saved as a Zarr store instead of GeoTIFF bands

#### Scenario: Default compatibility
- **WHEN** the flag is omitted
- **THEN** `.tif` band files with the current names and metadata are produced so existing readers keep working

#### Scenario: Desktop selector
- **WHEN** a user selects Zarr in the Download tab and starts a download
- **THEN** the downloader receives the same `zarr` flag value as a programmatic caller

#### Scenario: Invalid format
- **WHEN** an unsupported output format is passed to the downloader
- **THEN** the request fails immediately with a clear error and no scene directory is written

### Requirement: Compression profile is configurable and persisted
The system SHALL let callers and desktop users choose a compression profile
(fast/default/maximum) and SHALL persist the GUI choice across sessions;
profiles SHALL map to documented codec levels for each output format.

#### Scenario: Engine profile
- **WHEN** a download is requested with the maximum compression profile
- **THEN** the selected format uses its documented high-level codec settings

#### Scenario: GUI preference survives restart
- **WHEN** a user selects Zarr and a compression level in Settings and restarts the application
- **THEN** subsequent downloads use the saved format and level

### Requirement: Zarr output is supported
The system SHALL support writing a downloaded scene as a Zarr store with at
least one band per array, Blosc+ZSTD compression, shuffle and chunks no larger
than 256×256 pixels; Zarr v2 SHALL be the default interchange format and v3
SHALL be selectable. Sharding and a single-file archive SHALL be available as
optional layouts.

#### Scenario: Zarr scene download
- **WHEN** a scene is downloaded with `output_format="zarr"`
- **THEN** a Zarr store containing every requested band, georeferencing attributes and an MTL.json sidecar is created

#### Scenario: Zarr version selection
- **WHEN** a caller requests Zarr v3
- **THEN** the resulting store is readable through a standard Zarr reader and contains the same bands and values as v2

#### Scenario: Single-file Zarr bundle
- **WHEN** a caller requests the archive layout
- **THEN** the Zarr store is delivered as one file while remaining readable by a standard Zarr reader

### Requirement: Post-download workflows accept both formats
The system SHALL resolve bands transparently from GeoTIFF or Zarr scenes so
that selecting Zarr does not disable index generation or METRIC presets.

#### Scenario: Index from Zarr scene
- **WHEN** a scene downloaded as Zarr is selected for NDVI generation
- **THEN** the index is computed from the Zarr bands and written with the scene's CRS and transform

#### Scenario: METRIC preset from Zarr scene
- **WHEN** a METRIC preset is run on a Zarr-only scene
- **THEN** the required bands are made available to the existing pipeline without changing the stored Zarr data

### Requirement: Compressed data is byte-exact and georeferenced
For every supported format and profile, reading a downloaded band back SHALL
yield exactly the original values, dtype, NaN/nodata markers, CRS and transform;
scene metadata (including MTL.json) SHALL remain available.

#### Scenario: Integer band round-trip
- **WHEN** an integer Landsat band with nodata pixels is downloaded and read back
- **THEN** every pixel, the dtype, the nodata marker and the CRS/transform are identical to the source

#### Scenario: Float product round-trip
- **WHEN** a floating-point product containing NaN nodata is compressed and read back
- **THEN** all finite values and all NaN positions are preserved exactly

### Requirement: Multi-date scenes can be stored as one Zarr stack
When multiple dates are downloaded into Zarr, the system SHALL store them in a
single time-chunked array so that a reader can access one date without reading
the whole stack.

#### Scenario: Time-series download
- **WHEN** three dates of the same ROI are downloaded into one Zarr stack
- **THEN** the stack has a time dimension with one chunk per date and reading a single date returns exactly that date's pixels

### Requirement: ROI GeoJSON sidecar is gzip-compressed
The ROI GeoJSON written alongside downloaded data SHALL be gzip-compressed
while remaining readable as GeoJSON after decompression.

#### Scenario: Compressed ROI sidecar
- **WHEN** a download writes its ROI sidecar
- **THEN** the sidecar is gzip-compressed and decompresses to the original GeoJSON feature collection
