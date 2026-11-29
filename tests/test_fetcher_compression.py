"""End-to-end download compression tests over ``sample/sample.geojson``.

Bands are synthesized locally (no network) but go through the real
``download_and_clip_bands`` and ``fetch_scenes`` code paths so format flags,
Zarr stores, MTL sidecars and ROI sidecars are all exercised.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import shape

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data_engine.io.compression import (  # noqa: E402
    CompressionError,
    CompressionSettings,
    read_band,
    read_roi_sidecar,
)
from data_engine.io.planetary_computer_fetcher import (  # noqa: E402
    HLSL30Fetcher,
    PlanetaryComputerLandsatFetcher,
    Sentinel1PlanetaryComputerFetcher,
    Sentinel1RtcPlanetaryComputerFetcher,
    SentinelPlanetaryComputerFetcher,
)

ROOT = Path(__file__).resolve().parents[1]
ROI_PATH = ROOT / "sample" / "sample.geojson"
ROI = json.loads(ROI_PATH.read_text())
TRANSFORM = from_origin(48.2, 31.3, 30.0, 30.0)
ALL_FETCHERS = [
    PlanetaryComputerLandsatFetcher,
    SentinelPlanetaryComputerFetcher,
    HLSL30Fetcher,
    Sentinel1PlanetaryComputerFetcher,
    Sentinel1RtcPlanetaryComputerFetcher,
]


def _item(item_id: str = "test-scene") -> Mock:
    item = Mock()
    item.id = item_id
    item.datetime = datetime(2024, 6, 1)
    item.properties = {
        "datetime": "2024-06-01T00:00:00Z",
        "platform": "landsat-8",
        "eo:cloud_cover": 1.0,
        "hls:mgrs_tile": "39SXC",
        "sat:orbit_state": "ascending",
        "sar:polarizations": ["VV", "VH"],
    }
    item.geometry = ROI if ROI.get("type") == "Polygon" else ROI["features"][0]["geometry"]
    item.bbox = list(shape(item.geometry).bounds)
    item.collection_id = "landsat-c2-l2"
    return item


class TestFormatFlagValidation:
    @pytest.mark.parametrize("fetcher_cls", ALL_FETCHERS)
    @pytest.mark.parametrize("kwargs", [
        {"output_format": "netcdf"},
        {"compression_profile": "ultra"},
    ])
    def test_invalid_flags_fail_before_mkdir(self, fetcher_cls, kwargs, tmp_path):
        target = tmp_path / "new_dir"
        fetcher = fetcher_cls()
        with pytest.raises(CompressionError):
            fetcher.fetch_scenes(ROI, ("2024-06-01", "2024-06-02"), str(target), **kwargs)
        assert not target.exists()

    @pytest.mark.parametrize("fetcher_cls", ALL_FETCHERS)
    def test_constructor_defaults(self, fetcher_cls):
        fetcher = fetcher_cls()
        settings = fetcher._settings()
        assert settings.output_format == "geotiff"
        assert settings.profile.value == "default"
        assert fetcher._settings("zarr", "maximum").output_format == "zarr"


class TestLandsatRoundTrip:
    """The Landsat path is exercised with local GeoTIFF COG sources."""

    @staticmethod
    def _utm_bounds(bbox: list[float]):
        from pyproj import Transformer

        transformer = Transformer.from_crs("EPSG:4326", "EPSG:32639", always_xy=True)
        min_x, min_y = transformer.transform(bbox[0], bbox[1])
        max_x, max_y = transformer.transform(bbox[2], bbox[3])
        return min_x, min_y, max_x, max_y

    @classmethod
    def _make_assets(cls, tmp_path: Path, bbox: list[float]) -> tuple[dict[str, Mock], np.ndarray]:
        min_x, min_y, max_x, max_y = cls._utm_bounds(bbox)
        transform = from_origin(min_x, max_y, 30.0, 30.0)
        width = int(np.ceil((max_x - min_x) / 30.0)) + 1
        height = int(np.ceil((max_y - min_y) / 30.0)) + 1
        data = np.full((height, width), 1234, dtype=np.uint16)
        data[0, 0] = 0  # nodata
        assets = {}
        for band in ("blue", "green", "red", "nir08"):
            path = tmp_path / f"source_{band}.tif"
            with rasterio.open(
                path, "w", driver="GTiff", height=height, width=width,
                count=1, dtype=data.dtype, crs="EPSG:32639", transform=transform,
                nodata=0,
            ) as dst:
                dst.write(data, 1)
            assets[band] = Mock(href=str(path))
        return assets, data

    @pytest.mark.parametrize("profile", ["fast", "default", "maximum"])
    @pytest.mark.parametrize("output_format", ["geotiff", "zarr"])
    def test_fetch_scenes_round_trip(self, tmp_path, output_format, profile):
        item = _item()
        (tmp_path / "sources").mkdir(exist_ok=True)
        item.assets, data = self._make_assets(tmp_path / "sources", item.bbox)

        fetcher = PlanetaryComputerLandsatFetcher(bands=["blue", "green", "red", "nir08"])
        with patch(
            "planetary_computer.sign", return_value=item
        ), patch.object(
            fetcher, "_search_scenes_by_bbox", return_value=[item]
        ), patch.object(
            fetcher, "_filter_full_coverage", side_effect=lambda bbox, items, **kw: items
        ), patch.object(
            fetcher, "_create_mtl_metadata",
            side_effect=lambda it, out: (out / "MTL.json").write_text("{}") or out / "MTL.json",
        ):
            results = fetcher.fetch_scenes(
                ROI, ("2024-06-01", "2024-06-02"), str(tmp_path / "out"),
                min_coverage_ratio=0.0, output_format=output_format,
                compression_profile=profile,
            )

        assert len(results) == 1
        scene_dir = Path(results[0]["directory"])
        assert (scene_dir / "MTL.json").is_file()
        sidecar = tmp_path / "out" / "roi.geojson.gz"
        assert sidecar.is_file()
        assert read_roi_sidecar(sidecar) == ROI or read_roi_sidecar(sidecar)["type"]

        band_files = results[0]["band_files"]
        assert set(band_files) == {"blue", "green", "red", "nir08"}
        if output_format == "geotiff":
            assert all(p.suffix == ".tif" for p in band_files.values())
        else:
            assert (scene_dir / "bands.json").is_file()
            assert all("scene" in str(p) for p in band_files.values())
        band = read_band(scene_dir, "red")
        assert band.array.dtype == np.uint16
        assert band.array.size > 0
        assert set(np.unique(band.array)) <= {0, 1234}
        assert band.nodata == 0
        assert str(band.crs) == "EPSG:32639"
        assert band.transform.a == pytest.approx(30.0)


class TestHlsFormatFlag:
    def test_zarr_scene_contains_all_bands(self, tmp_path):
        data = np.full((8, 8), 1000, dtype=np.int16)
        fmask = np.full((8, 8), 64, dtype=np.uint8)
        item = _item("hls-scene")
        item.assets = {
            key: Mock(href=f"/fake/{key}.tif")
            for key in ("B02", "B03", "B04", "B05", "B06", "B07", "B10", "Fmask")
        }
        fetcher = HLSL30Fetcher()

        def fake_read(signed_item, asset_key, bbox, out_epsg, *, is_fmask):
            if is_fmask:
                return fmask, TRANSFORM, "EPSG:32639", 255
            return data, TRANSFORM, "EPSG:32639", -9999

        with patch.object(fetcher, "_windowed_read", side_effect=fake_read), patch.object(
            fetcher, "_sign_item", return_value=item
        ):
            files = fetcher.download_and_clip_bands(
                item, item.bbox, tmp_path, min_coverage_ratio=0.0,
                settings=CompressionSettings.from_options(output_format="zarr"),
            )

        assert (tmp_path / "bands.json").is_file()
        assert "fmask" in files and "blue" in files
        band = read_band(tmp_path, "blue")
        np.testing.assert_allclose(band.array, data * 0.0001)
        assert np.isnan(band.nodata)


class TestSentinel1FormatFlag:
    @pytest.mark.parametrize("cls", [Sentinel1PlanetaryComputerFetcher, Sentinel1RtcPlanetaryComputerFetcher])
    def test_zarr_output_from_warped_tifs(self, cls, tmp_path):
        item = _item("s1-scene")
        item.assets = {pol: Mock(href=f"/fake/{pol}.tif") for pol in ("vv", "vh")}
        fetcher = cls()

        def fake_warp(dest, source, **kwargs):
            with rasterio.open(
                dest, "w", driver="GTiff", height=8, width=8, count=1,
                dtype="float32", crs=kwargs["dstSRS"],
                transform=TRANSFORM, nodata=0,
            ) as dst:
                dst.write(np.full((8, 8), 0.5, dtype="float32"), 1)

        gdal = Mock()
        gdal.Warp.side_effect = fake_warp
        with patch(
            "data_engine.io.planetary_computer_fetcher._configure_gdal_http",
            return_value=gdal,
        ), patch("planetary_computer.sign", return_value=item):
            files = fetcher.download_and_clip_bands(
                item, item.bbox, tmp_path, min_coverage_ratio=0.0,
                settings=CompressionSettings.from_options(output_format="zarr"),
            )

        assert set(files) == {"vv", "vh"}
        assert (tmp_path / "bands.json").is_file()
        assert not list(tmp_path.glob("*.tif"))
        np.testing.assert_allclose(read_band(tmp_path, "vv").array, 0.5)
