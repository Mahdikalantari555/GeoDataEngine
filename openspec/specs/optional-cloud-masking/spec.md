# optional-cloud-masking Specification

## Purpose

Raw downloads and analysis-ready downloads are different products. The system
SHALL make NaN masking of reflectance an explicit download option so that an
unmasked scene is never silently altered.

## Requirements

### Requirement: mask_clouds flag
`fetch_scenes` and the GUI Download tab SHALL accept `mask_clouds: bool` with
default `False`.

#### Scenario: default is raw
- **WHEN** a caller downloads a scene without specifying `mask_clouds`
- **THEN** every reflectance band contains the rescaled source values with no NaN introduced by the engine

#### Scenario: explicit masking
- **WHEN** a caller downloads with `mask_clouds=True`
- **THEN** reflectance pixels flagged by `HlsFmaskMasker` are set to NaN

### Requirement: Fmask is never modified
Regardless of `mask_clouds`, the system SHALL write `Fmask` with its original
integer bit values and SHALL NOT set those values to NaN.

#### Scenario: masked download keeps QA
- **WHEN** `mask_clouds=True` and a reflectance pixel is NaN because of cloud
- **THEN** the corresponding Fmask pixel still holds its raw integer class/flag value

### Requirement: mask reuse and consistency
When `mask_clouds=True`, the system SHALL use the same Fmask mask that was used
for the ROI cloud-cover check, and SHALL apply it identically to every
reflectance band in the scene.

#### Scenario: identical masks across bands
- **WHEN** a masked HLS scene is written
- **THEN** the NaN pattern in `blue`, `green`, `red`, `nir08`, `swir16`, `swir22` and `lwir11` is identical

### Requirement: provenance in metadata
Each scene's `MTL.json` SHALL record `mask_clouds`, the masker name/version and
the measured `roi_cloud_cover`, so a masked product is never presented as a raw
acquisition.

#### Scenario: masked metadata
- **WHEN** a masked scene is downloaded
- **THEN** `MTL.json` contains `mask_clouds: true` and `cloud_masker: "HlsFmaskMasker"`
