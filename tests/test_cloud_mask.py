"""Unit tests for :mod:`data_engine.preprocess.cloud_mask`.

The HLS tests use synthetic Fmask bytes built from the NASA HLS V2.0 User
Guide bit map so no network or Planetary Computer access is needed.
"""

import numpy as np
import pytest

from data_engine.preprocess.cloud_mask import CloudMaskerError, HlsFmaskMasker


class TestHlsFmaskMaskerBitMap:
    """HLS V2.0 Fmask bits (User Guide Table 9) — no Landsat QA assumptions."""

    def test_bit_positions_match_the_user_guide(self):
        assert HlsFmaskMasker.FMASK_CLOUD_BIT == 1
        assert HlsFmaskMasker.FMASK_ADJACENT_BIT == 2
        assert HlsFmaskMasker.FMASK_SHADOW_BIT == 3
        assert HlsFmaskMasker.FMASK_SNOW_BIT == 4
        assert HlsFmaskMasker.FMASK_WATER_BIT == 5
        assert HlsFmaskMasker.FMASK_NODATA == 255

    def test_clear_land_with_low_aot_is_clear(self):
        # 64 = bit 6 (low AOT) and no class flags — a typical clear pixel.
        assert bool(HlsFmaskMasker().create_mask(np.array([64], dtype=np.uint8))[0]) is True

    def test_cloud_shadow_snow_and_adjacency_are_flagged(self):
        masker = HlsFmaskMasker()
        values = np.array(
            [
                64,  # clear, low AOT
                64 + 2,  # cloud
                64 + 8,  # shadow
                64 + 16,  # snow/ice
                64 + 4,  # adjacent to cloud/shadow (HLS dilation)
                128 + 32,  # medium AOT + water
            ],
            dtype=np.uint8,
        )
        clear = np.asarray(masker.create_mask(values))
        assert clear.tolist() == [True, False, False, False, False, True]

    def test_water_is_clear_by_default_and_flagged_when_requested(self):
        values = np.array([64 + 32, 64 + 32 + 2], dtype=np.uint8)  # water, cloudy water
        assert np.asarray(HlsFmaskMasker().create_mask(values)).tolist() == [True, False]
        flagged = HlsFmaskMasker(include_water=False)
        assert np.asarray(flagged.create_mask(values)).tolist() == [False, False]

    def test_snow_can_be_treated_as_clear_by_the_caller(self):
        values = np.array([64 + 16], dtype=np.uint8)
        assert np.asarray(HlsFmaskMasker().create_mask(values)).tolist() == [False]
        assert np.asarray(HlsFmaskMasker(include_snow=False).create_mask(values)).tolist() == [True]

    def test_nodata_255_is_never_clear(self):
        values = np.array([255, 192, 224], dtype=np.uint8)
        clear = np.asarray(HlsFmaskMasker().create_mask(values))
        assert not bool(clear[0])
        assert bool(clear[1]) and bool(clear[2])  # AOT bits alone are clear

    def test_cirrus_bit_zero_is_reserved_and_ignored(self):
        """Landsat QA bit 0 (fill) must not be reused for HLS Fmask."""
        values = np.array([64 + 1, 65 + 2], dtype=np.uint8)
        # Bit 1 still flags cloud; bit 0 alone does not flag anything.
        assert np.asarray(HlsFmaskMasker().create_mask(values)).tolist() == [True, False]

    def test_lwir11_landsat_bits_do_not_leak_in(self):
        """Landsat QA bit 3 (cloud) is HLS shadow; bit 7 is HLS AOT, not water."""
        values = np.array([64 + (1 << 3), 64 + (1 << 7)], dtype=np.uint8)
        clear = np.asarray(HlsFmaskMasker().create_mask(values))
        assert clear[0] is np.False_  # HLS bit 3 = cloud shadow
        assert clear[1] is np.True_  # HLS bit 7 = AOT, not water

    def test_mixed_flags_across_the_roi(self):
        values = np.array(
            [[64, 66, 68, 70, 96, 128, 160, 192, 224, 255]], dtype=np.uint8
        )
        masker = HlsFmaskMasker()
        fraction = masker.roi_cloud_fraction(values)
        clear = np.asarray(masker.create_mask(values)).ravel()
        assert clear.tolist() == [
            True, False, False, False, True, True, True, True, True, False
        ]
        assert fraction == pytest.approx(0.4)

    def test_dilation_is_opt_in(self):
        values = np.zeros((3, 3), dtype=np.uint8)
        values[1, 1] = 64 + 2  # single cloud pixel
        assert np.count_nonzero(~np.asarray(HlsFmaskMasker().create_mask(values))) == 1
        dilated = HlsFmaskMasker(dilate_pixels=1)
        assert np.count_nonzero(~np.asarray(dilated.create_mask(values))) == 9


class TestHlsFmaskMaskerApi:
    def test_roi_cloud_fraction_and_coverage_percentages(self):
        masker = HlsFmaskMasker()
        assert masker.roi_cloud_fraction(np.array([64, 64, 64, 66], dtype=np.uint8)) == 0.25
        assert masker.compute_cloud_coverage(
            np.array([64, 64, 64, 66], dtype=np.uint8)
        ) == pytest.approx(25.0)

    def test_compute_cloud_coverage_reads_fmask_band_from_cube(self):
        from data_engine.core.datacube import DataCube

        cube = DataCube()
        cube.add("fmask", np.array([[64, 66], [68, 96]], dtype=np.uint8))
        assert HlsFmaskMasker().compute_cloud_coverage(cube) == pytest.approx(50.0)

    def test_compute_cloud_coverage_requires_fmask(self):
        from data_engine.core.datacube import DataCube

        with pytest.raises(CloudMaskerError, match="fmask band not found"):
            HlsFmaskMasker().compute_cloud_coverage(DataCube())

    def test_create_mask_requires_input(self):
        with pytest.raises(CloudMaskerError, match="Fmask band is required"):
            HlsFmaskMasker().create_mask(None)

    def test_apply_mask_mirrors_cloud_masker(self):
        from data_engine.core.datacube import DataCube

        cube = DataCube()
        cube.add("blue", np.ones((2, 2)))
        cube.add("red", np.ones((2, 2)))
        cube.add("fmask", np.array([[64, 66], [68, 96]], dtype=np.uint8))
        masker = HlsFmaskMasker()
        mask = masker.create_mask(cube.get("fmask"))

        masked = masker.apply_mask(cube, mask)
        assert np.isnan(masked.get("blue").values[0, 1])
        assert np.isnan(masked.get("red").values[1, 0])
        assert np.isfinite(masked.get("blue").values[0, 0])
        # QA is never modified by the masker itself.
        np.testing.assert_array_equal(masked.get("fmask").values, cube.get("fmask").values)

    def test_apply_mask_rejects_wrong_shape(self):
        from data_engine.core.datacube import DataCube

        cube = DataCube()
        cube.add("blue", np.ones((2, 3)))
        with pytest.raises(CloudMaskerError, match="doesn't match cube shape"):
            HlsFmaskMasker().apply_mask(cube, HlsFmaskMasker().create_mask(np.zeros((2, 2))))

    def test_version_is_recorded_for_provenance(self):
        assert "HlsFmaskMasker" in HlsFmaskMasker.MASKER_VERSION
        assert "v2.0" in HlsFmaskMasker.MASKER_VERSION
