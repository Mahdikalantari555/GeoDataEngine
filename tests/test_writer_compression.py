"""Product writers use the shared lossless compression policy."""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import numpy as np
import pytest
import rasterio
from rasterio.enums import ColorInterp
from rasterio.transform import from_origin

from data_engine.core.datacube import DataCube
from data_engine.io import compression as compression_module
from data_engine.io.compression import CompressionError, CompressionSettings, zstd_supported
from data_engine.output.writer import (
    OutputWriter,
    write_geotiff,
    write_multiband_geotiff,
    write_rgb_geotiff,
)

SHAPE = (16, 16)
DEFAULT_CODEC = "ZSTD" if zstd_supported() else "DEFLATE"


def make_cube() -> DataCube:
    """Minimal cube with georeferencing and a few float bands."""
    cube = DataCube()
    cube.crs = "EPSG:32638"
    cube.transform = from_origin(500000.0, 3_600_000.0, 30.0, 30.0)
    cube.metadata = {"sensor": "OLI", "scene_id": "LC08_170034_20240115"}
    cube.acquisition_time = datetime(2024, 1, 15, 10, 0, 0)
    rng = np.random.default_rng(21)
    for name in ("ET_daily", "ET_inst", "red", "green", "blue"):
        cube.add(name, rng.random(SHAPE).astype(np.float32))
    return cube


def compression_tag(path: str | Path) -> str:
    with rasterio.open(path) as src:
        return src.tags(ns="IMAGE_STRUCTURE")["COMPRESSION"]


class TestWriterDefaults:
    def test_write_geotiff_default_is_policy_codec(self, tmp_path):
        path = tmp_path / "et.tif"
        data = np.arange(256, dtype=np.float32).reshape(SHAPE) / 10
        write_geotiff(str(path), data, make_cube())

        assert compression_tag(path) == DEFAULT_CODEC
        with rasterio.open(path) as src:
            assert src.dtypes == ("float32",)
            assert src.tags(ns="IMAGE_STRUCTURE")["PREDICTOR"] == "3"
            np.testing.assert_array_equal(src.read(1), data)
            assert src.tags()["PRODUCT"] == "METRIC_ET"

    def test_explicit_codec_override_is_honoured(self, tmp_path):
        path = tmp_path / "et_lzw.tif"
        write_geotiff(str(path), np.ones(SHAPE, dtype=np.float32), make_cube(), compression="LZW")

        assert compression_tag(path) == "LZW"

    @pytest.mark.parametrize("codec", ["jpeg", "JPEG", "lerc", "bitround"])
    def test_lossy_codec_is_rejected_before_writing(self, tmp_path, codec):
        path = tmp_path / "forbidden.tif"
        with pytest.raises(CompressionError, match="Lossy compression"):
            write_geotiff(str(path), np.ones(SHAPE, dtype=np.float32), make_cube(), compression=codec)
        assert not path.exists()

    def test_rgb_writer_uses_policy_and_keeps_photometric(self, tmp_path):
        cube = make_cube()
        path = tmp_path / "rgb.tif"
        write_rgb_geotiff(
            str(path), cube.get("red").values, cube.get("green").values,
            cube.get("blue").values, cube,
        )

        with rasterio.open(path) as src:
            assert compression_tag(path) == DEFAULT_CODEC
            assert src.count == 3
            assert src.descriptions == ("Red", "Green", "Blue")
            assert src.tags()["PRODUCT"] == "RGB_TrueColor"
            assert src.colorinterp == (ColorInterp.red, ColorInterp.green, ColorInterp.blue)

        explicit = tmp_path / "rgb_lzw.tif"
        write_rgb_geotiff(
            str(explicit), cube.get("red").values, cube.get("green").values,
            cube.get("blue").values, cube, compression="lzw",
        )
        assert compression_tag(explicit) == "LZW"

    def test_multiband_writer_uses_policy_and_keeps_bands(self, tmp_path):
        cube = make_cube()
        bands = {name: cube.get(name).values for name in ("ET_daily", "ET_inst")}
        path = tmp_path / "products.tif"
        write_multiband_geotiff(str(path), bands, cube)

        with rasterio.open(path) as src:
            assert compression_tag(path) == DEFAULT_CODEC
            assert src.descriptions == ("ET_daily", "ET_inst")
            assert src.tags()["BANDS"] == "ET_daily,ET_inst"

        explicit = tmp_path / "products_lzw.tif"
        write_multiband_geotiff(str(explicit), bands, cube, compression="LZW")
        assert compression_tag(explicit) == "LZW"

    def test_output_writer_propagates_default_override(self, tmp_path):
        cube = make_cube()
        writer = OutputWriter(output_dir=str(tmp_path))
        assert writer.compression is None
        files = writer.write_et_products(
            cube, "scene", "2024-01-15",
            products=[("ETaDaily", "ET_daily", "float32")],
        )
        assert compression_tag(files["ETaDaily"]) == DEFAULT_CODEC

        override = OutputWriter(output_dir=str(tmp_path / "lzw"), compression="LZW")
        files = override.write_et_products(
            cube, "scene", "2024-01-15",
            products=[("ETaDaily", "ET_daily", "float32")],
        )
        assert compression_tag(files["ETaDaily"]) == "LZW"


class TestFallbackLogging:
    def test_fallback_logs_warning_once(self, caplog, monkeypatch):
        monkeypatch.setattr(compression_module, "zstd_supported", lambda: False)
        monkeypatch.setattr(compression_module, "_ZSTD_FALLBACK_LOGGED", False)
        data = np.zeros((4, 4), dtype=np.uint16)

        with caplog.at_level(logging.WARNING, logger="data_engine.io.compression"):
            options = compression_module.gdal_creation_options(data)
            assert options["compress"] == "deflate"
            assert options["zlevel"] == 3
            assert options["predictor"] == 2

        messages = [record.getMessage() for record in caplog.records]
        assert any("ZSTD" in message and "DEFLATE" in message for message in messages)

        caplog.clear()
        compression_module.gdal_creation_options(data)
        assert caplog.records == []

    def test_explicit_codec_skips_fallback_warning(self, caplog, monkeypatch):
        monkeypatch.setattr(compression_module, "zstd_supported", lambda: False)
        monkeypatch.setattr(compression_module, "_ZSTD_FALLBACK_LOGGED", False)

        with caplog.at_level(logging.WARNING, logger="data_engine.io.compression"):
            options = compression_module.gdal_creation_options(
                np.zeros((4, 4), dtype=np.uint16),
                CompressionSettings(compression="lzw"),
            )
        assert options["compress"] == "lzw"
        assert caplog.records == []
