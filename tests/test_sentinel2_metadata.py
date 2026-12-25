"""Unit and opt-in live tests for Sentinel-2 original XML metadata downloads."""

from datetime import datetime
from unittest.mock import Mock, patch

import pytest
from shapely.geometry import box

from data_engine.io.errors import DownloadError, NoSceneFoundError
from data_engine.io.planetary_computer_fetcher import SentinelPlanetaryComputerFetcher


PRODUCT_XML = (
    b'<n1:Level-2A_User_Product xmlns:n1="urn:test">'
    b'<General_Info/></n1:Level-2A_User_Product>'
)
TILE_XML = (
    b'<n1:Level-2A_Tile_ID xmlns:n1="urn:test">'
    b'<General_Info/></n1:Level-2A_Tile_ID>'
)


def make_item():
    item = Mock()
    item.id = "S2A_MSIL2A_20240610T071621_N0510_R006_T39RTQ_20240610T102000"
    item.assets = {
        "product-metadata": Mock(href="https://example.test/product.xml"),
        "granule-metadata": Mock(href="https://example.test/tile.xml"),
        "B04": Mock(href="https://example.test/should-not-download.tif"),
    }
    return item


@patch("planetary_computer.sign")
@patch("data_engine.io.planetary_computer_fetcher.requests.get")
def test_downloads_only_the_two_xml_assets(mock_get, mock_sign, tmp_path):
    item = make_item()
    mock_sign.return_value = item
    mock_get.side_effect = [
        Mock(content=PRODUCT_XML, raise_for_status=Mock()),
        Mock(content=TILE_XML, raise_for_status=Mock()),
    ]

    result = SentinelPlanetaryComputerFetcher().download_metadata_for_item(item, tmp_path)

    assert set(result) == {"product-metadata", "granule-metadata"}
    assert result["product-metadata"].name == "MTD_MSIL2A.xml"
    assert result["granule-metadata"].name == "MTD_TL.xml"
    assert result["product-metadata"].parent.name == "metadata"
    assert result["product-metadata"].read_bytes() == PRODUCT_XML
    assert result["granule-metadata"].read_bytes() == TILE_XML
    assert [call.args[0] for call in mock_get.call_args_list] == [
        "https://example.test/product.xml",
        "https://example.test/tile.xml",
    ]
    assert all(call.kwargs["timeout"] == (15, 90) for call in mock_get.call_args_list)
    assert not list(tmp_path.rglob("*.tif"))


@patch("planetary_computer.sign")
@patch("data_engine.io.planetary_computer_fetcher.requests.get")
def test_reuses_existing_valid_xml_without_network(mock_get, mock_sign, tmp_path):
    item = make_item()
    mock_sign.return_value = item
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "MTD_MSIL2A.xml").write_bytes(PRODUCT_XML)
    (metadata / "MTD_TL.xml").write_bytes(TILE_XML)

    result = SentinelPlanetaryComputerFetcher().download_metadata_for_item(item, tmp_path)

    assert len(result) == 2
    mock_get.assert_not_called()


@patch("planetary_computer.sign")
@patch("data_engine.io.planetary_computer_fetcher.requests.get")
def test_redownloads_invalid_existing_xml(mock_get, mock_sign, tmp_path):
    item = make_item()
    mock_sign.return_value = item
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "MTD_MSIL2A.xml").write_text("<broken")
    (metadata / "MTD_TL.xml").write_bytes(TILE_XML)
    mock_get.return_value = Mock(content=PRODUCT_XML, raise_for_status=Mock())

    SentinelPlanetaryComputerFetcher().download_metadata_for_item(item, tmp_path)

    mock_get.assert_called_once()
    assert (metadata / "MTD_MSIL2A.xml").read_bytes() == PRODUCT_XML
    assert not list(metadata.glob("*.part"))


@patch("planetary_computer.sign")
def test_missing_metadata_asset_fails_before_network(mock_sign, tmp_path):
    item = make_item()
    item.assets.pop("granule-metadata")
    mock_sign.return_value = item

    with pytest.raises(DownloadError, match="missing metadata assets"):
        SentinelPlanetaryComputerFetcher().download_metadata_for_item(item, tmp_path)


@patch("planetary_computer.sign")
@patch("data_engine.io.planetary_computer_fetcher.requests.get")
def test_http_error_is_reported_as_download_error(mock_get, mock_sign, tmp_path):
    item = make_item()
    mock_sign.return_value = item
    response = Mock()
    response.raise_for_status.side_effect = __import__("requests").HTTPError("403 Forbidden")
    mock_get.return_value = response

    with pytest.raises(DownloadError, match="Failed to download Sentinel-2 product-metadata"):
        SentinelPlanetaryComputerFetcher().download_metadata_for_item(item, tmp_path)
    assert mock_get.call_count == 3  # bounded retry for transient HTTP errors


def test_xml_validator_rejects_wrong_root():
    with pytest.raises(DownloadError, match="Unexpected root element"):
        SentinelPlanetaryComputerFetcher._validate_sentinel2_xml(
            b"<not-metadata/>", "product-metadata"
        )


def test_metadata_scene_backfill_does_not_invoke_raster_download(tmp_path):
    fetcher = SentinelPlanetaryComputerFetcher()
    item = make_item()
    item.datetime = datetime(2024, 6, 10)
    item.properties = {"eo:cloud_cover": 12.0}
    expected = {
        "product-metadata": tmp_path / "MTD_MSIL2A.xml",
        "granule-metadata": tmp_path / "MTD_TL.xml",
    }
    with patch.object(fetcher, "_search_scenes_by_bbox", return_value=[item]), patch.object(
        fetcher, "download_metadata_for_item", return_value=expected
    ) as download:
        results = fetcher.download_metadata_for_scenes(
            box(48.20, 30.96, 48.28, 31.05),
            ("2024-06-01", "2024-06-30"),
            tmp_path,
            selected_ids=[item.id],
        )

    assert len(results) == 1
    assert results[0]["scene_id"] == item.id
    assert results[0]["directory"].endswith("sentinel_20240610_39RTQ")
    download.assert_called_once_with(item, tmp_path / "sentinel_20240610_39RTQ", overwrite=False)


def test_metadata_scene_backfill_rejects_unmatched_selected_ids(tmp_path):
    fetcher = SentinelPlanetaryComputerFetcher()
    with patch.object(fetcher, "_search_scenes_by_bbox", return_value=[]):
        with pytest.raises(NoSceneFoundError, match="selected item"):
            fetcher.download_metadata_for_scenes(
                box(48.20, 30.96, 48.28, 31.05),
                ("2024-06-01", "2024-06-30"),
                tmp_path,
                selected_ids=["missing-scene"],
            )


@pytest.mark.network
def test_live_mpc_downloads_real_product_and_tile_xml(tmp_path):
    """Fetch one public MPC L2A scene and download its two original XML files."""
    import os

    if os.getenv("RUN_MPC_NETWORK_TESTS") != "1":
        pytest.skip("Set RUN_MPC_NETWORK_TESTS=1 to enable live MPC integration test")

    fetcher = SentinelPlanetaryComputerFetcher(max_cloud_cover=100)
    roi = box(48.20, 30.96, 48.28, 31.05)  # small KSC-area ROI
    items = fetcher._search_scenes_by_bbox(
        list(roi.bounds),
        datetime(2024, 6, 1),
        datetime(2024, 6, 30, 23, 59, 59),
        min_cloud_cover=0,
    )
    assert items, "MPC returned no Sentinel-2 L2A items for the test ROI/date range"

    item = items[0]
    files = fetcher.download_metadata_for_item(item, tmp_path / item.id)
    assert set(files) == {"product-metadata", "granule-metadata"}
    for asset_key, path in files.items():
        assert path.is_file() and path.stat().st_size > 100
        SentinelPlanetaryComputerFetcher._validate_sentinel2_xml(
            path.read_bytes(), asset_key
        )
