"""Slow, network-backed smoke tests for real HLS L30/S30 assets on the MPC.

Opt in with ``HLS_SMOKE=1``.  A single clipped scene per product is downloaded
into a hidden directory under ``/tmp/opencode`` — the full HLS archive is never
touched.  The tests verify the ROI clip, CRS, MTL provenance and that
``mask_clouds=False`` leaves reflectance byte-for-byte equal to the raw source
values after the documented HLS scale.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest
import rasterio
from pyproj import Transformer
from rasterio.windows import from_bounds

REPO_ROOT = Path(__file__).resolve().parents[1]
EXTENT = REPO_ROOT / "sample" / "Extent.geojson"
SMOKE_ROOT = Path("/tmp/opencode") / ".hls-smoke"

pytestmark = [
    pytest.mark.slow,
    pytest.mark.network,
    pytest.mark.skipif(
        os.environ.get("HLS_SMOKE") != "1",
        reason="set HLS_SMOKE=1 to run the slow Planetary Computer smoke test",
    ),
]


def _source_window(item, asset_key: str, bbox: list[float], crs: str):
    """Independently read the raw ROI window from the signed source COG."""
    import planetary_computer

    signed = planetary_computer.sign(item)
    href = signed.assets[asset_key].href
    with rasterio.open(href) as src:
        transformer = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
        min_x, min_y = transformer.transform(bbox[0], bbox[1])
        max_x, max_y = transformer.transform(bbox[2], bbox[3])
        window = from_bounds(min_x, min_y, max_x, max_y, src.transform)
        return src.read(1, window=window), src.dtypes[0], src.nodata


@pytest.mark.parametrize(
    "satellite,product,collection",
    [("hls-l30", "L30", "hls2-l30"), ("hls-s30", "S30", "hls2-s30")],
)
def test_real_hls_scene_over_extent_roi(satellite: str, product: str, collection: str):
    from pystac_client import Client

    from app.core.catalog import build_fetcher
    from app.core.roi import load_roi
    from data_engine.io.planetary_computer_fetcher import HLS_SR_SCALE

    roi = load_roi(EXTENT)
    bbox = list(roi.bounds)
    client = Client.open("https://planetarycomputer.microsoft.com/api/stac/v1")
    items = list(
        client.search(
            collections=[collection],
            bbox=bbox,
            datetime="2024-06-01/2024-06-30",
            limit=25,
        ).items()
    )
    candidates = [
        item
        for item in items
        if "Fmask" in item.assets and "B02" in item.assets
    ]
    if not candidates:
        pytest.skip(f"no {collection} item with Fmask/B02 over the ROI")

    # One scene only; never enumerate/download the archive.
    item = min(candidates, key=lambda it: it.datetime)
    output_dir = SMOKE_ROOT / f".{satellite}"
    fetcher = build_fetcher(satellite, max_cloud_cover=100.0)

    results = fetcher.fetch_scenes(
        roi.geometry,
        ("2024-06-01", "2024-06-30"),
        str(output_dir),
        selected_ids=[item.id],
        mask_clouds=False,
        max_roi_cloud_cover=1.0,
        min_coverage_ratio=0.0,
    )
    assert len(results) == 1, results

    result = results[0]
    mtl = json.loads(Path(result["mtl_file"]).read_text())

    # Provenance required by the change: ROI fraction, mask flag and source.
    assert mtl["product"] == product
    assert mtl["tile"] == "39RTQ"
    assert str(mtl["proj:epsg"]) == "32639"
    assert mtl["path"] is None and mtl["row"] is None
    assert mtl["mask_clouds"] is False
    assert "HlsFmaskMasker" in mtl["cloud_masker"]
    assert mtl["roi_cloud_cover"] is not None
    assert 0.0 <= mtl["roi_cloud_cover"] <= 1.0
    assert item.id in mtl["item_id"]

    files = result["band_files"]
    with rasterio.open(files["blue"]) as blue, rasterio.open(files["fmask"]) as fmask:
        assert blue.shape == fmask.shape
        assert 1 < blue.width < 3660 and 1 < blue.height < 3660
        assert str(blue.crs) == "EPSG:32639"
        assert fmask.dtypes == ("uint8",)
        assert fmask.nodata == 255
        written_blue = blue.read(1)
        written_fmask = fmask.read(1)
        assert np.isfinite(written_blue).any()

    raw_blue, dtype, nodata = _source_window(item, "B02", bbox, "EPSG:32639")
    assert dtype == "int16"
    expected = raw_blue.astype(np.float32)
    expected[expected == nodata] = np.nan
    expected *= HLS_SR_SCALE
    assert written_blue.shape == expected.shape
    np.testing.assert_allclose(written_blue, expected, rtol=1e-6, atol=1e-9, equal_nan=True)

    raw_fmask, fmask_dtype, _ = _source_window(item, "Fmask", bbox, "EPSG:32639")
    assert fmask_dtype == "uint8"
    np.testing.assert_array_equal(written_fmask, raw_fmask)
