"""Regression tests for concurrent Sentinel-2 band reads."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import rasterio
from affine import Affine

from data_engine.io import planetary_computer_fetcher as fetcher_module


def test_sentinel_band_reads_are_parallel_and_red_band_is_used_for_coverage(
    monkeypatch, tmp_path: Path
):
    """Two remote band reads overlap, and red wins regardless of completion order."""
    barrier = threading.Barrier(2)
    active = 0
    max_active = 0
    lock = threading.Lock()
    red = np.full((2, 2), 4, dtype=np.uint16)
    blue = np.full((2, 2), 2, dtype=np.uint16)

    class FakeDataset:
        crs = "EPSG:32639"
        transform = Affine.identity()
        nodata = 0

        def __init__(self, href: str):
            self.href = href

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _band, window=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                barrier.wait(timeout=3)
                # Make blue finish first to exercise replacement by red.
                if self.href == "red":
                    time.sleep(0.02)
                    return red.copy()
                return blue.copy()
            finally:
                with lock:
                    active -= 1

        def window_transform(self, _window):
            return self.transform

    monkeypatch.setattr(rasterio, "open", lambda href: FakeDataset(href))
    monkeypatch.setattr(
        rasterio.windows, "from_bounds", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setitem(
        sys.modules,
        "planetary_computer",
        SimpleNamespace(sign=lambda item: item),
    )

    written = {}

    def fake_create_geotiff(path, data, **_kwargs):
        path = Path(path)
        path.write_bytes(b"test")
        written[path.stem] = np.asarray(data).copy()
        return path

    monkeypatch.setattr(fetcher_module, "create_geotiff", fake_create_geotiff)

    fetcher = fetcher_module.SentinelPlanetaryComputerFetcher.__new__(
        fetcher_module.SentinelPlanetaryComputerFetcher
    )
    fetcher.bands = ["blue", "red"]
    fetcher.download_workers = 2
    fetcher._get_utm_epsg = lambda _bbox: 32639

    captured = {}

    def finish_bands(*_args, **kwargs):
        captured.update(kwargs)
        return kwargs

    fetcher._finish_bands = finish_bands

    item = SimpleNamespace(
        id="synthetic-sentinel-item",
        assets={
            "B02": SimpleNamespace(href="blue"),
            "B04": SimpleNamespace(href="red"),
        },
    )

    result = fetcher.download_and_clip_bands(
        item,
        [48.0, 30.0, 48.1, 30.1],
        tmp_path,
        settings=SimpleNamespace(output_format="geotiff"),
    )

    assert max_active == 2
    assert set(result) == {"blue", "red"}
    np.testing.assert_array_equal(captured["red_data"], red)
    assert captured["red_nodata"] == 0
    assert set(written) == {"blue", "red"}

def test_sentinel_mapping_includes_all_red_edge_and_narrow_nir_bands():
    mapping = fetcher_module.SentinelPlanetaryComputerFetcher.SENTINEL_BAND_MAPPING
    assert mapping["rededge05"] == "B05"
    assert mapping["rededge06"] == "B06"
    assert mapping["rededge07"] == "B07"
    assert mapping["nir08a"] == "B8A"
