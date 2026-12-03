"""Download cloud-screened HLS S30 scenes including Sentinel-2 red-edge bands.

HLS v2.0 S30 products carry four extra bands beyond the default six
reflectance bands: red-edge 1/2/3 (B05, B06, B07) and narrow NIR (B8A).
They are *opt-in* so the default download size is unchanged.  This example
mirrors a real workflow: measure cloud on the ROI-clipped Fmask (never on the
whole-tile STAC ``eo:cloud_cover``), then write only the reflectance of scenes
that pass.

Run (from the repo root, with the engine importable)::

    python examples/download_hls_s30_red_edge.py \
        --roi sample/Farms_subset.geojson \
        --start 2023-01-01 --end 2023-03-01 \
        --max-cloud-pixels 0.10 \
        --out /tmp/opencode/hls_s30_red_edge

No reflectance band is read for a scene that fails the cloud screen; Fmask is
fetched with a windowed COG read, so whole scenes are never downloaded.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
from shapely.geometry import shape
from shapely.ops import unary_union

from data_engine.io.compression import CompressionSettings, create_geotiff
from data_engine.io.planetary_computer_fetcher import (
    HLS_FMASK_NODATA,
    HLS_S30_BAND_MAPPING,
    HLS_S30_RED_EDGE_BANDS,
    HLS_S30_REQUIRED_BANDS,
    HLSS30Fetcher,
)
from data_engine.preprocess.cloud_mask import HlsFmaskMasker

MPC_ENDPOINT = "https://planetarycomputer.microsoft.com/api/stac/v1"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roi", type=Path, required=True)
    parser.add_argument("--start", default="2023-01-01")
    parser.add_argument("--end", default="2023-03-01")
    parser.add_argument(
        "--max-cloud-pixels", type=float, default=0.10,
        help="Max fraction of ROI pixels allowed cloudy (0.10 = 10 %%). Default 0.10.",
    )
    parser.add_argument("--out", type=Path, default=Path("/tmp/opencode/hls_s30_red_edge"))
    parser.add_argument("--limit", type=int, default=3, help="cap scenes to process")
    args = parser.parse_args()

    roi = gpd.read_file(args.roi)
    geom = unary_union(roi.geometry)
    bbox = [float(v) for v in geom.bounds]

    # Opt in to the four red-edge / narrow-NIR bands on top of the defaults.
    bands = list(HLS_S30_REQUIRED_BANDS) + list(HLS_S30_RED_EDGE_BANDS)
    fetcher = HLSS30Fetcher(max_cloud_cover=100.0, max_roi_cloud_cover=0.0, bands=bands)
    print(f"S30 bands: {[fetcher.BAND_MAPPING[b] for b in fetcher.bands]}")

    items = fetcher._search_scenes_by_bbox(
        bbox, datetime.fromisoformat(args.start), datetime.fromisoformat(args.end), 0.0
    )
    covered = [it for it in items if shape(it.geometry).covers(geom)][: args.limit]
    print(f"MPC items={len(items)} covering ROI={len(covered)}")

    masker = HlsFmaskMasker()
    settings = CompressionSettings()
    results = []
    for item in covered:
        signed = fetcher._sign_item(item)
        fmask, transform, crs, _ = fetcher._windowed_read(
            signed, "Fmask", bbox, fetcher._get_utm_epsg(bbox), is_fmask=True
        )
        arr = np.asarray(fmask)
        nodata_frac = float(np.count_nonzero(arr == 255) / arr.size)
        cloud_fraction = float(masker.roi_cloud_fraction(arr))
        if nodata_frac > 0 or cloud_fraction > args.max_cloud_pixels:
            print(f"  skip {item.id}: cloud={cloud_fraction:.3f} nodata={nodata_frac:.3f}")
            continue

        scene_dir = args.out / item.properties["datetime"][:10]
        scene_dir.mkdir(parents=True, exist_ok=True)
        create_geotiff(
            scene_dir / "fmask.tif", arr, crs=crs, transform=transform,
            nodata=HLS_FMASK_NODATA, settings=settings,
        )
        files = fetcher.download_and_clip_bands(
            item, bbox, scene_dir, resolution=30.0, min_coverage_ratio=0.5,
            signed_item=signed, fmask_data=arr,
            fmask_grid={"crs": crs, "transform": transform, "nodata": HLS_FMASK_NODATA},
            mask_clouds=False, settings=settings,
        )
        fetcher._create_mtl_metadata(item, scene_dir)
        print(
            f"  wrote {item.id}: cloud={cloud_fraction:.3f} "
            f"bands={[Path(p).stem for p in files.values()]}"
        )
        results.append({"item_id": item.id, "cloud_fraction": cloud_fraction, "scene_dir": str(scene_dir)})

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "red_edge_download.json").write_text(
        json.dumps({"roi": str(args.roi), "endpoint": MPC_ENDPOINT, "results": results}, indent=2),
        encoding="utf-8",
    )
    print(f"Done: {len(results)} scenes -> {args.out}")


if __name__ == "__main__":
    main()
