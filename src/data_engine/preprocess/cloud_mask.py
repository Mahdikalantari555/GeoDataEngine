"""Cloud Masking module for Landsat data.

This module provides cloud and cloud shadow detection functionality
using the Landsat QA pixel band.
"""


import numpy as np
import xarray as xr

from ..core.datacube import DataCube


class CloudMaskerError(Exception):
    """Base exception for CloudMasker errors."""


class CloudMasker:
    """
    Cloud and shadow detection using Landsat QA pixel band.

    This class implements Fmask-like cloud detection using the QA pixel band
    from Landsat Collection 2 Level-2 data.

    Attributes:
        cloud_confidence_threshold: Minimum confidence level for cloud detection
        dilate_pixels: Number of pixels to dilate cloud mask

    Example:
        >>> masker = CloudMasker()
        >>> mask = masker.create_mask(cube.get('qa_pixel'))
        >>> clear_cube = masker.apply_mask(cube, mask)
    """

    # QA pixel bit flags for Landsat 8/9 Collection 2
    # See: https://www.usgs.gov/landsat-missions/landsat-collection-2-level-2-quality-assessment-band
    QA_CIRRUS_BIT = 2
    QA_DILATED_CLOUD_BIT = 1
    QA_CLOUD_BIT = 3
    QA_CLOUD_SHADOW_BIT = 4
    QA_SNOW_BIT = 5
    QA_CLEAR_BIT = 6
    WATER_BIT = 7

    # Cloud confidence levels (bits 8-9)
    CONFIDENCE_LOW = 0
    CONFIDENCE_MEDIUM = 1
    CONFIDENCE_HIGH = 2
    CONFIDENCE_LCD = 3  # Low confidence cloud detection

    def __init__(
        self,
        cloud_confidence_threshold: int = CONFIDENCE_MEDIUM,
        dilate_pixels: int = 3,
        include_snow: bool = False,
        include_water: bool = True,
    ):
        """
        Initialize the CloudMasker.

        Args:
            cloud_confidence_threshold: Minimum cloud confidence level
                0 = Low, 1 = Medium, 2 = High, 3 = LCD
            dilate_pixels: Number of pixels to dilate cloud mask
            include_snow: Whether to mask snow as cloud
            include_water: Whether to treat water as clear (True) or cloud (False)
        """
        self.cloud_confidence_threshold = cloud_confidence_threshold
        self.dilate_pixels = dilate_pixels
        self.include_snow = include_snow
        self.include_water = include_water

    def create_mask(
        self,
        qa_pixel: xr.DataArray | np.ndarray,
        confidence_override: int | None = None,
    ) -> xr.DataArray:
        """
        Create a cloud mask from the QA pixel band.

        Args:
            qa_pixel: QA pixel band data array
            confidence_override: Optional override for cloud confidence threshold

        Returns:
            Boolean DataArray where True = clear, False = cloud/shadow

        Raises:
            CloudMaskerError: If input data is invalid
        """
        if qa_pixel is None:
            raise CloudMaskerError("QA pixel band is required")

        # Convert to numpy array with proper dtype
        if isinstance(qa_pixel, xr.DataArray):
            qa_values = qa_pixel.values
            # Ensure proper integer type for bit operations
            if qa_values.dtype.kind not in ['u', 'i']:
                qa_values = qa_values.astype(np.uint32)
            coords = qa_pixel.coords
            dims = qa_pixel.dims
        else:
            qa_values = np.asarray(qa_pixel)
            # Ensure proper integer type for bit operations
            if qa_values.dtype.kind not in ['u', 'i']:
                qa_values = qa_values.astype(np.uint32)
            coords = None
            dims = None

        # Check for fill (bit 0): fill pixels are never clear
        fill = (qa_values >> 0) & 1

        # Cloud confidence (bits 8-9) is deliberately NOT used to gate the QA
        # cloud bits. USGS bit encoding is 00=not determined, 01=low,
        # 10=medium, 11=high. The CONFIDENCE_* constants are API labels, not
        # bit values: gating on `confidence == CONFIDENCE_HIGH` (2) silently
        # dropped every high-confidence cloud (bit value 3).

        # Check for cirrus (bit 2) — high clouds invisible to the cloud bit.
        cirrus = (qa_values >> self.QA_CIRRUS_BIT) & 1

        # Check for dilated cloud (bit 1)
        dilated_cloud = (qa_values >> self.QA_DILATED_CLOUD_BIT) & 1

        # Check for cloud (bit 3)
        cloud = (qa_values >> self.QA_CLOUD_BIT) & 1

        # Check for cloud shadow (bit 4)
        cloud_shadow = (qa_values >> self.QA_CLOUD_SHADOW_BIT) & 1

        # Check for snow (bit 5)
        snow = (qa_values >> self.QA_SNOW_BIT) & 1

        # Check for water (bit 7)
        water = (qa_values >> self.WATER_BIT) & 1

        # `confidence_override` is retained for API compatibility; the QA
        # cloud/shadow bits are authoritative, so no confidence gating applies.
        _ = confidence_override

        # Cloud/shadow bits are authoritative; confidence only refines reporting.
        is_cloud = (cloud == 1) | (dilated_cloud == 1) | (cirrus == 1)

        # Initialize mask as clear (True)
        mask = np.ones(qa_values.shape, dtype=bool)
        # Fill (no-data) pixels are never clear
        mask = mask & (fill == 0)

        # Mark clouds and shadows as not clear
        mask = mask & ~is_cloud
        mask = mask & (cloud_shadow == 0)

        # Handle snow
        if not self.include_snow:
            mask = mask & (snow == 0)

        # Handle water: water is only clear where it is not already
        # cloud/shadow/snow/dilated-cloud. Never let water resurrect a bad pixel.
        if self.include_water:
            bad = is_cloud | (cloud_shadow == 1) | (dilated_cloud == 1) | (cloud == 1)
            if not self.include_snow:
                bad = bad | (snow == 1)
            water_clear = (water == 1) & ~bad
            mask = mask | water_clear
        else:
            # Water is masked
            mask = mask & (water == 0)

        # Dilate cloud mask to catch edge pixels
        if self.dilate_pixels > 0:
            mask = self._dilate_mask(mask, self.dilate_pixels)

        # Create output DataArray
        if coords is not None:
            result = xr.DataArray(mask, coords=coords, dims=dims)
        else:
            result = xr.DataArray(mask)

        return result

    def apply_mask(
        self,
        cube: DataCube,
        mask: xr.DataArray,
        fill_value: float = np.nan,
    ) -> DataCube:
        """
        Apply a cloud mask to a DataCube.

        Args:
            cube: Input DataCube
            mask: Cloud mask (True = clear, False = cloud)
            fill_value: Value to use for masked pixels

        Returns:
            New DataCube with masked data

        Raises:
            CloudMaskerError: If cube and mask dimensions don't match
        """
        if mask.shape != (cube.y_dim, cube.x_dim):
            raise CloudMaskerError(
                f"Mask shape {mask.shape} doesn't match cube shape "
                f"({cube.y_dim}, {cube.x_dim})"
            )

        # Create new DataCube
        masked_cube = DataCube()
        masked_cube.crs = cube.crs
        masked_cube.transform = cube.transform
        masked_cube.acquisition_time = cube.acquisition_time
        masked_cube.metadata = cube.metadata.copy()

        # Apply mask to each band
        for band_name, band_data in cube.data.items():
            if isinstance(band_data, xr.DataArray):
                # Apply mask, preserving coordinates
                masked_data = band_data.where(mask, other=fill_value)
                masked_cube.add(band_name, masked_data)
            else:
                masked_cube.add(band_name, band_data)

        return masked_cube

    def compute_cloud_coverage(self, cube: DataCube) -> float:
        """
        Compute the percentage of cloud cover in a DataCube.

        Args:
            cube: Input DataCube with 'qa_pixel' band

        Returns:
            Cloud coverage as percentage (0-100)

        Raises:
            CloudMaskerError: If qa_pixel band not found
        """
        qa_pixel = cube.get('qa_pixel')
        if qa_pixel is None:
            raise CloudMaskerError("qa_pixel band not found in DataCube")

        mask = self.create_mask(qa_pixel)

        # Calculate percentage of clear pixels
        total_pixels = mask.size
        clear_pixels = np.sum(mask)
        cloud_pixels = total_pixels - clear_pixels

        coverage = (cloud_pixels / total_pixels) * 100

        return float(coverage)

    def _dilate_mask(self, mask: np.ndarray, iterations: int) -> np.ndarray:
        """
        Dilate the cloud mask using binary dilation.

        Args:
            mask: Input boolean mask
            iterations: Number of dilation iterations

        Returns:
            Dilated mask
        """
        if iterations <= 0:
            return mask

        # mask is True=clear; dilate the cloud region (~mask), then invert.
        cloud = ~np.asarray(mask, dtype=bool)
        dilated = cloud.copy()

        # A 3x3 structuring element applied `iterations` times is the intended
        # dilation radius. Using an (2*iterations+1) element *and* iterating
        # multiplied the radius, masking clean field pixels.
        try:
            from scipy.ndimage import binary_dilation

            structure = np.ones((3, 3), dtype=bool)
            dilated = binary_dilation(cloud, structure=structure, iterations=iterations)
        except ImportError:
            # Fast 8-neighbourhood fallback.
            for _ in range(iterations):
                nxt = dilated.copy()
                nxt[1:, :] |= dilated[:-1, :]
                nxt[:-1, :] |= dilated[1:, :]
                nxt[:, 1:] |= dilated[:, :-1]
                nxt[:, :-1] |= dilated[:, 1:]
                nxt[1:, 1:] |= dilated[:-1, :-1]
                nxt[:-1, :-1] |= dilated[1:, 1:]
                nxt[1:, :-1] |= dilated[:-1, 1:]
                nxt[:-1, 1:] |= dilated[1:, :-1]
                dilated = nxt

        return ~dilated

    def detect_cloud_shadow(
        self,
        nir: xr.DataArray,
        cloud_mask: xr.DataArray,
        sun_elevation: float,
        sun_azimuth: float,
    ) -> xr.DataArray:
        """
        Detect cloud shadows based on NIR darkening.

        This is a simplified shadow detection based on the assumption
        that cloud shadows appear as dark spots in NIR band.

        Args:
            nir: Near-infrared band DataArray
            cloud_mask: Cloud mask (True = clear)
            sun_elevation: Sun elevation angle in degrees
            sun_azimuth: Sun azimuth angle in degrees

        Returns:
            Shadow mask (True = shadow)
        """
        nir_values = nir if not isinstance(nir, xr.DataArray) else nir.values

        # Calculate local threshold for shadow detection
        # Shadow pixels have NIR values below local mean

        # Simple threshold-based shadow detection
        nir_mean = np.nanmean(nir_values)
        nir_std = np.nanstd(nir_values)

        # Shadow threshold (1 std below mean)
        shadow_threshold = nir_mean - 1.5 * nir_std

        # Create initial shadow mask
        shadow_mask = nir_values < shadow_threshold

        # Remove areas that are already identified as cloud
        shadow_mask = shadow_mask & cloud_mask.values

        # Dilate slightly
        shadow_mask = self._dilate_mask(shadow_mask, 1)

        # Create DataArray
        if isinstance(cloud_mask, xr.DataArray):
            result = xr.DataArray(
                shadow_mask,
                coords=cloud_mask.coords,
                dims=cloud_mask.dims
            )
        else:
            result = xr.DataArray(shadow_mask)

        return result

    def get_cloud_confidence_levels(self) -> dict:
        """
        Get the cloud confidence level mapping.

        Returns:
            Dictionary mapping confidence levels to descriptions
        """
        return {
            self.CONFIDENCE_LOW: "Low confidence - may be cloud or clear",
            self.CONFIDENCE_MEDIUM: "Medium confidence",
            self.CONFIDENCE_HIGH: "High confidence",
            self.CONFIDENCE_LCD: "Low confidence cloud detection",
        }


class HlsFmaskMasker:
    """Cloud, cloud-shadow, snow/ice and fill masking for the HLS v2.0 Fmask QA band.

    Bit layout — NASA HLS V2.0 User Guide, Table 9 ("Description of the bits in
    the one-byte Quality Assessment layer") and Appendix A, also summarised at
    https://hls.gsfc.nasa.gov/algorithms/ :

        bit 0      Cirrus            reserved, NOT used in HLS V2.0
        bit 1      Cloud             1 = cloud
        bit 2      Adjacent to       1 = cloud/shadow dilated by HLS (5 pixels)
                   cloud/shadow
        bit 3      Cloud shadow      1 = cloud shadow
        bit 4      Snow/ice          1 = snow or ice
        bit 5      Water             1 = water
        bits 6-7   AOT level         00 climatology, 10 low, 01 medium, 11 high
        255        nodata/fill       all eight bits set

    These are *not* the Landsat Collection-2 ``QA_PIXEL`` bit positions.  The
    two maskers must never be used interchangeably.  Bit 0 is deliberately
    ignored because NASA marks Cirrus "reserved, but not used in HLS V2.0".

    ``create_mask`` returns True for *clear* pixels, matching
    :class:`CloudMasker`.  HLS already dilates cloud/shadow by five pixels
    (bit 2), so ``dilate_pixels`` defaults to 0.  ``include_snow`` defaults to
    True because the ROI cloud-cover filter counts snow/ice as flagged pixels;
    ``include_water`` defaults to True (water is clear), as in ``CloudMasker``.
    """

    #: Source of the bit map, recorded in MTL.json provenance.
    MASKER_VERSION = "HlsFmaskMasker-hls-v2.0"

    FMASK_CIRRUS_BIT = 0  # reserved, not used in HLS V2.0 — intentionally ignored
    FMASK_CLOUD_BIT = 1
    FMASK_ADJACENT_BIT = 2
    FMASK_SHADOW_BIT = 3
    FMASK_SNOW_BIT = 4
    FMASK_WATER_BIT = 5
    FMASK_AOT_LOW_BIT = 6
    FMASK_AOT_HIGH_BIT = 7
    FMASK_NODATA = 255

    def __init__(
        self,
        dilate_pixels: int = 0,
        include_snow: bool = True,
        include_water: bool = True,
    ) -> None:
        self.dilate_pixels = int(dilate_pixels)
        self.include_snow = bool(include_snow)
        self.include_water = bool(include_water)

    def create_mask(self, fmask: xr.DataArray | np.ndarray) -> xr.DataArray:
        """Return a boolean mask: True = clear, False = cloud/shadow/snow/fill.

        The HLS AOT bits (6-7) are informational only and never affect the mask.
        """
        if fmask is None:
            raise CloudMaskerError("Fmask band is required")

        if isinstance(fmask, xr.DataArray):
            values = fmask.values
            coords, dims = fmask.coords, fmask.dims
        else:
            values = np.asarray(fmask)
            coords, dims = None, None

        # HLS Fmask is uint8; promote before shifting to avoid wrap-around.
        values = values.astype(np.uint16, copy=False)

        cloud = ((values >> self.FMASK_CLOUD_BIT) & 1) == 1
        adjacent = ((values >> self.FMASK_ADJACENT_BIT) & 1) == 1
        shadow = ((values >> self.FMASK_SHADOW_BIT) & 1) == 1
        snow = ((values >> self.FMASK_SNOW_BIT) & 1) == 1
        water = ((values >> self.FMASK_WATER_BIT) & 1) == 1
        nodata = values == self.FMASK_NODATA

        # Cloud, its HLS dilation, shadow and fill are always flagged.  Bit 0
        # (cirrus) is reserved in V2.0 and is deliberately not consulted.
        bad = cloud | adjacent | shadow | nodata
        bad = (bad | snow) if self.include_snow else (bad & ~snow)
        if not self.include_water:
            bad = bad | water

        clear = ~bad
        if self.dilate_pixels > 0:
            clear = self._dilate_mask(clear, self.dilate_pixels)

        if coords is not None:
            return xr.DataArray(clear, coords=coords, dims=dims)
        return xr.DataArray(clear)

    def roi_cloud_fraction(self, fmask: xr.DataArray | np.ndarray) -> float:
        """Fraction (0–1) of ROI pixels flagged by :meth:`create_mask`.

        This is the value compared against ``max_roi_cloud_cover``; it is
        measured on the ROI-clipped Fmask, never on STAC ``eo:cloud_cover``.
        """
        clear = np.asarray(self.create_mask(fmask))
        if clear.size == 0:
            raise CloudMaskerError("Fmask band is empty")
        return float(1.0 - np.count_nonzero(clear) / clear.size)

    def compute_cloud_coverage(self, cube: DataCube | xr.DataArray | np.ndarray) -> float:
        """Cloud cover as a percentage (0–100), mirroring ``CloudMasker``.

        A :class:`DataCube` is inspected through its ``fmask`` band; passing an
        array directly is supported for callers that already clipped the QA.
        """
        if isinstance(cube, DataCube):
            fmask = cube.get("fmask")
            if fmask is None:
                raise CloudMaskerError("fmask band not found in DataCube")
        else:
            fmask = cube
        return self.roi_cloud_fraction(fmask) * 100.0

    def apply_mask(
        self,
        cube: DataCube,
        mask: xr.DataArray,
        fill_value: float = np.nan,
    ) -> DataCube:
        """Apply a clear-pixel mask to every band of a :class:`DataCube`."""
        if tuple(mask.shape) != (cube.y_dim, cube.x_dim):
            raise CloudMaskerError(
                f"Mask shape {mask.shape} doesn't match cube shape "
                f"({cube.y_dim}, {cube.x_dim})"
            )

        masked_cube = DataCube()
        masked_cube.crs = cube.crs
        masked_cube.transform = cube.transform
        masked_cube.acquisition_time = cube.acquisition_time
        masked_cube.metadata = cube.metadata.copy()
        for band_name, band_data in cube.data.items():
            if band_name == "fmask":
                # The QA layer is provenance: never turn its integer flags into NaN.
                masked_cube.add(band_name, band_data)
            elif isinstance(band_data, xr.DataArray):
                masked_cube.add(band_name, band_data.where(mask, other=fill_value))
            else:
                masked_cube.add(band_name, band_data)
        return masked_cube

    def _dilate_mask(self, clear: np.ndarray, iterations: int) -> np.ndarray:
        """Dilate the flagged region (the inverse of ``clear``) by 3x3 steps."""
        if iterations <= 0:
            return clear
        flagged = ~np.asarray(clear, dtype=bool)
        try:
            from scipy.ndimage import binary_dilation

            dilated = binary_dilation(
                flagged, structure=np.ones((3, 3), dtype=bool), iterations=iterations
            )
        except ImportError:
            dilated = flagged.copy()
            for _ in range(iterations):
                nxt = dilated.copy()
                nxt[1:, :] |= dilated[:-1, :]
                nxt[:-1, :] |= dilated[1:, :]
                nxt[:, 1:] |= dilated[:, :-1]
                nxt[:, :-1] |= dilated[:, 1:]
                dilated = nxt
        return ~dilated


def create_cloud_mask(
    qa_pixel: xr.DataArray | np.ndarray,
    cloud_confidence: int = CloudMasker.CONFIDENCE_MEDIUM,
    dilate_pixels: int = 3,
) -> xr.DataArray:
    """
    Convenience function to create a cloud mask.

    Args:
        qa_pixel: QA pixel band data
        cloud_confidence: Cloud confidence threshold
        dilate_pixels: Number of pixels to dilate

    Returns:
        Cloud mask (True = clear, False = cloud)
    """
    masker = CloudMasker(cloud_confidence_threshold=cloud_confidence, dilate_pixels=dilate_pixels)
    return masker.create_mask(qa_pixel)


# Alias for CloudMasker
CloudMask = CloudMasker
