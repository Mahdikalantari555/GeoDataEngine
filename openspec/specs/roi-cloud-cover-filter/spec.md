# roi-cloud-cover-filter Specification

## Purpose

Scene-level `eo:cloud_cover` is not a valid predictor of usability inside a
small ROI. The system SHALL measure cloud cover on the clipped Fmask grid and
reject scenes whose ROI cloud fraction exceeds the configured limit, using the
same skip-and-cleanup behaviour as `min_coverage_ratio`.

## Requirements

### Requirement: ROI cloud cover measured from Fmask
Before downloading reflectance bands for a candidate HLS scene, the system
SHALL clip that scene's Fmask to the ROI, compute the fraction of pixels
flagged as cloud, cloud shadow or snow/ice by `HlsFmaskMasker`, and record that
fraction in the scene result.

#### Scenario: clean ROI
- **WHEN** the clipped Fmask has 5 % flagged pixels and `max_roi_cloud_cover` is 0.30
- **THEN** the scene proceeds to reflectance download and the result records `roi_cloud_cover = 0.05`

#### Scenario: cloudy ROI despite low STAC cloud cover
- **WHEN** STAC `eo:cloud_cover` is 5 % but the clipped Fmask is 95 % flagged
- **THEN** the scene is rejected on the ROI measurement, not accepted on the STAC value

### Requirement: rejection and cleanup
When a scene is rejected for ROI cloud cover, the system SHALL log the measured
fraction and threshold, remove any partially created scene directory, and
continue with the next candidate scene.

#### Scenario: rejected scene leaves no files
- **WHEN** a candidate scene is rejected for ROI cloud cover
- **THEN** its scene directory does not exist afterwards and later candidates are still evaluated

#### Scenario: all candidates rejected
- **WHEN** every candidate exceeds `max_roi_cloud_cover`
- **THEN** `fetch_scenes` raises `NoSceneFoundError` naming the measured threshold

### Requirement: configurable threshold
The limit SHALL be configurable via `max_roi_cloud_cover` as a fraction in
`[0, 1]` with default `0.30`, and SHALL be independent of `max_cloud_cover`
(the scene-level STAC filter).

#### Scenario: threshold override
- **WHEN** the caller passes `max_roi_cloud_cover=0.10`
- **THEN** a scene with 15 % ROI cloud cover is rejected

### Requirement: missing Fmask is a hard error
The system SHALL NOT assume a cloud fraction when the Fmask asset is missing or
unreadable; it SHALL raise `DownloadError` for that scene.

#### Scenario: no Fmask asset
- **WHEN** an HLS item has no `Fmask` asset
- **THEN** the scene fails with `DownloadError` and is not accepted as cloud-free

### Requirement: test ROI
The repository SHALL include `sample/Extent.geojson` (the Khuzestan ROI from
`Data/RoI/Extent.geojson`) and tests SHALL use it to exercise clipping and the
ROI cloud-cover filter.

#### Scenario: ROI loader
- **WHEN** `sample/Extent.geojson` is loaded by the ROI helper
- **THEN** it yields one valid polygon with bounds near longitude 48.2–48.4, latitude 30.96–31.10
