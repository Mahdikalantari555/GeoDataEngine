"""Round-trip tests for the lossless download compression policy."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import numpy as np
import pytest
from rasterio.transform import from_origin

from data_engine.io.compression import (
    CompressionError,
    CompressionProfile,
    CompressionSettings,
    create_geotiff,
    gdal_creation_options,
    materialize_geotiff,
    normalize_output_format,
    normalize_profile,
    read_band,
    read_roi_sidecar,
    tile_options,
    write_roi_sidecar,
    write_zarr_scene,
    zstd_supported,
)

SAMPLE_ROI = Path(__file__).resolve().parents[1] / "sample" / "sample.geojson"
TRANSFORM = from_origin(48.2, 31.0, 30.0, 30.0)


def sample_bands() -> dict[str, np.ndarray]:
    rng = np.random.default_rng(11)
    rows, cols = 264, 205  # the grid derived from sample/sample.geojson
    y, x = np.mgrid[0:rows, 0:cols]
    base = 3000 + 800 * np.sin(x / 27) + 600 * np.cos(y / 31)
    bands: dict[str, np.ndarray] = {}
    for index, name in enumerate(
        ["blue", "green", "red", "nir08", "swir16", "swir22", "lwir11"]
    ):
        data = np.clip(base + 250 * index + rng.normal(0, 90, (rows, cols)), 1, 10000)
        data = data.astype(np.uint16)
        data[:3, :] = 0
        bands[name] = data
    qa = np.full((rows, cols), 21824, dtype=np.uint16)
    qa[:3, :] = 65535
    bands["qa_pixel"] = qa
    ndvi = ((bands["nir08"].astype(np.float32) - bands["red"]) /
            (bands["nir08"].astype(np.float32) + bands["red"]))
    ndvi[:3, :] = np.nan
    bands["ndvi"] = ndvi.astype(np.float32)
    return bands


def assert_same(actual: np.ndarray, expected: np.ndarray) -> None:
    assert actual.dtype == expected.dtype
    np.testing.assert_array_equal(actual, expected)


class TestPolicyValidation:
    def test_defaults(self):
        settings = CompressionSettings()
        assert settings.output_format == "geotiff"
        assert settings.profile is CompressionProfile.DEFAULT
        assert settings.profile.geotiff_level == 3
        assert settings.profile.zarr_clevel == 5

    @pytest.mark.parametrize("name,level,clevel", [
        ("fast", 1, 1), ("default", 3, 5), ("maximum", 9, 9),
    ])
    def test_named_profiles(self, name, level, clevel):
        profile = normalize_profile(name)
        assert profile.geotiff_level == level
        assert profile.zarr_clevel == clevel
        assert CompressionSettings.from_options(compression_profile=name).profile is profile

    def test_invalid_format_and_profile(self):
        with pytest.raises(CompressionError, match="Unknown output format"):
            normalize_output_format("hdf5")
        with pytest.raises(CompressionError, match="Unknown compression profile"):
            normalize_profile("ultra")

    @pytest.mark.parametrize("codec", ["jpeg", "JPEG", "webp", "bitround"])
    def test_lossy_codecs_rejected(self, codec):
        with pytest.raises(CompressionError, match="Lossy"):
            CompressionSettings(compression=codec)
        with pytest.raises(CompressionError, match="Lossy"):
            gdal_creation_options(
                np.zeros((2, 2), dtype=np.uint16), CompressionSettings(compression=codec)
            )

    def test_sharding_requires_v3(self):
        with pytest.raises(CompressionError, match="requires zarr_format=3"):
            CompressionSettings(zarr_format=2, zarr_layout="sharded")

    def test_default_is_zstd_with_dtype_predictor(self):
        options = gdal_creation_options(np.zeros((4, 4), dtype=np.uint16))
        assert options["compress"] == ("zstd" if zstd_supported() else "deflate")
        assert options["predictor"] == 2
        assert gdal_creation_options(np.zeros((4, 4), dtype=np.float32))["predictor"] == 3


class TestFallback:
    def test_zstd_unavailable_falls_back_to_deflate(self, monkeypatch):
        monkeypatch.setattr("data_engine.io.compression.zstd_supported", lambda: False)
        options = gdal_creation_options(np.zeros((4, 4), dtype=np.uint16))
        assert options["compress"] == "deflate"
        assert options["zlevel"] == 3
        assert options["predictor"] == 2


class TestTiling:
    def test_small_roi_is_not_padded(self):
        options = tile_options(264, 205)
        assert options == {"tiled": False}
        gdal = gdal_creation_options(np.zeros((264, 205), dtype=np.uint16))
        assert gdal["tiled"] is False

    def test_large_grid_is_tiled(self):
        assert tile_options(512, 512) == {
            "tiled": True, "blockxsize": 256, "blockysize": 256,
        }


class TestGeoTiffRoundTrip:
    @pytest.mark.parametrize("dtype,nodata", [("uint16", 0), ("float32", np.nan)])
    def test_exact_round_trip(self, tmp_path, dtype, nodata):
        data = sample_bands()["ndvi" if dtype == "float32" else "red"].astype(dtype)
        create_geotiff(
            tmp_path / "band.tif", data, crs="EPSG:32639",
            transform=TRANSFORM, nodata=nodata,
        )
        band = read_band(tmp_path, "band")
        assert_same(band.array, data)
        assert str(band.crs) == "EPSG:32639"
        assert band.transform == TRANSFORM
        assert (np.isnan(band.nodata) if np.isnan(nodata) else band.nodata == nodata)


class TestZarrRoundTrip:
    @pytest.mark.parametrize("zarr_format", [2, 3])
    def test_all_bands_survive(self, tmp_path, zarr_format):
        bands = sample_bands()
        nodata = {name: (np.nan if name == "ndvi" else 0) for name in bands}
        nodata["qa_pixel"] = 65535
        store = tmp_path / f"scene_{zarr_format}.zarr"
        mapping = write_zarr_scene(
            store, bands, crs="EPSG:32639", transform=TRANSFORM,
            nodata=nodata,
            settings=CompressionSettings(zarr_format=zarr_format),
        )
        assert set(mapping) == set(bands)
        assert (tmp_path / "bands.json").is_file()
        for name, data in bands.items():
            band = read_band(tmp_path, name)
            assert_same(band.array, data)
            assert str(band.crs) == "EPSG:32639"
            assert band.transform == TRANSFORM
            expected_nodata = nodata[name]
            assert (np.isnan(band.nodata) if isinstance(expected_nodata, float) and
                    np.isnan(expected_nodata) else band.nodata == expected_nodata)

    def test_maximum_profile_is_readable(self, tmp_path):
        bands = sample_bands()
        write_zarr_scene(
            tmp_path / "scene.zarr", bands, crs="EPSG:32639", transform=TRANSFORM,
            settings=CompressionSettings.from_options(
                output_format="zarr", compression_profile="maximum", zarr_format=3
            ),
        )
        assert_same(read_band(tmp_path, "red").array, bands["red"])
        index = json.loads((tmp_path / "bands.json").read_text())
        assert index["compression_profile"] == "maximum"

    def test_zip_layout_is_one_readable_file(self, tmp_path):
        bands = sample_bands()
        files = write_zarr_scene(
            tmp_path / "scene.zip", bands, crs="EPSG:32639", transform=TRANSFORM,
            settings=CompressionSettings.from_options(
                output_format="zarr", zarr_layout="zip"
            ),
        )
        assert (tmp_path / "scene.zip").is_file()
        assert not (tmp_path / "scene.zarr").exists()
        assert set(files) == set(bands)
        assert_same(read_band(tmp_path, "red").array, bands["red"])

    def test_time_chunks_and_single_date_access(self, tmp_path):
        import zarr

        data = np.stack([sample_bands()["red"] for _ in range(3)])
        write_zarr_scene(
            tmp_path / "stack.zarr", {"red": data},
            crs="EPSG:32639", transform=TRANSFORM,
            settings=CompressionSettings.from_options(output_format="zarr"),
        )
        array = zarr.open_array(store=str(tmp_path / "stack.zarr"), path="red", mode="r")
        assert array.chunks == (1, 256, 256)
        assert_same(read_band(tmp_path, "red").array, data)

    def test_materialize_temp_geotiff(self, tmp_path):
        bands = sample_bands()
        write_zarr_scene(
            tmp_path / "scene.zarr", bands, crs="EPSG:32639", transform=TRANSFORM,
            settings=CompressionSettings.from_options(output_format="zarr"),
        )
        tif = materialize_geotiff(tmp_path, "red", tmp_path / "red.tif")
        assert tif.is_file()
        assert_same(read_band(tmp_path, "red").array, bands["red"])


class TestRoiSidecar:
    def test_round_trip_against_sample(self, tmp_path):
        original = SAMPLE_ROI.read_bytes()
        path = write_roi_sidecar(tmp_path, original)
        assert path.name.endswith(".geojson.gz")
        assert path.read_bytes()[:2] == b"\x1f\x8b"
        assert read_roi_sidecar(path) == json.loads(original)
        assert gzip.decompress(path.read_bytes()) == original
