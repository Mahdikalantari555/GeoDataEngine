"""GUI index generation against a Zarr-only downloaded scene."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from app.core.indices import (
    SceneInfo,
    discover_bands,
    generate_index,
    generate_indices,
    list_scenes,
    read_scene_bands,
    scene_from_directory,
)
from rasterio.transform import from_origin

CR = "EPSG:32639"
TRANSFORM = from_origin(210000.0, 3430000.0, 30.0, 30.0)


def _bands() -> dict[str, np.ndarray]:
    """Four float bands with a NaN nodata pixel in each."""
    base = {
        "blue": 0.08,
        "green": 0.12,
        "red": 0.20,
        "nir08": 0.62,
    }
    arrays = {}
    for name, value in base.items():
        array = np.full((8, 8), value, dtype="float32")
        array[0, 0] = np.nan
        arrays[name] = array
    return arrays


def _write_geotiff_scene(directory, arrays: dict[str, np.ndarray]):
    directory.mkdir(parents=True, exist_ok=True)
    for name, array in arrays.items():
        with rasterio.open(
            directory / f"{name}.tif",
            "w",
            driver="GTiff",
            height=array.shape[0],
            width=array.shape[1],
            count=1,
            dtype="float32",
            crs=CR,
            transform=TRANSFORM,
            nodata=float("nan"),
        ) as dst:
            dst.write(array, 1)
    return directory


def _write_zarr_scene(directory, arrays: dict[str, np.ndarray]):
    from data_engine.io.compression import write_zarr_scene

    logical = write_zarr_scene(
        directory / "scene.zarr",
        arrays,
        crs=CR,
        transform=TRANSFORM,
        nodata={name: float("nan") for name in arrays},
    )
    (directory / "MTL.json").write_text(
        json.dumps(
            {
                "item_id": "LC08_ZARR_TEST",
                "datetime": "2024-06-01T00:00:00Z",
                "platform": "landsat-8",
            }
        ),
        encoding="utf-8",
    )
    return logical


class TestZarrBandResolution:
    def test_zarr_logical_paths_are_discovered(self, tmp_path):
        directory = tmp_path / "scenes" / "zarr_scene"
        logical = _write_zarr_scene(directory, _bands())

        assert logical["red"] == Path("scene.zarr") / "red"
        assert discover_bands(directory)["red"] == directory / "scene.zarr" / "red"
        bands = discover_bands(directory)
        assert set(bands) == {"blue", "green", "red", "nir08"}
        assert [scene.name for scene in list_scenes(tmp_path / "scenes")] == ["zarr_scene"]
        assert scene_from_directory(directory).satellite == "landsat-8"

    def test_zarr_bands_read_like_geotiff_bands(self, tmp_path):
        arrays = _bands()
        zarr_dir = tmp_path / "scenes" / "zarr_scene"
        logical = _write_zarr_scene(zarr_dir, arrays)
        scene = SceneInfo("ZARR", zarr_dir, bands=logical)
        values, profile = read_scene_bands(scene, ["red", "nir08"])
        np.testing.assert_allclose(values["red"], arrays["red"], equal_nan=True)
        np.testing.assert_allclose(values["nir08"], arrays["nir08"], equal_nan=True)
        assert str(profile["crs"]) == CR

    def test_ndvi_from_zarr_matches_geotiff(self, tmp_path):
        arrays = _bands()
        tif_dir = _write_geotiff_scene(tmp_path / "scenes" / "tif_scene", arrays)
        tif_scene = SceneInfo(
            "TIF",
            tif_dir,
            bands={name: tif_dir / f"{name}.tif" for name in arrays},
        )
        zarr_dir = tmp_path / "scenes" / "zarr_scene"
        logical = _write_zarr_scene(zarr_dir, arrays)
        zarr_scene = SceneInfo("ZARR", zarr_dir, bands=logical)

        tif_product = generate_index(tif_scene, "NDVI", tmp_path / "tif_out")
        zarr_product = generate_index(zarr_scene, "NDVI", tmp_path / "zarr_out")

        with rasterio.open(tif_product.raster_path) as src:
            expected = src.read(1)
        with rasterio.open(zarr_product.raster_path) as src:
            actual = src.read(1)
        np.testing.assert_allclose(actual, expected, equal_nan=True)
        assert actual[1, 1] == pytest.approx((0.62 - 0.20) / (0.62 + 0.20), abs=1e-5)

    def test_multi_band_index_and_discovered_scene_work(self, tmp_path):
        arrays = _bands()
        zarr_dir = tmp_path / "scenes" / "zarr_scene"
        _write_zarr_scene(zarr_dir, arrays)
        scene = scene_from_directory(zarr_dir)

        products = generate_indices(scene, ["NDVI", "EVI"], tmp_path / "out")
        assert [product.index for product in products] == ["NDVI", "EVI"]
        for product in products:
            with rasterio.open(product.raster_path) as src:
                assert src.shape == (8, 8)
                assert src.read(1).dtype == np.float32
