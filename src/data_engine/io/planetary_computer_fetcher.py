"""Planetary Computer Landsat Fetcher for METRIC ETa model.

This module provides functionality to fetch Landsat scenes directly from
Microsoft Planetary Computer's STAC API at runtime.
"""

import contextlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
import requests
from pyproj import Transformer
from pystac_client import Client
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shapely_transform
from shapely.ops import unary_union
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .compression import (
    CompressionSettings,
    create_geotiff,
    gdal_warp_creation_options,
    normalize_output_format,
    normalize_profile,
    write_roi_sidecar,
    write_zarr_scene,
)
from .errors import (
    AuthenticationError,
    DownloadError,
    GeometryError,
    NoSceneFoundError,
)

# --- NEP 50 compatibility: numpy 2.x can_cast no longer accepts Python ints/floats ---
# stackstac calls np.can_cast(1, dtype) with Python scalars which now raises TypeError.
# Patch globally so both stackstac.prepare and stackstac.to_dask work without pinning numpy.
_original_can_cast = np.can_cast


def _import_stackstac():
    """Import stackstac lazily.

    stackstac pulls in xarray/dask, which the desktop GUI's "lite" stack does
    not install.  Only the Landsat band download needs it; searching the
    catalog and downloading Sentinel-2 bands use rasterio/pystac directly.
    """
    import stackstac

    return stackstac


def _patched_can_cast(from_, to, casting="safe"):  # type: ignore
    try:
        return _original_can_cast(from_, to, casting=casting)
    except TypeError as _e:
        if "does not support Python ints" in str(_e):
            # Map Python scalar -> corresponding numpy dtype (value-agnostic, safe-cast semantics)
            if isinstance(from_, bool):
                from_dtype = np.dtype(bool)
            elif isinstance(from_, int):
                from_dtype = np.dtype("int64")
            elif isinstance(from_, float):
                from_dtype = np.dtype("float64")
            elif isinstance(from_, complex):
                from_dtype = np.dtype("complex128")
            else:
                try:
                    from_dtype = np.asarray(from_).dtype
                except Exception:
                    raise _e from _e
            return _original_can_cast(from_dtype, to, casting=casting)
        raise


np.can_cast = _patched_can_cast  # type: ignore

# --- pandas 2.x compatibility: infer_datetime_format removed ---
try:
    import pandas as pd

    _orig_to_datetime = pd.to_datetime

    def _patched_to_datetime(*args, **kwargs):  # type: ignore
        kwargs.pop("infer_datetime_format", None)
        return _orig_to_datetime(*args, **kwargs)

    pd.to_datetime = _patched_to_datetime  # type: ignore
except Exception:
    pass


# Fix PROJ database conflict with PostgreSQL on Windows
# Remove PROJ_LIB to use rasterio's bundled PROJ database instead of PostgreSQL's older version
if 'PROJ_LIB' in os.environ:
    del os.environ['PROJ_LIB']

logger = logging.getLogger(__name__)


def _bbox_to_utm_bounds(
    bbox: list[float], epsg: int
) -> tuple[float, float, float, float]:
    """Convert a WGS84 bbox to UTM bounds covering all four corners.

    Transforming only the two diagonal corners is not sufficient: in a
    projected CRS the edges of a lon/lat rectangle are curved and tilted, so
    the x/y extrema can fall on the other two corners. Transform every corner
    and take the min/max to guarantee the ROI is fully enclosed.
    """
    transformer = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    corners = [
        transformer.transform(lon, lat)
        for lon in (bbox[0], bbox[2])
        for lat in (bbox[1], bbox[3])
    ]
    return (
        min(x for x, _ in corners),
        min(y for _, y in corners),
        max(x for x, _ in corners),
        max(y for _, y in corners),
    )


# Band mapping for MPC STAC assets - matches LandsatReader.DEFAULT_BAND_MAPPING
MPC_BAND_MAPPING = {
    'blue': 'blue',
    'green': 'green',
    'red': 'red',
    'nir08': 'nir08',
    'swir16': 'swir16',
    'swir22': 'swir22',
    'lwir11': 'lwir11',
    'qa_pixel': 'qa_pixel',
}

# Required bands for METRIC processing
REQUIRED_BANDS = ['blue', 'green', 'red', 'nir08', 'swir16', 'swir22', 'lwir11', 'qa_pixel']

# Sentinel-2 specific band mapping for MPC STAC assets
SENTINEL_BAND_MAPPING = {
    'blue': 'B02',
    'green': 'B03',
    'red': 'B04',
    'rededge05': 'B05',
    'rededge06': 'B06',
    'rededge07': 'B07',
    'nir08': 'B08',
    'nir08a': 'B8A',
    'swir16': 'B11',
    'swir22': 'B12',
    'qa60': 'QA60',
    'scl': 'SCL'
}

# Required bands for Sentinel-2 METRIC processing
SENTINEL_REQUIRED_BANDS = ['blue', 'green', 'red', 'nir08', 'swir16', 'swir22', 'qa60', 'scl']

# --- HLS v2.0 (L30 / S30) -------------------------------------------------
#: HLS surface-reflectance scale. HLS v2.0 COGs are int16 with no
#: ``raster:bands`` scale in STAC; the provider scale is 0.0001.
HLS_SR_SCALE = 0.0001

#: Source nodata in the HLS reflectance/thermal COGs.  It must be converted to
#: NaN *before* applying ``HLS_SR_SCALE`` (otherwise -9999 becomes -0.9999).
HLS_NODATA = -9999

#: HLS Fmask is a uint8 bit field; all eight bits set is the nodata marker.
HLS_FMASK_NODATA = 255

#: Internal band name -> HLS L30 asset key.
HLS_L30_BAND_MAPPING = {
    'blue': 'B02',
    'green': 'B03',
    'red': 'B04',
    'nir08': 'B05',
    'swir16': 'B06',
    'swir22': 'B07',
    'lwir11': 'B10',
    'fmask': 'Fmask',
}

#: Internal band name -> HLS S30 asset key (no thermal band on Sentinel-2).
HLS_S30_BAND_MAPPING = {
    'blue': 'B02',
    'green': 'B03',
    'red': 'B04',
    'rededge05': 'B05',
    'rededge06': 'B06',
    'rededge07': 'B07',
    'nir08': 'B08',
    'nir08a': 'B8A',
    'swir16': 'B11',
    'swir22': 'B12',
    'fmask': 'Fmask',
}

#: Sentinel-2 red-edge / narrow-NIR bands (optional, opt-in via fetcher bands).
HLS_S30_RED_EDGE_BANDS = ['rededge05', 'rededge06', 'rededge07', 'nir08a']

#: Default internal bands for HLS.  S30 drops ``lwir11``; see
#: :data:`HLS_S30_REQUIRED_BANDS`.
HLS_REQUIRED_BANDS = [
    'blue', 'green', 'red', 'nir08', 'swir16', 'swir22', 'lwir11', 'fmask',
]
HLS_S30_REQUIRED_BANDS = [band for band in HLS_REQUIRED_BANDS if band != 'lwir11']


class PlanetaryComputerLandsatFetcher:
    """Fetcher for Landsat scenes from Microsoft Planetary Computer.

    This class handles authentication, searching, and downloading Landsat
    Collection 2 Level-2 scenes from Planetary Computer's STAC API.

    The fetcher downloads bands as GeoTIFF files clipped to the ROI,
    and generates MTL.json metadata files compatible with METRIC processing.

    Attributes:
        collection: STAC collection ID (default: landsat-c2-l2)
        bands: List of band names to fetch
        max_cloud_cover: Maximum cloud cover percentage (0-100)
        source_crs: CRS of input ROI geometry (default: EPSG:4326 for WGS84 lat/lon).
                   If your ROI is in a different CRS (e.g., UTM), specify it here
                   and the fetcher will transform it to WGS84 for STAC queries.
    """

    # Planetary Computer STAC endpoint
    STAC_API_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"

    #: Band names accepted by this fetcher.  Subclasses whose assets do not use
    #: the Landsat scheme (Sentinel-2, Sentinel-1) override this; the parent's
    #: ``__init__`` validates against it so each class only accepts its own.
    BAND_MAPPING = MPC_BAND_MAPPING

    def __init__(
        self,
        collection: str = "landsat-c2-l2",
        bands: list[str] = None,
        max_cloud_cover: float = 70.0,
        source_crs: str = "EPSG:4326",
        cache_dir: str = None,
        use_cache: bool = True,
        output_format: str = "geotiff",
        compression_profile: str = "default",
        zarr_format: int = 2,
        zarr_layout: str = "directory",
    ) -> None:
        """Initialize the fetcher.

        Args:
            collection: STAC collection ID (default: landsat-c2-l2)
            bands: List of band names to fetch (default: standard METRIC bands)
            max_cloud_cover: Maximum cloud cover percentage (0-100)
            source_crs: CRS of input ROI geometry (default: EPSG:4326 for WGS84 lat/lon).
                       If your ROI is in a different CRS (e.g., UTM), specify it here
                       and the fetcher will transform it to WGS84 for STAC queries.
        """
        self.collection = collection
        self.bands = bands or REQUIRED_BANDS.copy()
        self.max_cloud_cover = max_cloud_cover
        self.source_crs = source_crs
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.use_cache = use_cache
        #: Defaults for the downloader's output-format flag; validated up front.
        self.output_format = normalize_output_format(output_format)
        self.compression_profile = normalize_profile(compression_profile)
        self.zarr_format = zarr_format
        self.zarr_layout = zarr_layout

        # Validate bands against this class's own asset scheme.
        for band in self.bands:
            if band not in self.BAND_MAPPING:
                raise ValueError(f"Unknown band: {band}. Supported bands: {list(self.BAND_MAPPING.keys())}")

        # Initialize STAC client
        try:
            self.client = Client.open(self.STAC_API_URL)
            logger.info(f"Connected to Planetary Computer STAC API: {self.STAC_API_URL}")
        except Exception as e:
            logger.error(f"Failed to connect to STAC API: {e}")
            raise AuthenticationError(f"Failed to connect to STAC API: {e}") from e

    def _settings(
        self,
        output_format: str | None = None,
        compression_profile: str | None = None,
        zarr_format: int | None = None,
        zarr_layout: str | None = None,
    ) -> CompressionSettings:
        """Resolve downloader flags (invalid values fail before any I/O)."""
        return CompressionSettings.from_options(
            output_format=output_format or self.output_format,
            compression_profile=compression_profile or self.compression_profile,
            zarr_format=self.zarr_format if zarr_format is None else zarr_format,
            zarr_layout=self.zarr_layout if zarr_layout is None else zarr_layout,
        )

    @staticmethod
    def _write_roi_sidecar(output_dir: Path, roi_geometry: dict | BaseGeometry) -> None:
        """Store the ROI used for the download as a gzip-compressed GeoJSON file.

        Fails are non-fatal: the sidecar is provenance metadata, not scene data.
        """
        try:
            if isinstance(roi_geometry, dict):
                payload = roi_geometry
            else:
                from shapely.geometry import mapping

                payload = mapping(roi_geometry)
            write_roi_sidecar(output_dir, payload)
        except Exception as exc:
            logger.warning("Could not write compressed ROI sidecar: %s", exc)

    @staticmethod
    def _cleanup_scene_files(scene_dir: Path) -> None:
        """Remove partial GeoTIFF/Zarr outputs of a rejected scene."""
        import shutil

        for path in scene_dir.glob("*.tif"):
            with contextlib.suppress(OSError):
                path.unlink()
        index = scene_dir / "bands.json"
        if index.is_file():
            try:
                store_name = json.loads(index.read_text(encoding="utf-8")).get("store")
            except (OSError, ValueError):
                store_name = None
            with contextlib.suppress(OSError):
                index.unlink()
            if store_name:
                store = scene_dir / store_name
                with contextlib.suppress(OSError):
                    if store.is_dir():
                        shutil.rmtree(store)
                    else:
                        store.unlink(missing_ok=True)

    def _finish_bands(
        self,
        output_dir: Path,
        downloaded_files: dict[str, Path],
        *,
        settings: CompressionSettings,
        item_id: str,
        min_coverage_ratio: float,
        red_data: np.ndarray | None,
        red_nodata: float | None,
        arrays: dict[str, np.ndarray] | None = None,
        grid: dict[str, Any] | None = None,
    ) -> dict[str, Path]:
        """Write a Zarr store when requested and validate ROI coverage."""
        if settings.output_format == "zarr":
            if not arrays:
                raise DownloadError(f"No bands could be written as Zarr for {item_id}")
            store_name = "scene.zip" if settings.zarr_layout == "zip" else "scene.zarr"
            downloaded_files = write_zarr_scene(
                output_dir / store_name,
                arrays,
                crs=grid["crs"] if grid else "EPSG:4326",
                transform=grid["transform"] if grid else None,
                nodata=grid.get("nodata") if grid else None,
                settings=settings,
            )

        if red_data is None:
            red_path = downloaded_files.get("red")
            if red_path and Path(red_path).exists():
                with rasterio.open(str(red_path)) as src:
                    red_data, red_nodata = src.read(1), src.nodata

        if red_data is not None:
            if red_nodata is not None and np.issubdtype(red_data.dtype, np.floating) and np.isnan(red_nodata):
                valid = np.isfinite(red_data)
            elif red_nodata is None:
                valid = np.ones(red_data.shape, dtype=bool)
            else:
                valid = red_data != red_nodata
            valid &= red_data > 0
            ratio = float(np.count_nonzero(valid)) / valid.size if valid.size else 0.0
            logger.info(f"Valid coverage for {item_id}: {ratio:.3f}")
            if ratio < min_coverage_ratio:
                self._cleanup_scene_files(output_dir)
                raise DownloadError(
                    f"Scene {item_id} has insufficient valid pixel coverage "
                    f"({ratio:.1%} < {min_coverage_ratio:.1%})"
                )
        else:
            logger.warning("Could not check coverage: red band not available")
        return downloaded_files

    def fetch_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
        output_dir: str,
        min_cloud_cover: float = 0.0,
        resolution: float = 30.0,
        sort_by: str = 'date',
        min_coverage_ratio: float = 1,
        selected_ids: list[str] | None = None,
        output_format: str | None = None,
        compression_profile: str | None = None,
        zarr_format: int | None = None,
        zarr_layout: str | None = None,
    ) -> list[dict]:
        """
        Fetch and download Landsat scenes clipped to ROI.

        Args:
            roi_geometry: GeoJSON geometry dict or shapely geometry for the area of interest
            date_range: Tuple of (start_date, end_date) - both inclusive
            output_dir: Directory to save output files
            min_cloud_cover: Minimum cloud cover percentage (0-100) to filter out clear scenes
            resolution: Output resolution in meters (default: 30.0 for Landsat)
            sort_by: Sort results by 'date' (default) or 'cloud_cover'
            min_coverage_ratio: Minimum valid pixel coverage ratio (default: 0.55 = 55%)

        Returns:
            List of dicts with scene info and file paths:
                {
                    "scene_id": str,
                    "date": str (YYYY-MM-DD),
                    "cloud_cover": float,
                    "path": str,
                    "row": str,
                    "directory": str,
                    "bands_downloaded": int,
                    "mtl_file": str (path),
                    "band_files": Dict[str, Path] (band name -> file path)
                }
            Sorted by date (ascending) or cloud cover (ascending) based on sort_by param

        Raises:
            NoSceneFoundError: No suitable scenes found
            AuthenticationError: MPC authentication failed
            DownloadError: Band download failed for one or more scenes
            GeometryError: Invalid ROI geometry
        """
        # Validate the output-format flag before creating any scene directory.
        settings = self._settings(
            output_format, compression_profile, zarr_format, zarr_layout
        )

        # Normalize ROI geometry
        roi_geometry = self._normalize_geometry(roi_geometry)
        roi_bbox = list(roi_geometry.bounds)

        # Normalize dates
        start_date, end_date = self._normalize_dates(date_range)

        # Ensure output directory exists
        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        # Search using bbox
        items = self._search_scenes_by_bbox(roi_bbox, start_date, end_date, min_cloud_cover)

        # Filter for full ROI coverage
        full_coverage_items = self._filter_full_coverage(roi_bbox, items)

        if not full_coverage_items:
            raise NoSceneFoundError("No scenes found with full ROI coverage")
        if sort_by == 'cloud_cover':
            full_coverage_items.sort(key=lambda item: item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 100.0)))
        else:
            full_coverage_items.sort(key=lambda item: item.datetime)

        logger.info(f"Found {len(full_coverage_items)} qualifying scenes with full coverage")

        # Restrict to the scenes the caller actually selected (if any).
        if selected_ids is not None:
            wanted = {str(sid) for sid in selected_ids}
            full_coverage_items = [item for item in full_coverage_items if str(item.id) in wanted]
            if not full_coverage_items:
                logger.info("None of the selected scenes matched the catalog; nothing to download")
                return []

        # Download each scene
        results = []
        for item in full_coverage_items:
            scene_date = item.properties["datetime"][:10]
            path = item.properties.get('landsat:wrs_path')
            row = item.properties.get('landsat:wrs_row')

            # Create scene directory
            scene_dir = output_path / f"landsat_{scene_date.replace('-', '')}_{path}_{row}"
            scene_dir.mkdir(parents=True, exist_ok=True)

            # Skip download if scene already exists on disk
            existing = self._find_existing_scene(scene_dir)
            if existing is not None:
                downloaded_files, mtl_path = existing
                logger.info(f"Scene {item.id} already downloaded, skipping: {scene_dir}")
            else:
                # Download and clip bands
                try:
                    downloaded_files = self.download_and_clip_bands(
                        item, roi_bbox, scene_dir, resolution, min_coverage_ratio,
                        settings=settings,
                    )
                except DownloadError as e:
                    # Scene has insufficient coverage, try next scene
                    logger.warning(f"Skipping scene {item.id}: {e}")
                    self._cleanup_scene_files(scene_dir)
                    continue

                # Create MTL.json
                mtl_path = self._create_mtl_metadata(item, scene_dir)

            results.append({
                "scene_id": item.id,
                "date": scene_date,
                "cloud_cover": item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0)),
                "path": path,
                "row": row,
                "directory": str(scene_dir),
                "bands_downloaded": len(downloaded_files),
                "mtl_file": str(mtl_path),
                "band_files": downloaded_files
            })

        if not results:
            raise NoSceneFoundError(
                "No scenes found with sufficient valid pixel coverage. "
                f"Tried {len(full_coverage_items)} scene(s) but all had coverage < {min_coverage_ratio * 100:.0f}%"
            )

        self._write_roi_sidecar(output_path, roi_geometry)
        return results

    def _find_existing_scene(self, scene_dir: Path) -> tuple[dict[str, Path], Path] | None:
        """Check if a scene was already downloaded.

        A scene counts as complete when its directory contains all
        required band .tif files plus an MTL.json metadata file.

        Args:
            scene_dir: Scene output directory to inspect

        Returns:
            (band_files, mtl_path) tuple if complete, else None
        """
        if not scene_dir.is_dir():
            return None
        mtl_candidates = list(scene_dir.glob("MTL*.json"))
        if not mtl_candidates:
            return None

        index_path = scene_dir / "bands.json"
        if index_path.is_file():
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
                store = scene_dir / index["store"]
                names = set(index.get("bands", {}))
            except (OSError, ValueError, KeyError):
                return None
            if not store.exists() or not set(self.bands).issubset(names):
                return None
            band_files = {
                band: Path(index["bands"][band]) for band in self.bands
            }
            return band_files, mtl_candidates[0]

        band_files = {}
        for band in self.bands:
            band_path = scene_dir / f"{band}.tif"
            if not band_path.is_file():
                return None
            band_files[band] = band_path
        return band_files, mtl_candidates[0]

    def search_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime]
    ) -> list[dict]:
        """Search for available scenes (returns metadata only, no download).

        Args:
            roi_geometry: GeoJSON geometry dict or shapely geometry
            date_range: Tuple of (start_date, end_date) as strings or datetime

        Returns:
            List of scene metadata dictionaries
        """
        roi_geometry = self._normalize_geometry(roi_geometry)
        start_date, end_date = self._normalize_dates(date_range)

        # Get bbox from ROI geometry
        bbox = list(roi_geometry.bounds)

        # Search with bbox
        search_params = {
            "collections": [self.collection],
            "bbox": bbox,
            "datetime": f"{start_date.isoformat()}/{end_date.isoformat()}",
            "limit": 100,
        }

        try:
            items = list(self.client.search(**search_params).items())
        except Exception as e:
            logger.error(f"STAC search failed: {e}")
            raise

        # Convert to metadata dicts
        results = []
        for item in items:
            cloud_cover = item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0))
            if cloud_cover <= self.max_cloud_cover:
                results.append({
                    'id': item.id,
                    'datetime': item.datetime,
                    'cloud_cover': cloud_cover,
                    'platform': item.properties.get('platform'),
                    'bbox': item.bbox,
                    'geometry': item.geometry,
                })

        return results

    def get_scene_count(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime]
    ) -> int:
        """Get count of available scenes without downloading.

        Args:
            roi_geometry: GeoJSON geometry dict or shapely geometry
            date_range: Tuple of (start_date, end_date) as strings or datetime

        Returns:
            Number of scenes that match the criteria (including partial overlaps)
        """
        try:
            results = self.search_scenes(roi_geometry, date_range)
            return len(results)
        except Exception as e:
            logger.error(f"Failed to get scene count: {e}")
            return 0

    def _search_scenes_by_bbox(
        self,
        bbox: list[float],
        start_date: datetime,
        end_date: datetime,
        min_cloud_cover: float
    ) -> list:
        """Internal method to search STAC API for scenes using bbox.

        Args:
            bbox: [min_lon, min_lat, max_lon, max_lat] in WGS84
            start_date: Start datetime
            end_date: End datetime
            min_cloud_cover: Minimum cloud cover percentage

        Returns:
            List of STAC items that intersect with bbox and meet cloud cover criteria
        """
        # Build search parameters
        search_params = {
            "collections": [self.collection],
            "bbox": bbox,
            "datetime": f"{start_date.isoformat()}/{end_date.isoformat()}",
            "limit": 100,
        }

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=1, max=30),
            retry=retry_if_exception_type(requests.RequestException),
            reraise=True,
        )
        def _do_search() -> list:
            try:
                return list(self.client.search(**search_params).items())
            except Exception as exc:
                logger.error(f"STAC search request failed: {exc}")
                raise AuthenticationError(f"STAC search failed: {exc}") from exc

        items = _do_search()

        # Filter by cloud cover - ensure we don't exceed max_cloud_cover
        filtered = []
        for item in items:
            cloud_cover = item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0))
            if cloud_cover <= self.max_cloud_cover:
                filtered.append(item)
            else:
                logger.debug(f"Scene {item.id} filtered out: cloud cover {cloud_cover}% > {self.max_cloud_cover}%")

        logger.info(f"Found {len(filtered)} scenes with cloud cover <= {self.max_cloud_cover}%")
        return filtered

    def _filter_full_coverage(
        self,
        roi_bbox: list[float],
        items: list,
    ) -> list:
        """Filter items to only those that fully contain the ROI geometry.

        This method provides an initial filter based on scene footprint geometry.
        Note: Final validation of actual pixel coverage happens AFTER downloading
        in the download_and_clip_bands method.

        Args:
            roi_bbox: [min_lon, min_lat, max_lon, max_lat] in WGS84
            items: List of STAC items

        Returns:
            List of items where ROI bbox intersects with scene footprint
        """
        from shapely.geometry import shape

        roi_box = box(roi_bbox[0], roi_bbox[1], roi_bbox[2], roi_bbox[3])
        candidates = []

        for item in items:
            # Use the scene footprint geometry
            try:
                scene_footprint = shape(item.geometry)
            except Exception as e:
                logger.warning(f"Could not parse scene geometry for {item.id}: {e}")
                continue

            # Check if there's any intersection (looser filter at this stage)
            # Final validation will be done after download
            if roi_box.intersects(scene_footprint):
                candidates.append(item)
            else:
                logger.debug(f"Scene {item.id} does not intersect with ROI at all")

        logger.info(f"Initial filter: {len(candidates)} scenes intersect with ROI (final validation after download)")

        return candidates

    def download_and_clip_bands(
        self,
        item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 30.0,
        min_coverage_ratio: float = 0.55,
        settings: CompressionSettings | None = None,
    ) -> dict[str, Path]:
        """Download and clip Landsat bands using rasterio directly.

        Bands are saved as ``<internal_name>.tif`` (e.g. ``red.tif``) so that
        the downstream pipeline can load them by their internal METRIC name.
        This uses rasterio's windowed reading (HTTP range requests) and does
        not require stackstac, so it works on the "lite" dependency stack.
        """
        settings = settings or CompressionSettings()

        try:
            import planetary_computer
            signed_item = planetary_computer.sign(item)
            logger.debug(f"Successfully signed item: {item.id}")
        except Exception as e:
            logger.error(f"Failed to sign item {item.id}: {e}")
            raise AuthenticationError(f"MPC authentication failed for item {item.id}: {e}") from e

        utm_epsg = self._get_utm_epsg(bbox)
        utm_bounds = _bbox_to_utm_bounds(bbox, utm_epsg)

        asset_keys = [b for b in self.bands if b in signed_item.assets]
        if not asset_keys:
            raise DownloadError(f"No required bands found in item {item.id}")

        out_crs = f"EPSG:{utm_epsg}"
        downloaded_files: dict[str, Path] = {}
        asset_to_internal = {k: k for k in self.bands}
        arrays: dict[str, np.ndarray] = {}
        grid: dict[str, Any] = {"crs": out_crs, "transform": None, "nodata": {}}
        red_data: np.ndarray | None = None
        red_nodata: float | None = None

        for asset_key in asset_keys:
            try:
                asset_href = signed_item.assets[asset_key].href
                logger.info(f"Downloading band {asset_key} from {asset_href[:80]}...")

                import gc

                from rasterio.windows import from_bounds

                with rasterio.open(asset_href) as src:
                    src_crs = src.crs
                    src_transform = src.transform

                    window = from_bounds(
                        utm_bounds[0], utm_bounds[1],
                        utm_bounds[2], utm_bounds[3],
                        src_transform,
                    )

                    data = src.read(1, window=window)
                    out_transform = src.window_transform(window)
                    nodata_val = src.nodata

                gc.collect()

                out_crs = f"EPSG:{utm_epsg}"
                if str(src_crs) != out_crs:
                    from rasterio.warp import (
                        Resampling,
                        calculate_default_transform,
                        reproject,
                    )
                    dst_transform, dst_width, dst_height = calculate_default_transform(
                        src_crs, out_crs,
                        data.shape[1], data.shape[0],
                        utm_bounds[0], utm_bounds[1], utm_bounds[2], utm_bounds[3]
                    )
                    dst_data = np.zeros((dst_height, dst_width), dtype=data.dtype)
                    reproject(
                        source=data, destination=dst_data,
                        src_transform=out_transform, src_crs=src_crs,
                        dst_transform=dst_transform, dst_crs=out_crs,
                        resampling=Resampling.bilinear
                    )
                    data = dst_data
                    out_transform = dst_transform

                internal_name = asset_to_internal.get(asset_key, asset_key)
                grid["transform"] = out_transform
                grid["nodata"][internal_name] = nodata_val
                if settings.output_format == "zarr":
                    arrays[internal_name] = data
                    logger.info(f"Buffered Landsat band {internal_name} for Zarr")
                else:
                    out_path = create_geotiff(
                        output_dir / f"{internal_name}.tif", data,
                        crs=out_crs, transform=out_transform,
                        nodata=nodata_val, settings=settings,
                    )
                    downloaded_files[internal_name] = out_path
                    logger.info(f"Saved Landsat band {internal_name} -> {out_path}")
                if internal_name == "red":
                    red_data, red_nodata = data, nodata_val

                del data
                gc.collect()

            except Exception as e:
                logger.warning(f"Failed to download band {asset_key}: {e}")
                continue

        if not downloaded_files and not arrays:
            raise DownloadError(f"No bands could be downloaded for {item.id}")

        return self._finish_bands(
            output_dir, downloaded_files, settings=settings, item_id=item.id,
            min_coverage_ratio=min_coverage_ratio, red_data=red_data,
            red_nodata=red_nodata, arrays=arrays, grid=grid,
        )

    def _create_mtl_metadata(self, item, output_dir: Path) -> Path:
        """Create MTL.json from STAC item properties.

        Args:
            item: STAC item
            output_dir: Directory to save MTL.json

        Returns:
            Path to the created MTL.json file
        """
        scene_id = item.id
        scene_date = item.properties["datetime"][:10]
        cloud_cover = item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0))
        path = item.properties.get('landsat:wrs_path')
        row = item.properties.get('landsat:wrs_row')
        sun_elevation = item.properties.get("view:sun_elevation")
        sun_azimuth = item.properties.get("view:sun_azimuth")

        # Derive platform and instruments from the Landsat scene_id prefix
        # (e.g. LC08 -> landsat-8 / oli_tirs; LC09 -> landsat-9 / oli_tirs)
        platform = "unknown"
        instruments = []
        if scene_id:
            prefix = scene_id.split('_')[0].upper()
            if prefix in ("LC08", "LO08"):
                platform = "landsat-8"
                instruments = ["oli", "tirs"]
            elif prefix in ("LC09", "LO09"):
                platform = "landsat-9"
                instruments = ["oli", "tirs"]
            elif prefix in ("LC07",):
                platform = "landsat-7"
                instruments = ["etm"]

        # Derive processing level (L2SP/L1TP/...) if present in properties
        correction = item.properties.get("landsat:correction") or item.properties.get("landsat:processing_level")

        # Use the Landsat product scene_id if available
        landsat_scene_id = item.properties.get("landsat:scene_id", scene_id)

        mtl_data = {
            "item_id": scene_id,
            "landsat:scene_id": landsat_scene_id,
            "datetime": scene_date,
            "platform": platform,
            "instruments": instruments,
            "landsat_correction": correction,
            "cloud_cover": cloud_cover,
            "path": path,
            "row": row,
            "sun_elevation": sun_elevation,
            "sun_azimuth": sun_azimuth,
            "geometry": item.geometry,
            "bbox": item.bbox,
            "collection": item.collection_id,
            "properties": item.properties,
            "assets": list(item.assets.keys()),
        }

        # Add MTL-compatible structure
        mtl_data["METADATA"] = {
            "PRODUCT_METADATA": {
                "LANDSAT_PRODUCT_ID": scene_id,
                "ACQUISITION_DATE": scene_date,
                "WRS Path": str(path).zfill(3) if path else "N/A",
                "WRS Row": str(row).zfill(3) if row else "N/A",
                "CLOUD_COVER": cloud_cover,
            },
            "SUN_PARAMETERS": {
                "SUN_ELEVATION": sun_elevation,
                "SUN_AZIMUTH": sun_azimuth
            }
        }

        mtl_path = output_dir / "MTL.json"
        with open(mtl_path, 'w') as f:
            json.dump(mtl_data, f, indent=2, default=str)

        logger.info(f"Created MTL.json at {mtl_path}")
        return mtl_path

    def _get_utm_epsg(self, bbox: list[float]) -> int:
        """Determine UTM EPSG code for a given bbox in WGS84.

        Args:
            bbox: [min_lon, min_lat, max_lon, max_lat] in WGS84

        Returns:
            EPSG code for the appropriate UTM zone
        """
        # Calculate centroid
        lon_center = (bbox[0] + bbox[2]) / 2
        lat_center = (bbox[1] + bbox[3]) / 2

        # UTM zone number
        zone_number = int((lon_center + 180) / 6) + 1

        # Northern or Southern hemisphere
        epsg = 32600 + zone_number if lat_center >= 0 else 32700 + zone_number

        return epsg

    def _normalize_geometry(
        self,
        geometry: dict | BaseGeometry,
        target_crs: str = None
    ) -> BaseGeometry:
        """Normalize input geometry to shapely geometry and transform to WGS84.

        Args:
            geometry: GeoJSON dict or shapely geometry in source_crs
            target_crs: Override source CRS detection. If provided, use this CRS.
                       If not provided, will try to detect from geometry or use self.source_crs.

        Returns:
            Shapely geometry in WGS84 (EPSG:4326)

        Raises:
            GeometryError: If geometry is invalid or transformation fails
        """
        from shapely.geometry import shape

        if isinstance(geometry, dict):
            geom_type = geometry.get("type")
            geom_type_lower = geom_type.lower() if isinstance(geom_type, str) else None
            # Handle GeoJSON FeatureCollection -> union of all feature geometries
            if geom_type_lower == "featurecollection":
                features = geometry.get("features", [])
                if not features:
                    raise GeometryError("FeatureCollection has no features")
                geoms = []
                for feat in features:
                    if not isinstance(feat, dict):
                        continue
                    ftype = feat.get("type")
                    ftype_lower = ftype.lower() if isinstance(ftype, str) else None
                    if ftype_lower == "feature":
                        g = feat.get("geometry")
                        if g is None:
                            continue
                        try:
                            geoms.append(shape(g))
                        except Exception as e:
                            raise GeometryError(f"Invalid GeoJSON geometry in Feature: {e}") from e
                    else:
                        # FeatureCollection containing bare geometries (non-standard but handle)
                        try:
                            geoms.append(shape(feat))
                        except Exception as e:
                            raise GeometryError(f"Invalid GeoJSON geometry in FeatureCollection: {e}") from e
                if not geoms:
                    raise GeometryError("FeatureCollection contains no valid geometries")
                geom = unary_union(geoms) if len(geoms) > 1 else geoms[0]
            elif geom_type_lower == "feature":
                g = geometry.get("geometry")
                if g is None:
                    raise GeometryError("Feature has no geometry")
                try:
                    geom = shape(g)
                except Exception as e:
                    raise GeometryError(f"Invalid GeoJSON geometry: {e}") from e
            else:
                # Plain geometry dict (Polygon, MultiPolygon, GeometryCollection, etc.)
                try:
                    geom = shape(geometry)
                except Exception as e:
                    raise GeometryError(f"Invalid GeoJSON geometry: {e}") from e
        elif isinstance(geometry, BaseGeometry):
            geom = geometry
        else:
            raise GeometryError(
                f"Geometry must be dict or shapely geometry, got {type(geometry)}"
            )

        if geom.is_empty:
            raise GeometryError("Geometry is empty")

        # Determine source CRS
        source_crs = target_crs or self.source_crs

        # Try to detect CRS from geometry if it has a CRS (e.g., from GeoJSON with CRS info)
        if target_crs is None and hasattr(geom, 'crs') and geom.crs:
            source_crs = str(geom.crs)
            logger.debug(f"Detected CRS from geometry: {source_crs}")

        # If still not determined, check if bounds are in WGS84 range
        if target_crs is None and source_crs.upper() == "EPSG:4326":
            bounds = geom.bounds  # (minx, miny, maxx, maxy)
            # Check if bounds are outside WGS84 range (lon: -180 to 180, lat: -90 to 90)
            if bounds[0] < -180 or bounds[1] < -90 or bounds[2] > 180 or bounds[3] > 90:
                # Bounds are outside WGS84 range, likely in a projected CRS
                logger.warning(f"Geometry bounds {bounds} are outside WGS84 range, attempting to detect UTM zone")
                # Try to determine UTM zone from centroid
                centroid = geom.centroid
                lon, lat = centroid.x, centroid.y
                if lat >= 0:
                    zone = int((lon + 180) / 6) + 1
                    source_crs = f"EPSG:326{zone:02d}"  # Northern hemisphere UTM
                else:
                    zone = int((lon + 180) / 6) + 1
                    source_crs = f"EPSG:327{zone:02d}"  # Southern hemisphere UTM
                logger.info(f"Auto-detected source CRS as {source_crs} based on geometry bounds")

        # Transform to WGS84 if needed
        if source_crs.upper() != "EPSG:4326":
            try:
                transformer = Transformer.from_crs(
                    source_crs, "EPSG:4326", always_xy=True
                )
                geom = shapely_transform(transformer.transform, geom)
                logger.debug(f"Transformed geometry from {source_crs} to WGS84")
            except Exception as e:
                raise GeometryError(
                    f"Failed to transform geometry from {source_crs} to WGS84: {e}"
                ) from e

        return geom

    def _normalize_dates(
        self,
        date_range: tuple[str | datetime, str | datetime]
    ) -> tuple[datetime, datetime]:
        """Normalize date range to datetime objects.

        Args:
            date_range: Tuple of (start_date, end_date) as strings or datetime

        Returns:
            Tuple of (start_datetime, end_datetime)
        """
        start, end = date_range

        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if isinstance(end, str):
            end = datetime.fromisoformat(end)

        # Ensure end date includes the full day
        if end.time() == datetime.min.time():
            end = end + timedelta(days=1) - timedelta(seconds=1)

        if start > end:
            raise ValueError(f"Start date {start} is after end date {end}")

        return start, end


class SentinelPlanetaryComputerFetcher(PlanetaryComputerLandsatFetcher):
    """Fetcher for Sentinel-2 scenes from Microsoft Planetary Computer.

    This class handles authentication, searching, and downloading Sentinel-2
    L2A scenes from Planetary Computer's STAC API. It reuses geometry and
    date normalization methods from the parent Landsat fetcher but uses the
    ``sentinel-2-l2a`` STAC collection and maps internal band names
    (blue, green, red, nir08, …) to Sentinel‑2 asset keys (B02, B03, B04, B08, …).
    """

    # Band mapping from internal (METRIC) names to Sentinel‑2 STAC asset keys
    SENTINEL_BAND_MAPPING = {
        'blue': 'B02',
        'green': 'B03',
        'red': 'B04',
        'rededge05': 'B05',
        'rededge06': 'B06',
        'rededge07': 'B07',
        'nir08': 'B08',
        'nir08a': 'B8A',
        'swir16': 'B11',
        'swir22': 'B12',
        'qa60': 'QA60',
        'scl': 'SCL',
    }

    #: Sentinel-2 validates against its own asset names, not the Landsat ones.
    BAND_MAPPING = SENTINEL_BAND_MAPPING
    #: Maximum simultaneous remote Sentinel-2 COG window reads by default.
    DEFAULT_DOWNLOAD_WORKERS = 4

    def __init__(
        self,
        collection: str = "sentinel-2-l2a",
        bands: list[str] = None,
        max_cloud_cover: float = 70.0,
        source_crs: str = "EPSG:4326",
        download_workers: int = DEFAULT_DOWNLOAD_WORKERS,
    ) -> None:
        """Initialize the fetcher.

        Args:
            download_workers: Maximum number of Sentinel-2 band COG windows
                read concurrently. Defaults to four; set to one to disable
                concurrent band reads.
        """
        # Use internal band names (blue, green, …) as the primary band list.
        required = ['blue', 'green', 'red', 'nir08', 'swir16', 'swir22', 'qa60', 'scl']
        if download_workers < 1:
            raise ValueError("download_workers must be >= 1")
        self.download_workers = int(download_workers)
        super().__init__(
            collection=collection,
            bands=bands or required,
            max_cloud_cover=max_cloud_cover,
            source_crs=source_crs,
        )

    def search_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
    ) -> list[dict]:
        """Search for available Sentinel-2 scenes.

        Returns metadata dicts with ``id``, ``datetime``, ``cloud_cover``,
        ``platform``, and ``geometry``.
        """
        roi_geometry = self._normalize_geometry(roi_geometry)
        start_date, end_date = self._normalize_dates(date_range)

        bbox = list(roi_geometry.bounds)
        search_params = {
            "collections": [self.collection],
            "bbox": bbox,
            "datetime": f"{start_date.isoformat()}/{end_date.isoformat()}",
            "limit": 100,
        }
        try:
            items = list(self.client.search(**search_params).items())
        except Exception as e:
            logger.error(f"STAC search failed: {e}")
            raise AuthenticationError(f"STAC search failed: {e}") from e

        results = []
        for item in items:
            cloud_cover = item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0))
            if cloud_cover <= self.max_cloud_cover:
                results.append({
                    'id': item.id,
                    'datetime': item.datetime,
                    'cloud_cover': cloud_cover,
                    'platform': item.properties.get('platform'),
                    'bbox': item.bbox,
                    'geometry': item.geometry,
                })
        return results

    def download_and_clip_bands(
        self,
        item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 10.0,
        min_coverage_ratio: float = 0.55,
        settings: CompressionSettings | None = None,
    ) -> dict[str, Path]:
        """Download and clip Sentinel-2 bands using rasterio directly.

        Bands are saved as ``<internal_name>.tif`` (e.g. ``blue.tif``,
        ``green.tif``, …) so that the downstream pipeline can load them by
        their internal METRIC name.

        This method uses rasterio's windowed reading to avoid file handle
        issues that can occur with stackstac on Windows.
        """
        try:
            import planetary_computer
            signed_item = planetary_computer.sign(item)
        except Exception as e:
            raise AuthenticationError(
                f"MPC authentication failed for {item.id}: {e}"
            ) from e

        settings = settings or CompressionSettings()

        utm_epsg = self._get_utm_epsg(bbox)
        utm_bounds = _bbox_to_utm_bounds(bbox, utm_epsg)
        out_crs = f"EPSG:{utm_epsg}"

        # Resolve internal band names → Sentinel asset keys
        asset_keys = [
            self.SENTINEL_BAND_MAPPING[b]
            for b in self.bands
            if b in self.SENTINEL_BAND_MAPPING
            and self.SENTINEL_BAND_MAPPING[b] in signed_item.assets
        ]
        if not asset_keys:
            raise DownloadError(
                f"No required bands found in Sentinel-2 item {item.id}. "
                f"Available assets: {list(signed_item.assets.keys())}"
            )

        # Read remote COG windows concurrently. Each worker owns its rasterio
        # dataset handle; processing/writing remains in the caller thread so
        # output creation and shared metadata updates are deterministic.
        downloaded_files: dict[str, Path] = {}
        asset_to_internal = {v: k for k, v in self.SENTINEL_BAND_MAPPING.items()}
        arrays: dict[str, np.ndarray] = {}
        grid: dict[str, Any] = {"crs": out_crs, "transform": None, "nodata": {}}
        red_data: np.ndarray | None = None
        red_nodata: float | None = None

        def read_band(asset_key: str) -> tuple[str, np.ndarray, Any, Any]:
            """Fetch one ROI window and reproject it to the target UTM CRS."""
            asset_href = signed_item.assets[asset_key].href
            logger.info(
                "Downloading Sentinel-2 band %s from %s...",
                asset_key, asset_href[:80],
            )
            from rasterio.windows import from_bounds

            with rasterio.open(asset_href) as src:
                src_crs = src.crs
                src_transform = src.transform
                window = from_bounds(
                    utm_bounds[0], utm_bounds[1],
                    utm_bounds[2], utm_bounds[3],
                    src_transform,
                )
                data = src.read(1, window=window)
                out_transform = src.window_transform(window)
                nodata_val = src.nodata

            if str(src_crs) != out_crs:
                from rasterio.warp import (
                    Resampling,
                    calculate_default_transform,
                    reproject,
                )
                dst_transform, dst_width, dst_height = calculate_default_transform(
                    src_crs, out_crs,
                    data.shape[1], data.shape[0],
                    utm_bounds[0], utm_bounds[1],
                    utm_bounds[2], utm_bounds[3],
                )
                dst_data = np.zeros((dst_height, dst_width), dtype=data.dtype)
                reproject(
                    source=data, destination=dst_data,
                    src_transform=out_transform, src_crs=src_crs,
                    dst_transform=dst_transform, dst_crs=out_crs,
                    resampling=Resampling.bilinear,
                )
                data = dst_data
                out_transform = dst_transform

            return asset_key, data, out_transform, nodata_val

        worker_count = min(self.download_workers, len(asset_keys))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(read_band, asset_key): asset_key
                for asset_key in asset_keys
            }
            for future in as_completed(futures):
                # Drop the mapping reference as soon as a completed result is
                # consumed, so its potentially large NumPy array can be freed.
                asset_key = futures.pop(future)
                try:
                    _, data, out_transform, nodata_val = future.result()
                    internal_name = asset_to_internal.get(asset_key, asset_key)
                    grid["nodata"][internal_name] = nodata_val
                    # Keep the red-band grid as the scene reference grid when
                    # available; otherwise use the first successfully read band.
                    if grid["transform"] is None or internal_name == "red":
                        grid["transform"] = out_transform

                    if settings.output_format == "zarr":
                        arrays[internal_name] = data
                        logger.info("Buffered Sentinel-2 band %s for Zarr", internal_name)
                    else:
                        out_path = create_geotiff(
                            output_dir / f"{internal_name}.tif", data,
                            crs=out_crs, transform=out_transform,
                            nodata=nodata_val, settings=settings,
                        )
                        downloaded_files[internal_name] = out_path
                        logger.info(
                            "Saved Sentinel-2 band %s -> %s",
                            internal_name, out_path,
                        )

                    # Explicit None check: NumPy arrays cannot be used as
                    # booleans. Always prefer red for coverage validation,
                    # regardless of which concurrent task finishes first.
                    if internal_name == "red" or red_data is None:
                        red_data, red_nodata = data, nodata_val
                    del data
                except Exception as exc:
                    logger.warning(
                        "Failed to download Sentinel-2 band %s: %s",
                        asset_key, exc,
                    )

        if not downloaded_files and not arrays:
            raise DownloadError(f"No bands could be downloaded for {item.id}")

        return self._finish_bands(
            output_dir, downloaded_files, settings=settings, item_id=item.id,
            min_coverage_ratio=min_coverage_ratio, red_data=red_data,
            red_nodata=red_nodata, arrays=arrays, grid=grid,
        )

    @staticmethod
    def _validate_sentinel2_xml(content: bytes, asset_key: str) -> None:
        """Validate an original Sentinel-2 L2A metadata XML document."""
        import xml.etree.ElementTree as ET

        if not content:
            raise DownloadError(f"Sentinel-2 {asset_key} asset is empty")
        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            raise DownloadError(f"Invalid Sentinel-2 {asset_key} XML: {exc}") from exc
        root_name = root.tag.rsplit("}", 1)[-1]
        expected = {"product-metadata": "Level-2A_User_Product",
                    "granule-metadata": "Level-2A_Tile_ID"}[asset_key]
        if expected not in root_name:
            raise DownloadError(
                f"Unexpected root element for {asset_key}: {root_name!r}; expected {expected!r}"
            )

    @staticmethod
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception_type(requests.RequestException),
        reraise=True,
    )
    def _request_sentinel2_metadata_xml(href: str) -> bytes:
        """Fetch one XML asset with bounded retries for transient HTTP errors."""
        response = requests.get(href, timeout=(15, 90))
        response.raise_for_status()
        return response.content

    def download_metadata_for_item(
        self, item, output_dir: str | Path, *, overwrite: bool = False
    ) -> dict[str, Path]:
        """Download only the original product and tile XML assets for one item.

        Files are stored in ``<scene_dir>/metadata/``. Existing valid files are
        reused; invalid or missing files are downloaded again. No raster asset
        is accessed by this method.
        """
        try:
            import planetary_computer
            signed_item = planetary_computer.sign(item)
        except Exception as exc:
            raise AuthenticationError(
                f"MPC authentication failed for Sentinel-2 item {item.id}: {exc}"
            ) from exc

        required = {
            "product-metadata": "MTD_MSIL2A.xml",
            "granule-metadata": "MTD_TL.xml",
        }
        missing = [key for key in required if key not in signed_item.assets]
        if missing:
            raise DownloadError(
                f"Sentinel-2 item {item.id} is missing metadata assets {missing}; "
                f"available assets: {list(signed_item.assets)}"
            )

        metadata_dir = Path(output_dir) / "metadata"
        metadata_dir.mkdir(parents=True, exist_ok=True)
        files: dict[str, Path] = {}
        for asset_key, filename in required.items():
            destination = metadata_dir / filename
            if destination.is_file() and not overwrite:
                try:
                    self._validate_sentinel2_xml(destination.read_bytes(), asset_key)
                    files[asset_key] = destination
                    continue
                except (OSError, DownloadError):
                    logger.warning("Replacing invalid Sentinel-2 metadata file %s", destination)

            try:
                content = self._request_sentinel2_metadata_xml(
                    signed_item.assets[asset_key].href
                )
            except requests.RequestException as exc:
                raise DownloadError(
                    f"Failed to download Sentinel-2 {asset_key} for {item.id}: {exc}"
                ) from exc
            self._validate_sentinel2_xml(content, asset_key)
            temporary = destination.with_name(destination.name + ".part")
            try:
                temporary.write_bytes(content)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            files[asset_key] = destination
            logger.info("Downloaded Sentinel-2 %s -> %s", asset_key, destination)
        return files

    def download_metadata_for_scenes(
        self, roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
        output_dir: str | Path, *, selected_ids: list[str] | None = None,
        max_cloud_cover: float | None = None, overwrite: bool = False
    ) -> list[dict[str, Any]]:
        """Search scenes and backfill XML metadata without downloading imagery.

        ``selected_ids`` is useful for metadata-only backfills of an existing
        scene collection. Any failed scene raises DownloadError after attempts
        so callers cannot mistake a partial batch for a complete one.
        """
        geometry = self._normalize_geometry(roi_geometry)
        bbox = list(geometry.bounds)
        start_date, end_date = self._normalize_dates(date_range)
        previous_limit = self.max_cloud_cover
        if max_cloud_cover is not None:
            if not 0 <= float(max_cloud_cover) <= 100:
                raise ValueError("max_cloud_cover must be between 0 and 100")
            self.max_cloud_cover = float(max_cloud_cover)
        try:
            items = self._search_scenes_by_bbox(bbox, start_date, end_date, min_cloud_cover=0.0)
        finally:
            self.max_cloud_cover = previous_limit

        if selected_ids is not None:
            wanted = {str(value) for value in selected_ids}
            items = [item for item in items if str(item.id) in wanted]
            found = {str(item.id) for item in items}
            missing = sorted(wanted - found)
            if missing:
                raise NoSceneFoundError(
                    f"{len(missing)} selected item(s) were not found: {missing[:10]}"
                )

        root = Path(output_dir)
        root.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        failures: list[str] = []
        for item in sorted(
            items, key=lambda value: value.datetime.isoformat() if value.datetime else ""
        ):
            if max_cloud_cover is not None:
                cloud = item.properties.get("eo:cloud_cover", item.properties.get("cloud_cover", 100.0))
                if cloud is not None and float(cloud) > float(max_cloud_cover):
                    continue
            date = item.datetime.strftime("%Y%m%d") if item.datetime else "unknown"
            tile = item.properties.get("mgrs:grid_code")
            if not tile:
                tile = next(
                    (part[1:] for part in str(item.id).split("_")
                     if part.startswith("T") and len(part) == 6),
                    None,
                )
            candidates = sorted(
                path for path in root.glob(f"sentinel_{date}*") if path.is_dir()
            )
            matching = [path for path in candidates if tile and tile in path.name]
            if len(matching) == 1:
                scene_dir = matching[0]
            elif len(candidates) == 1 and (
                not tile
                or candidates[0].name == f"sentinel_{date}"
                or tile in candidates[0].name
            ):
                # Reuse an existing date-only or matching tile folder when unambiguous.
                scene_dir = candidates[0]
            else:
                scene_dir = root / f"sentinel_{date}_{tile or item.id}"
            try:
                files = self.download_metadata_for_item(item, scene_dir, overwrite=overwrite)
            except (DownloadError, AuthenticationError) as exc:
                failures.append(f"{item.id}: {exc}")
                logger.error("Sentinel-2 metadata download failed: %s", failures[-1])
                continue
            results.append({
                "scene_id": item.id,
                "date": item.datetime.strftime("%Y-%m-%d") if item.datetime else "",
                "directory": str(scene_dir), "metadata_files": files,
            })
        if failures:
            raise DownloadError(
                f"Metadata download failed for {len(failures)} of {len(items)} scene(s): "
                + "; ".join(failures[:5])
            )
        if not results:
            raise NoSceneFoundError("No matching Sentinel-2 scenes were found")
        return results
    def _create_mtl_metadata(self, item, output_dir: Path) -> Path:
        """Create an MTL.json from Sentinel-2 STAC properties."""
        scene_id = item.id
        scene_date = item.properties["datetime"][:10]
        cloud_cover = item.properties.get('eo:cloud_cover', item.properties.get('cloud_cover', 0.0))
        platform = item.properties.get('platform', 'sentinel-2')
        sensor = item.properties.get('instruments', ['MSI'])[0] if item.properties.get('instruments') else 'MSI'
        sun_elev = item.properties.get("view:sun_elevation")
        sun_az = item.properties.get("view:sun_azimuth")
        # Sentinel-2 STAC items carry scene-mean angles under s2:* instead of
        # the Landsat view:* keys; derive elevation from the mean zenith.
        if sun_elev is None:
            mean_zenith = item.properties.get("s2:mean_solar_zenith")
            if mean_zenith is not None:
                sun_elev = 90.0 - float(mean_zenith)
        if sun_az is None:
            sun_az = item.properties.get("s2:mean_solar_azimuth")

        mtl_data = {
            "item_id": scene_id,
            "datetime": scene_date,
            "platform": platform,
            "sensor": sensor,
            "processing_level": "L2A",
            "spacecraft": item.properties.get("constellation", "sentinel-2"),
            "cloud_cover": cloud_cover,
            "view:sun_elevation": sun_elev,
            "view:sun_azimuth": sun_az,
            "ggop:mgrs_grid": item.properties.get('mgrs:grid_code'),
            "geometry": item.geometry,
            "bbox": item.bbox,
            "collection": item.collection_id,
            "properties": item.properties,
            "assets": list(item.assets.keys()),
        }
        mtl_data["METADATA"] = {
            "PRODUCT_METADATA": {
                "PRODUCT_ID": scene_id,
                "ACQUISITION_DATE": scene_date,
                "CLOUD_COVER": cloud_cover,
                "PLATFORM": platform,
                "SENSOR": sensor,
                "PROCESSING_LEVEL": "L2A",
            },
            "SUN_PARAMETERS": {
                "SUN_ELEVATION": sun_elev,
                "SUN_AZIMUTH": sun_az,
            },
        }
        mtl_path = output_dir / "MTL.json"
        with open(mtl_path, 'w') as f:
            json.dump(mtl_data, f, indent=2, default=str)
        logger.info(f"Created Sentinel-2 MTL.json at {mtl_path}")
        return mtl_path

    def fetch_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
        output_dir: str,
        min_cloud_cover: float = 0.0,
        resolution: float = 10.0,
        sort_by: str = "date",
        min_coverage_ratio: float = 0.55,
        selected_ids: list[str] | None = None,
        output_format: str | None = None,
        compression_profile: str | None = None,
        zarr_format: int | None = None,
        zarr_layout: str | None = None,
    ) -> list[dict]:
        """Fetch and download Sentinel-2 scenes from Planetary Computer.

        This overrides the parent's :meth:`fetch_scenes` to use Sentinel-2
        asset keys (B02, B03, …), write MTL.json with Sentinel-2 metadata,
        and name scene directories ``sentinel_<date>``.

        Args:
            roi_geometry: GeoJSON dict or shapely geometry.
            date_range: (start, end) tuple.
            output_dir: Directory for scene sub-directories.
            min_cloud_cover: Minimum cloud cover filter.
            resolution: Output spatial resolution (m).
            sort_by: ``'date'`` or ``'cloud_cover'``.
            min_coverage_ratio: Minimum valid-pixel coverage.

        Returns:
            List of scene metadata dicts.
        """
        settings = self._settings(output_format, compression_profile, zarr_format, zarr_layout)

        roi_geometry = self._normalize_geometry(roi_geometry)
        roi_bbox = list(roi_geometry.bounds)
        start_date, end_date = self._normalize_dates(date_range)

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        # Search using bbox (inherited method uses self.collection)
        items = self._search_scenes_by_bbox(roi_bbox, start_date, end_date, min_cloud_cover)
        full_coverage_items = self._filter_full_coverage(roi_bbox, items)

        if not full_coverage_items:
            raise NoSceneFoundError("No Sentinel-2 scenes found with full ROI coverage")

        if sort_by == "cloud_cover":
            full_coverage_items.sort(key=lambda it: it.properties.get("eo:cloud_cover", it.properties.get("cloud_cover", 100.0)))
        else:
            full_coverage_items.sort(key=lambda it: it.datetime)

        logger.info(f"Found {len(full_coverage_items)} qualifying Sentinel-2 scenes")

        if selected_ids is not None:
            wanted = {str(sid) for sid in selected_ids}
            full_coverage_items = [item for item in full_coverage_items if str(item.id) in wanted]
            if not full_coverage_items:
                logger.info("None of the selected scenes matched the catalog; nothing to download")
                return []

        results: list[dict] = []
        for item in full_coverage_items:
            scene_date = item.datetime.strftime("%Y%m%d") if item.datetime else "unknown"
            scene_dir = output_path / f"sentinel_{scene_date}"
            scene_dir.mkdir(parents=True, exist_ok=True)

            try:
                downloaded_files = self.download_and_clip_bands(
                    item, roi_bbox, scene_dir, resolution, min_coverage_ratio,
                    settings=settings,
                )
            except DownloadError as e:
                logger.warning(f"Skipping scene {item.id}: {e}")
                continue

            mtl_path = self._create_mtl_metadata(item, scene_dir)

            results.append({
                "scene_id": item.id,
                "date": item.datetime.strftime("%Y-%m-%d") if item.datetime else scene_date,
                "cloud_cover": item.properties.get("eo:cloud_cover", item.properties.get("cloud_cover", 0.0)),
                "directory": str(scene_dir),
                "bands_downloaded": len(downloaded_files),
                "mtl_file": str(mtl_path),
                "band_files": downloaded_files,
            })

        if not results:
            raise NoSceneFoundError(
                f"No Sentinel-2 scenes with sufficient coverage. "
                f"Tried {len(full_coverage_items)} scene(s)."
            )
        self._write_roi_sidecar(output_path, roi_geometry)
        return results


# ---------------------------------------------------------------------------
# HLS v2.0 (L30 / S30)
# ---------------------------------------------------------------------------


class HLSPlanetaryComputerFetcher(PlanetaryComputerLandsatFetcher):
    """Fetch HLS v2.0 L30/S30 scenes from Planetary Computer.

    Unlike the Landsat/Sentinel fetchers, HLS scene selection is based on the
    cloud fraction measured **inside the ROI** on the clipped Fmask, not on the
    STAC ``eo:cloud_cover`` of the whole tile.  The Fmask is therefore fetched
    and clipped first; reflectance bands are only downloaded for scenes that
    pass ``max_roi_cloud_cover``.

    ``mask_clouds`` is opt-in: by default reflectance is written unchanged
    (rescaled floats, no introduced NaN) and the Fmask bit field is preserved.
    """

    def __init__(
        self,
        product: str = "L30",
        bands: list[str] | None = None,
        max_cloud_cover: float = 70.0,
        source_crs: str = "EPSG:4326",
        max_roi_cloud_cover: float = 0.30,
        cache_dir: str | None = None,
        use_cache: bool = True,
    ) -> None:
        product = str(product).upper()
        if product not in ("L30", "S30"):
            raise ValueError(f"Unknown HLS product: {product}. Expected 'L30' or 'S30'")
        if not 0.0 <= float(max_roi_cloud_cover) <= 1.0:
            raise ValueError("max_roi_cloud_cover must be a fraction in [0, 1]")

        self.product = product
        self.collection = f"hls2-{product.lower()}"
        self.BAND_MAPPING = dict(
            HLS_L30_BAND_MAPPING if product == "L30" else HLS_S30_BAND_MAPPING
        )
        self.max_roi_cloud_cover = float(max_roi_cloud_cover)
        default_bands = (
            HLS_REQUIRED_BANDS.copy() if product == "L30" else HLS_S30_REQUIRED_BANDS.copy()
        )
        super().__init__(
            collection=self.collection,
            bands=bands or default_bands,
            max_cloud_cover=max_cloud_cover,
            source_crs=source_crs,
            cache_dir=cache_dir,
            use_cache=use_cache,
        )

    # -- signing / windowed COG access ----------------------------------
    def _sign_item(self, item):
        """Sign a STAC item once so Fmask and reflectance share the same hrefs."""
        try:
            import planetary_computer

            return planetary_computer.sign(item)
        except Exception as e:
            raise AuthenticationError(
                f"MPC authentication failed for item {getattr(item, 'id', '?')}: {e}"
            ) from e

    def _windowed_read(
        self,
        signed_item,
        asset_key: str,
        bbox: list[float],
        out_epsg: int,
        *,
        is_fmask: bool,
    ) -> tuple[np.ndarray, object, str, float | None]:
        """Read the ROI window of one COG and reproject to the output grid.

        Fmask is a categorical bit field and is *always* resampled with
        ``nearest``; reflectance uses bilinear only when a CRS change is
        genuinely required.
        """
        from rasterio.windows import from_bounds

        asset_href = signed_item.assets[asset_key].href
        with rasterio.open(asset_href) as src:
            src_crs = src.crs
            src_transform = src.transform
            nodata = src.nodata
            roi_bounds = _bbox_to_utm_bounds(bbox, out_epsg)

            window = from_bounds(
                roi_bounds[0], roi_bounds[1], roi_bounds[2], roi_bounds[3], src_transform
            )
            data = src.read(1, window=window)
            out_transform = src.window_transform(window)

        if data.size == 0:
            raise DownloadError(
                f"Asset {asset_key} of {signed_item.id} has no pixels inside the ROI"
            )

        out_crs = f"EPSG:{out_epsg}"
        if str(src_crs) != out_crs:
            from rasterio.warp import (
                Resampling,
                calculate_default_transform,
                reproject,
            )

            dst_transform, dst_width, dst_height = calculate_default_transform(
                src_crs,
                out_crs,
                data.shape[1],
                data.shape[0],
                roi_bounds[0],
                roi_bounds[1],
                roi_bounds[2],
                roi_bounds[3],
            )
            dst_data = np.zeros((dst_height, dst_width), dtype=data.dtype)
            resampling = Resampling.nearest if is_fmask else Resampling.bilinear
            reproject(
                source=data,
                destination=dst_data,
                src_transform=out_transform,
                src_crs=src_crs,
                dst_transform=dst_transform,
                dst_crs=out_crs,
                src_nodata=nodata,
                dst_nodata=nodata,
                resampling=resampling,
            )
            data, out_transform = dst_data, dst_transform

        return data, out_transform, out_crs, nodata

    def _download_fmask(
        self,
        signed_item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 30.0,
        out_epsg: int | None = None,
        settings: CompressionSettings | None = None,
    ) -> tuple[Path, np.ndarray, dict]:
        """Fetch and clip Fmask first; write it with source dtype/nodata intact."""
        settings = settings or CompressionSettings()
        out_epsg = out_epsg or self._get_utm_epsg(bbox)
        asset_key = self.BAND_MAPPING["fmask"]
        if asset_key not in signed_item.assets:
            raise DownloadError(
                f"HLS item {signed_item.id} has no {asset_key} asset; "
                "ROI cloud cover cannot be measured"
            )

        data, transform, crs, _nodata = self._windowed_read(
            signed_item, asset_key, bbox, out_epsg, is_fmask=True
        )
        data = data.astype(np.uint8, copy=False)

        out_path = output_dir / "fmask.tif"
        if settings.output_format == "zarr":
            # Fmask is still written as a GeoTIFF for ROI cloud checks; the
            # Zarr store is assembled from all bands later in download_and_clip_bands.
            pass
        create_geotiff(
            out_path, data, crs=crs, transform=transform,
            nodata=HLS_FMASK_NODATA, settings=settings,
        )

        return out_path, data, {
            "crs": crs,
            "transform": transform,
            "nodata": HLS_FMASK_NODATA,
        }

    # -- band writing ----------------------------------------------------
    def download_and_clip_bands(
        self,
        item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 30.0,
        min_coverage_ratio: float = 0.55,
        *,
        signed_item=None,
        fmask_data: np.ndarray | None = None,
        fmask_grid: dict | None = None,
        mask_clouds: bool = False,
        settings: CompressionSettings | None = None,
    ) -> dict[str, Path]:
        """Write ROI-clipped HLS bands; mask reflectance only if requested.

        ``fmask_data``/``fmask_grid`` are the values cached by the ROI cloud
        pre-check so masking uses exactly the mask that gated the scene.
        """
        settings = settings or CompressionSettings()
        signed_item = signed_item if signed_item is not None else self._sign_item(item)
        out_epsg = self._get_utm_epsg(bbox)

        if fmask_data is None:
            fmask_path, fmask_data, fmask_grid = self._download_fmask(
                signed_item, bbox, output_dir, resolution, out_epsg, settings=settings
            )
        else:
            fmask_path = output_dir / "fmask.tif"

        clear = None
        if mask_clouds:
            from ..preprocess.cloud_mask import HlsFmaskMasker

            clear = np.asarray(HlsFmaskMasker().create_mask(fmask_data))

        arrays: dict[str, np.ndarray] = {"fmask": fmask_data}
        grid: dict[str, Any] = {
            "crs": fmask_grid["crs"] if fmask_grid else None,
            "transform": fmask_grid["transform"] if fmask_grid else None,
            "nodata": {"fmask": HLS_FMASK_NODATA},
        }
        downloaded_files: dict[str, Path] = {}
        if settings.output_format != "zarr":
            downloaded_files["fmask"] = fmask_path
        red_data: np.ndarray | None = None
        red_nodata: float | None = np.nan

        for band in self.bands:
            if band == "fmask":
                continue
            asset_key = self.BAND_MAPPING[band]
            if asset_key not in signed_item.assets:
                logger.warning(
                    "HLS item %s has no %s asset; skipping band %s",
                    signed_item.id, asset_key, band,
                )
                continue

            data, transform, crs, nodata = self._windowed_read(
                signed_item, asset_key, bbox, out_epsg, is_fmask=False
            )
            if fmask_grid is not None and (
                str(crs) != str(fmask_grid["crs"])
                or tuple(transform) != tuple(fmask_grid["transform"])
            ):
                raise DownloadError(
                    f"Fmask/reflectance grid mismatch for {signed_item.id} on {asset_key}"
                )
            if clear is not None and data.shape != clear.shape:
                raise DownloadError(
                    f"HLS Fmask/reflectance grid mismatch for {signed_item.id}: "
                    f"{clear.shape} vs {data.shape}"
                )

            # Convert nodata to NaN *before* scaling, then apply the HLS scale.
            data = data.astype(np.float32)
            source_nodata = HLS_NODATA if nodata is None else nodata
            data[data == source_nodata] = np.nan
            data *= HLS_SR_SCALE
            if clear is not None:
                data[~clear] = np.nan

            grid["crs"] = crs
            grid["transform"] = transform
            grid["nodata"][band] = np.nan
            if settings.output_format == "zarr":
                arrays[band] = data
            else:
                out_path = create_geotiff(
                    output_dir / f"{band}.tif", data,
                    crs=crs, transform=transform, nodata=np.nan, settings=settings,
                )
                downloaded_files[band] = out_path
            if band == "red":
                red_data, red_nodata = data, np.nan

        if len(arrays if settings.output_format == "zarr" else downloaded_files) <= 1:
            raise DownloadError(f"No HLS reflectance bands could be downloaded for {item.id}")

        return self._finish_bands(
            output_dir, downloaded_files, settings=settings, item_id=item.id,
            min_coverage_ratio=min_coverage_ratio, red_data=red_data,
            red_nodata=red_nodata, arrays=arrays, grid=grid,
        )

    # -- metadata --------------------------------------------------------
    @staticmethod
    def _tile_from_item(item) -> str | None:
        """MGRS tile from STAC properties or the HLS product ID.

        MPC's `hls2-*` items do not publish ``hls:mgrs_tile``; the tile is the
        ``T39RTQ`` segment of e.g. ``HLS.L30.T39RTQ.2024177T071431.v2.0``.
        """
        props = item.properties
        for key in ("hls:mgrs_tile", "mgrs:grid_code", "grid:code", "hls:tile"):
            if props.get(key):
                return str(props[key])
        for segment in str(item.id).split("."):
            if segment.startswith("T") and len(segment) == 6 and segment[1:].isalnum():
                return segment[1:]
        return None

    @staticmethod
    def _epsg_from_item(item) -> int | None:
        """EPSG from ``proj:epsg`` or the ``proj:code`` string used by MPC."""
        props = item.properties
        if props.get("proj:epsg") is not None:
            return int(props["proj:epsg"])
        code = props.get("proj:code")
        if code:
            text = str(code).upper().replace("EPSG:", "").strip()
            if text.isdigit():
                return int(text)
        return None

    def _create_mtl_metadata(
        self,
        item,
        output_dir: Path,
        *,
        mask_clouds: bool = False,
        roi_cloud_cover: float | None = None,
        cloud_masker: str | None = None,
    ) -> Path:
        """Write an MTL.json with HLS provenance and ROI cloud information."""
        from ..preprocess.cloud_mask import HlsFmaskMasker

        scene_id = item.id
        scene_date = item.properties["datetime"][:10]
        cloud_cover = item.properties.get("eo:cloud_cover", item.properties.get("cloud_cover", 0.0))
        props = item.properties
        tile = self._tile_from_item(item)
        epsg = self._epsg_from_item(item)
        sun_elevation = props.get("view:sun_elevation")
        if sun_elevation is None and props.get("view:sun_zenith") is not None:
            sun_elevation = 90.0 - float(props["view:sun_zenith"])
        sun_azimuth = props.get("view:sun_azimuth")

        mtl_data = {
            "item_id": scene_id,
            "datetime": scene_date,
            "platform": props.get("platform", f"hls-{self.product.lower()}"),
            "product": self.product,
            "tile": tile,
            "proj:epsg": epsg,
            "cloud_cover": cloud_cover,
            "path": None,
            "row": None,
            "sun_elevation": sun_elevation,
            "sun_azimuth": sun_azimuth,
            "mask_clouds": bool(mask_clouds),
            "cloud_masker": cloud_masker or HlsFmaskMasker.MASKER_VERSION,
            "roi_cloud_cover": roi_cloud_cover,
            "sr_scale": HLS_SR_SCALE,
            "fmask_nodata": HLS_FMASK_NODATA,
            "geometry": item.geometry,
            "bbox": item.bbox,
            "collection": item.collection_id,
            "properties": props,
            "assets": list(item.assets.keys()),
        }
        mtl_data["METADATA"] = {
            "PRODUCT_METADATA": {
                "PRODUCT_ID": scene_id,
                "ACQUISITION_DATE": scene_date,
                "PRODUCT": self.product,
                "MGRS_TILE": tile,
                "WRS Path": "N/A (HLS uses MGRS tiles, not WRS-2)",
                "WRS Row": "N/A (HLS uses MGRS tiles, not WRS-2)",
                "CLOUD_COVER": cloud_cover,
                "ROI_CLOUD_COVER": roi_cloud_cover,
            },
            "SUN_PARAMETERS": {
                "SUN_ELEVATION": sun_elevation,
                "SUN_AZIMUTH": sun_azimuth,
            },
            "PROCESSING": {
                "MASK_CLOUDS": bool(mask_clouds),
                "CLOUD_MASKER": cloud_masker or HlsFmaskMasker.MASKER_VERSION,
                "SR_SCALE": HLS_SR_SCALE,
            },
        }

        mtl_path = output_dir / "MTL.json"
        with open(mtl_path, "w") as f:
            json.dump(mtl_data, f, indent=2, default=str)
        logger.info("Created HLS MTL.json at %s", mtl_path)
        return mtl_path

    # -- scene loop ------------------------------------------------------
    @staticmethod
    def _cleanup_scene_dir(scene_dir: Path) -> None:
        """Remove a rejected/partially downloaded scene directory."""
        try:
            for file in scene_dir.iterdir():
                if file.is_file():
                    file.unlink()
            scene_dir.rmdir()
        except OSError as exc:  # pragma: no cover - best effort cleanup
            logger.debug("Could not remove scene dir %s: %s", scene_dir, exc)

    def _reusable_scene(self, scene_dir: Path, mask_clouds: bool):
        """Only reuse a cached scene when its masking provenance matches."""
        existing = self._find_existing_scene(scene_dir)
        if existing is None:
            return None
        try:
            with open(existing[1]) as f:
                recorded = bool(json.load(f).get("mask_clouds", False))
        except (OSError, ValueError):
            return None
        if recorded != bool(mask_clouds):
            return None
        return existing

    def fetch_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
        output_dir: str,
        min_cloud_cover: float = 0.0,
        resolution: float = 30.0,
        sort_by: str = "date",
        min_coverage_ratio: float = 0.55,
        selected_ids: list[str] | None = None,
        mask_clouds: bool = False,
        max_roi_cloud_cover: float | None = None,
        output_format: str | None = None,
        compression_profile: str | None = None,
        zarr_format: int | None = None,
        zarr_layout: str | None = None,
    ) -> list[dict]:
        """Download HLS scenes whose *ROI* cloud cover is below the limit.

        Scene-level ``eo:cloud_cover`` is only a coarse catalog filter.  Each
        candidate's Fmask is clipped to the ROI first; scenes above the ROI
        threshold are logged, their partial directory removed, and the next
        candidate is tried.
        """
        from ..preprocess.cloud_mask import HlsFmaskMasker

        threshold = (
            self.max_roi_cloud_cover
            if max_roi_cloud_cover is None
            else float(max_roi_cloud_cover)
        )
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("max_roi_cloud_cover must be a fraction in [0, 1]")

        settings = self._settings(output_format, compression_profile, zarr_format, zarr_layout)

        roi_geometry = self._normalize_geometry(roi_geometry)
        roi_bbox = list(roi_geometry.bounds)
        start_date, end_date = self._normalize_dates(date_range)

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        items = self._search_scenes_by_bbox(roi_bbox, start_date, end_date, min_cloud_cover)
        candidates = self._filter_full_coverage(roi_bbox, items)
        if not candidates:
            raise NoSceneFoundError("No HLS scenes found with full ROI coverage")

        if sort_by == "cloud_cover":
            candidates.sort(
                key=lambda it: it.properties.get(
                    "eo:cloud_cover", it.properties.get("cloud_cover", 100.0)
                )
            )
        else:
            candidates.sort(key=lambda it: it.datetime)

        if selected_ids is not None:
            wanted = {str(sid) for sid in selected_ids}
            candidates = [item for item in candidates if str(item.id) in wanted]
            if not candidates:
                logger.info("None of the selected HLS scenes matched the catalog")
                return []

        masker = HlsFmaskMasker()
        results: list[dict] = []
        for item in candidates:
            scene_date = item.properties["datetime"][:10]
            tile = self._tile_from_item(item) or "unknown"
            scene_dir = output_path / f"hls{self.product.lower()}_{scene_date}_{tile}"

            existing = self._reusable_scene(scene_dir, mask_clouds)
            if existing is not None:
                downloaded_files, mtl_path = existing
                logger.info("HLS scene %s already downloaded, skipping: %s", item.id, scene_dir)
                roi_cover = None
                try:
                    with open(mtl_path) as f:
                        roi_cover = json.load(f).get("roi_cloud_cover")
                except (OSError, ValueError):  # pragma: no cover - legacy metadata
                    pass
                results.append({
                    "scene_id": item.id,
                    "date": scene_date,
                    "cloud_cover": item.properties.get(
                        "eo:cloud_cover", item.properties.get("cloud_cover", 0.0)
                    ),
                    "product": self.product,
                    "tile": tile,
                    "path": None,
                    "row": None,
                    "roi_cloud_cover": roi_cover,
                    "mask_clouds": bool(mask_clouds),
                    "directory": str(scene_dir),
                    "bands_downloaded": len(downloaded_files),
                    "mtl_file": str(mtl_path),
                    "band_files": downloaded_files,
                })
                continue

            scene_dir.mkdir(parents=True, exist_ok=True)
            try:
                signed_item = self._sign_item(item)
                # Fmask first: no reflectance band is fetched until the ROI
                # cloud fraction is known.
                _fmask_path, fmask_data, fmask_grid = self._download_fmask(
                    signed_item, roi_bbox, scene_dir, resolution, settings=settings
                )
                roi_fraction = masker.roi_cloud_fraction(fmask_data)
                if roi_fraction > threshold:
                    logger.warning(
                        "Skipping HLS scene %s: ROI cloud cover %.1f%% > %.1f%% "
                        "(STAC eo:cloud_cover was %s%%)",
                        item.id,
                        roi_fraction * 100,
                        threshold * 100,
                        item.properties.get("eo:cloud_cover", "n/a"),
                    )
                    self._cleanup_scene_dir(scene_dir)
                    continue

                logger.info(
                    "HLS scene %s ROI cloud cover %.1f%% <= %.1f%% — downloading bands",
                    item.id, roi_fraction * 100, threshold * 100,
                )
                downloaded_files = self.download_and_clip_bands(
                    item,
                    roi_bbox,
                    scene_dir,
                    resolution,
                    min_coverage_ratio,
                    signed_item=signed_item,
                    fmask_data=fmask_data,
                    fmask_grid=fmask_grid,
                    mask_clouds=mask_clouds,
                    settings=settings,
                )
            except DownloadError as e:
                logger.warning("Skipping HLS scene %s: %s", item.id, e)
                self._cleanup_scene_dir(scene_dir)
                continue

            mtl_path = self._create_mtl_metadata(
                item,
                scene_dir,
                mask_clouds=mask_clouds,
                roi_cloud_cover=roi_fraction,
                cloud_masker=masker.MASKER_VERSION,
            )
            results.append({
                "scene_id": item.id,
                "date": scene_date,
                "cloud_cover": item.properties.get(
                    "eo:cloud_cover", item.properties.get("cloud_cover", 0.0)
                ),
                "product": self.product,
                "tile": tile,
                "path": None,
                "row": None,
                "roi_cloud_cover": roi_fraction,
                "mask_clouds": bool(mask_clouds),
                "directory": str(scene_dir),
                "bands_downloaded": len(downloaded_files),
                "mtl_file": str(mtl_path),
                "band_files": downloaded_files,
            })

        if not results:
            raise NoSceneFoundError(
                f"No HLS scenes with ROI cloud cover <= {threshold:.0%}. "
                f"Tried {len(candidates)} candidate(s) with max_roi_cloud_cover={threshold:.2f}"
            )
        self._write_roi_sidecar(output_path, roi_geometry)
        return results


class HLSL30Fetcher(HLSPlanetaryComputerFetcher):
    """HLS Landsat-30m fetcher (collection ``hls2-l30``)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(product="L30", **kwargs)


class HLSS30Fetcher(HLSPlanetaryComputerFetcher):
    """HLS Sentinel-30m fetcher (collection ``hls2-s30``)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(product="S30", **kwargs)


# ---------------------------------------------------------------------------
# Sentinel-1
# ---------------------------------------------------------------------------

#: Sentinel-1 GRD polarisations, expressed as their STAC asset keys.
SENTINEL1_POLARIZATIONS: tuple[str, ...] = ("vv", "vh", "hh", "hv")

#: Zero is the GRD nodata marker in the Planetary Computer COGs.
SENTINEL1_NODATA: float = 0.0

#: The sentinel-1-rtc measurement rasters are float32 gamma-0 with -32768
#: as the provider's nodata marker (see the ``raster:bands`` asset field).
SENTINEL1_RTC_NODATA: float = -32768.0


def _configure_gdal_http():
    """Return GDAL with the options that make signed ``/vsicurl/`` URLs work.

    Without ``GDAL_DISABLE_READDIR_ON_OPEN`` GDAL tries to list the blob
    container over HTTP before opening the object, which stalls on the
    Planetary Computer endpoints.  ``CPL_VSIL_CURL_ALLOWED_EXTENSIONS`` keeps
    it from probing the sibling assets.
    """
    try:
        from osgeo import gdal
    except ImportError as exc:
        raise DownloadError(
            "Sentinel-1 clipping needs the GDAL Python bindings. "
            "Install them with: conda install -c conda-forge gdal"
        ) from exc

    for key, value in {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff",
        "CPL_VSIL_CURL_USE_HEAD": "NO",
        "GDAL_HTTP_TIMEOUT": "60",
        "GDAL_HTTP_CONNECTTIMEOUT": "20",
    }.items():
        gdal.SetConfigOption(key, value)
    # Raise instead of returning None, so a failed warp is reported as a
    # Python exception rather than silently producing nothing.
    gdal.UseExceptions()
    return gdal


class Sentinel1PlanetaryComputerFetcher(PlanetaryComputerLandsatFetcher):
    """Fetcher for Sentinel-1 GRD scenes from the Planetary Computer.

    Three properties of ``sentinel-1-grd`` force a different implementation
    from the optical fetchers:

    * **No cloud cover.** GRD items have no ``eo:cloud_cover``, so the cloud
      filter inherited from the parent is a no-op and the results report
      ``None`` rather than a fabricated 0 %.
    * **No georeferencing in the COG.** The measurement GeoTIFFs are written
      with an identity transform and no CRS; they carry a grid of ground
      control points instead.  Clipping therefore goes through GDAL, which
      warps that GCP grid with a thin-plate spline.  A global affine fit of the
      GCPs is *not* good enough — the ground-range grid is curved and an affine
      fit leaves roughly 2 km of error at the scene edges.
    * **Polarisations, not spectral bands.** The usable assets are ``vv`` /
      ``vh`` (or ``hh`` / ``hv`` depending on the acquisition mode).

    Args:
        collection: STAC collection id.
        bands: Polarisation asset keys to download.  Defaults to whatever the
            scene offers from :attr:`DEFAULT_POLARIZATIONS`.
        max_cloud_cover: Accepted for interface compatibility only; ignored.
        source_crs: CRS of the input ROI geometry.
        instrument_mode: Optional acquisition-mode filter (e.g. ``"IW"``).
        orbit_direction: Optional ``"ascending"`` / ``"descending"`` filter.
        resolution: Output pixel size in metres.
    """

    BAND_MAPPING = {pol: pol for pol in SENTINEL1_POLARIZATIONS}

    #: Preferred polarisations for an interferometric wide-swath scene.
    DEFAULT_POLARIZATIONS: tuple[str, ...] = ("vv", "vh")

    def __init__(
        self,
        collection: str = "sentinel-1-grd",
        bands: list[str] | None = None,
        max_cloud_cover: float = 70.0,
        source_crs: str = "EPSG:4326",
        instrument_mode: str | None = None,
        orbit_direction: str | None = None,
        resolution: float = 10.0,
    ) -> None:
        self.instrument_mode = instrument_mode or None
        self.orbit_direction = orbit_direction or None
        self.resolution = float(resolution)
        super().__init__(
            collection=collection,
            bands=list(bands) if bands else list(self.DEFAULT_POLARIZATIONS),
            max_cloud_cover=max_cloud_cover,
            source_crs=source_crs,
        )

    # -- search --------------------------------------------------------
    def search_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
    ) -> list[dict]:
        """Search GRD scenes, skipping the cloud filter and adding SAR fields.

        Returns:
            One dict per item with ``id``, ``datetime``, ``cloud_cover`` (always
            ``None``), ``platform``, ``bbox``, ``geometry`` and the SAR
            descriptors ``polarizations``, ``instrument_mode``, ``orbit_state``
            and ``relative_orbit``.
        """
        roi_geometry = self._normalize_geometry(roi_geometry)
        start_date, end_date = self._normalize_dates(date_range)
        search_params = {
            "collections": [self.collection],
            "bbox": list(roi_geometry.bounds),
            "datetime": f"{start_date.isoformat()}/{end_date.isoformat()}",
            "limit": 100,
        }
        try:
            items = list(self.client.search(**search_params).items())
        except Exception as exc:
            logger.error(f"STAC search failed: {exc}")
            raise AuthenticationError(f"STAC search failed: {exc}") from exc

        results = []
        for item in items:
            props = item.properties
            mode = props.get("sar:instrument_mode")
            orbit = props.get("sat:orbit_state")
            if self.instrument_mode and mode != self.instrument_mode:
                continue
            if self.orbit_direction and orbit != self.orbit_direction:
                continue
            results.append(
                {
                    "id": item.id,
                    "datetime": item.datetime,
                    # Sentinel-1 has no cloud-cover property at all.
                    "cloud_cover": None,
                    "platform": props.get("platform")
                    or props.get("constellation", "sentinel-1"),
                    "bbox": item.bbox,
                    "geometry": item.geometry,
                    "polarizations": [
                        str(pol).lower() for pol in props.get("sar:polarizations", [])
                    ],
                    "instrument_mode": mode,
                    "orbit_state": orbit,
                    "relative_orbit": props.get("sat:relative_orbit"),
                }
            )
        return results

    # -- download ------------------------------------------------------
    def download_and_clip_bands(
        self,
        item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 10.0,
        min_coverage_ratio: float = 0.55,
        settings: CompressionSettings | None = None,
    ) -> dict[str, Path]:
        """Warp each polarisation to UTM, clipped to ``bbox``.

        Writes ``<polarisation>.tif`` (for example ``vv.tif``) so the scene
        folder reads the same way as an optical one.
        """
        settings = settings or CompressionSettings()
        gdal = _configure_gdal_http()

        try:
            import planetary_computer

            signed_item = planetary_computer.sign(item)
        except Exception as exc:
            raise AuthenticationError(
                f"MPC authentication failed for item {item.id}: {exc}"
            ) from exc

        asset_keys = [pol for pol in self.bands if pol in signed_item.assets]
        if not asset_keys:
            raise DownloadError(
                f"No required bands found in Sentinel-1 item {item.id}. "
                f"Available assets: {list(signed_item.assets.keys())}"
            )

        utm_epsg = self._get_utm_epsg(bbox)
        out_crs = f"EPSG:{utm_epsg}"
        utm_bounds = _bbox_to_utm_bounds(bbox, utm_epsg)

        size = float(resolution or self.resolution)
        downloaded: dict[str, Path] = {}
        for asset_key in asset_keys:
            out_path = output_dir / f"{asset_key}.tif"
            try:
                logger.info(
                    f"Downloading Sentinel-1 {asset_key} from "
                    f"{signed_item.assets[asset_key].href[:80]}..."
                )
                gdal.Warp(
                    str(out_path),
                    f"/vsicurl/{signed_item.assets[asset_key].href}",
                    dstSRS=out_crs,
                    outputBounds=utm_bounds,
                    xRes=size,
                    yRes=size,
                    resampleAlg="near",
                    dstNodata=SENTINEL1_NODATA,
                    # TPS is what makes the GCP geolocation usable; see class docs.
                    tps=True,
                    creationOptions=gdal_warp_creation_options(
                        settings, dtype=np.uint16
                    ),
                )
            except Exception as exc:
                logger.warning(f"Failed to download band {asset_key}: {exc}")
                out_path.unlink(missing_ok=True)
                continue

            if out_path.is_file() and out_path.stat().st_size > 0:
                downloaded[asset_key] = out_path
                logger.info(f"Saved Sentinel-1 band {asset_key} -> {out_path}")
            else:
                logger.warning(f"Sentinel-1 band {asset_key} produced an empty raster")
                out_path.unlink(missing_ok=True)

        if not downloaded:
            raise DownloadError(f"No bands could be downloaded for {item.id}")

        self._check_coverage(list(downloaded.values())[0], item.id, min_coverage_ratio)
        if settings.output_format == "zarr":
            return self._warped_to_zarr(output_dir, downloaded, settings)
        return downloaded

    @staticmethod
    def _warped_to_zarr(
        output_dir: Path, downloaded: dict[str, Path], settings: CompressionSettings
    ) -> dict[str, Path]:
        """Re-encode the GDAL-warped polarisations as a Zarr store."""
        arrays: dict[str, np.ndarray] = {}
        nodata: dict[str, Any] = {}
        grid: dict[str, Any] = {"crs": None, "transform": None}
        for name, path in downloaded.items():
            with rasterio.open(path) as src:
                arrays[name] = src.read(1)
                grid["crs"], grid["transform"] = src.crs, src.transform
                nodata[name] = src.nodata if src.nodata is not None else SENTINEL1_NODATA
        store = "scene.zip" if settings.zarr_layout == "zip" else "scene.zarr"
        files = write_zarr_scene(
            output_dir / store, arrays, crs=grid["crs"],
            transform=grid["transform"], nodata=nodata, settings=settings,
        )
        for path in downloaded.values():
            path.unlink(missing_ok=True)
        return files

    def _check_coverage(
        self, band_path: Path, item_id: str, min_coverage_ratio: float
    ) -> None:
        """Drop a scene whose clipped pixels are mostly nodata."""
        try:
            with rasterio.open(band_path) as src:
                data = src.read(1)
        except Exception as exc:
            logger.warning(f"Could not read {band_path.name} for coverage check: {exc}")
            return

        nodata = SENTINEL1_NODATA
        valid = (data != nodata) & (data > 0)
        total = valid.size
        if total == 0:
            return
        ratio = float(np.count_nonzero(valid)) / total
        logger.info(
            f"Valid coverage for {item_id}: {ratio:.3f} "
            f"({int(np.count_nonzero(valid))}/{total} pixels)"
        )
        if ratio < min_coverage_ratio:
            band_path.unlink(missing_ok=True)
            raise DownloadError(
                f"Scene {item_id} coverage {ratio:.1%} "
                f"< {min_coverage_ratio:.1%}"
            )

    # -- scene folders -------------------------------------------------
    def _scene_dirname(self, item) -> str:
        """``sentinel1_<date>_<asc|desc>`` — one folder per acquisition pass.

        Sentinel-1 can be acquired twice a day (ascending and descending), so a
        date-only name would collide.
        """
        scene_date = item.datetime.strftime("%Y%m%d") if item.datetime else "unknown"
        orbit = str(item.properties.get("sat:orbit_state", "")).lower()
        tag = {"ascending": "asc", "descending": "desc"}.get(orbit, orbit[:3])
        return f"sentinel1_{scene_date}_{tag}".rstrip("_")

    def _find_existing_scene(self, scene_dir: Path) -> tuple[dict[str, Path], Path] | None:
        """A scene counts as done when it has metadata and any polarisation.

        The polarisation set varies with acquisition mode, so the parent's
        per-band completeness check does not apply.
        """
        if not scene_dir.is_dir():
            return None
        mtl_candidates = [p for p in scene_dir.glob("MTL*.json")]
        if not mtl_candidates:
            return None

        index_path = scene_dir / "bands.json"
        if index_path.is_file():
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
                store = scene_dir / index["store"]
            except (OSError, ValueError, KeyError):
                return None
            if not store.exists():
                return None
            names = set(index.get("bands", {}))
            bands = {
                name: Path(index["bands"][name])
                for name in self.bands
                if name in names
            }
            if not bands:
                return None
            return bands, mtl_candidates[0]

        bands = {
            path.stem: path
            for path in sorted(scene_dir.glob("*.tif"))
            if path.stem.lower() in self.BAND_MAPPING
        }
        if not bands:
            return None
        return bands, mtl_candidates[0]

    # -- metadata ------------------------------------------------------
    def _create_mtl_metadata(self, item, output_dir: Path) -> Path:
        """Write an ``MTL.json`` describing the Sentinel-1 acquisition."""
        props = item.properties
        scene_id = item.id
        scene_date = props.get("datetime", "")[:10]
        pols = [str(pol).lower() for pol in props.get("sar:polarizations", [])]

        mtl_data = {
            "item_id": scene_id,
            "datetime": scene_date,
            "platform": props.get("platform", "sentinel-1"),
            "constellation": props.get("constellation", "Sentinel-1"),
            "sensor": "SAR-C",
            "processing_level": f"L{props.get('s1:processing_level', '1')} GRD",
            "product_identifier": props.get("s1:product_identifier"),
            "polarizations": pols,
            "instrument_mode": props.get("sar:instrument_mode"),
            "orbit_state": props.get("sat:orbit_state"),
            "relative_orbit": props.get("sat:relative_orbit"),
            "absolute_orbit": props.get("sat:absolute_orbit"),
            "resolution": props.get("s1:resolution"),
            "pixel_spacing": props.get("sar:pixel_spacing_range"),
            "looks": {
                "range": props.get("sar:looks_range"),
                "azimuth": props.get("sar:looks_azimuth"),
            },
            "bbox": item.bbox,
            "geometry": item.geometry,
            "collection": item.collection_id,
            "properties": props,
            "assets": list(item.assets.keys()),
            "geolocation": {
                "method": "gdal-tps",
                "note": (
                    "GRD COGs carry ground control points instead of a CRS; "
                    "bands were warped from those GCPs with a thin-plate spline."
                ),
            },
        }
        mtl_data["METADATA"] = {
            "PRODUCT_METADATA": {
                "PRODUCT_ID": scene_id,
                "ACQUISITION_DATE": scene_date,
                "PLATFORM": props.get("platform", "sentinel-1"),
                "PROCESSING_LEVEL": "GRD",
                "INSTRUMENT_MODE": props.get("sar:instrument_mode"),
                "ORBIT_STATE": props.get("sat:orbit_state"),
            }
        }

        mtl_path = output_dir / "MTL.json"
        with open(mtl_path, "w") as handle:
            json.dump(mtl_data, handle, indent=2, default=str)
        logger.info(f"Created Sentinel-1 MTL.json at {mtl_path}")
        return mtl_path

    # -- orchestration -------------------------------------------------
    def fetch_scenes(
        self,
        roi_geometry: dict | BaseGeometry,
        date_range: tuple[str | datetime, str | datetime],
        output_dir: str,
        min_cloud_cover: float = 0.0,
        resolution: float = 10.0,
        sort_by: str = "date",
        min_coverage_ratio: float = 0.55,
        selected_ids: list[str] | None = None,
        output_format: str | None = None,
        compression_profile: str | None = None,
        zarr_format: int | None = None,
        zarr_layout: str | None = None,
    ) -> list[dict]:
        """Search, then download every selected GRD scene clipped to the ROI."""
        settings = self._settings(output_format, compression_profile, zarr_format, zarr_layout)

        roi_geometry = self._normalize_geometry(roi_geometry)
        roi_bbox = list(roi_geometry.bounds)
        start_date, end_date = self._normalize_dates(date_range)

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        items = self._search_scenes_by_bbox(
            roi_bbox, start_date, end_date, min_cloud_cover
        )
        candidates = self._filter_full_coverage(roi_bbox, items)
        if not candidates:
            raise NoSceneFoundError("No Sentinel-1 scenes found with full ROI coverage")

        # Sentinel-1 has no cloud cover, so both sort keys collapse to date.
        candidates.sort(key=lambda it: it.datetime)
        logger.info(f"Found {len(candidates)} qualifying Sentinel-1 scenes")

        if selected_ids is not None:
            wanted = {str(sid) for sid in selected_ids}
            candidates = [item for item in candidates if str(item.id) in wanted]
            if not candidates:
                logger.info(
                    "None of the selected scenes matched the catalog; "
                    "nothing to download"
                )
                return []

        results: list[dict] = []
        for item in candidates:
            scene_dir = output_path / self._scene_dirname(item)
            scene_dir.mkdir(parents=True, exist_ok=True)

            existing = self._find_existing_scene(scene_dir)
            if existing is not None:
                downloaded_files, mtl_path = existing
                logger.info(f"Scene {item.id} already downloaded, skipping: {scene_dir}")
            else:
                try:
                    downloaded_files = self.download_and_clip_bands(
                        item,
                        roi_bbox,
                        scene_dir,
                        resolution or self.resolution,
                        min_coverage_ratio,
                        settings=settings,
                    )
                except DownloadError as exc:
                    logger.warning(f"Skipping scene {item.id}: {exc}")
                    self._cleanup_scene_files(scene_dir)
                    continue
                mtl_path = self._create_mtl_metadata(item, scene_dir)

            results.append(
                {
                    "scene_id": item.id,
                    "date": item.datetime.strftime("%Y-%m-%d") if item.datetime else "",
                    "orbit_state": item.properties.get("sat:orbit_state"),
                    "relative_orbit": item.properties.get("sat:relative_orbit"),
                    "polarizations": list(downloaded_files),
                    "directory": str(scene_dir),
                    "bands_downloaded": len(downloaded_files),
                    "mtl_file": str(mtl_path),
                    "band_files": downloaded_files,
                }
            )

        if not results:
            raise NoSceneFoundError(
                "No Sentinel-1 scenes with sufficient coverage. "
                f"Tried {len(candidates)} scene(s)."
            )
        self._write_roi_sidecar(output_path, roi_geometry)
        return results


class Sentinel1RtcPlanetaryComputerFetcher(Sentinel1PlanetaryComputerFetcher):
    """Fetcher for radiometric terrain-corrected Sentinel-1 (``sentinel-1-rtc``).

    The ``sentinel-1-rtc`` collection serves the *same* GRD acquisitions as
    ``sentinel-1-grd`` (item ids carry an ``_rtc`` suffix) but processed to
    RTC gamma-0 with the Copernicus DEM GLO-30 and map-projected to UTM.

    Why it matters: plain GRD geolocation comes from a sparse GCP grid under a
    zero-height ellipsoid model, so in mountainous terrain the image wanders
    per orbit direction relative to optical scenes.  Over the Zarivar ROI the
    GRD-vs-S2 shift measured 460-530 m for ascending passes (relative orbit
    174) and 420 m for descending (relative orbit 79), while the RTC twin of
    the same scene aligns with Sentinel-2 within about one 10 m pixel.

    Consequences for the implementation:

    * The RTC COGs carry a real CRS (``proj:code``) and no GCP grid, so the
      clip is a plain windowed reprojection — the TPS/GCP warp of the GRD
      path is neither needed nor applicable.
    * The measurement rasters are float32 *linear gamma-0* with -32768 as the
      provider nodata (:data:`SENTINEL1_RTC_NODATA`); the written bands keep
      that scale and use 0 as the on-disk nodata marker like the GRD bands.

    Search, scene folder names, coverage checks and ``fetch_scenes`` behave
    exactly as in :class:`Sentinel1PlanetaryComputerFetcher` because the RTC
    items carry the same ``sar:`` / ``sat:`` properties.
    """

    def __init__(
        self,
        collection: str = "sentinel-1-rtc",
        bands: list[str] | None = None,
        max_cloud_cover: float = 70.0,
        source_crs: str = "EPSG:4326",
        instrument_mode: str | None = None,
        orbit_direction: str | None = None,
        resolution: float = 10.0,
    ) -> None:
        super().__init__(
            collection=collection,
            bands=bands,
            max_cloud_cover=max_cloud_cover,
            source_crs=source_crs,
            instrument_mode=instrument_mode,
            orbit_direction=orbit_direction,
            resolution=resolution,
        )

    # -- download ------------------------------------------------------
    def download_and_clip_bands(
        self,
        item,
        bbox: list[float],
        output_dir: Path,
        resolution: float = 10.0,
        min_coverage_ratio: float = 0.55,
        settings: CompressionSettings | None = None,
    ) -> dict[str, Path]:
        """Windowed-clip each polarisation to ``bbox`` — no GCP warp.

        Writes ``<polarisation>.tif`` (float32 linear gamma-0) so the scene
        folder reads the same way as a GRD/optical one.
        """
        settings = settings or CompressionSettings()
        gdal = _configure_gdal_http()

        try:
            import planetary_computer

            signed_item = planetary_computer.sign(item)
        except Exception as exc:
            raise AuthenticationError(
                f"MPC authentication failed for item {item.id}: {exc}"
            ) from exc

        asset_keys = [pol for pol in self.bands if pol in signed_item.assets]
        if not asset_keys:
            raise DownloadError(
                f"No required bands found in Sentinel-1 RTC item {item.id}. "
                f"Available assets: {list(signed_item.assets.keys())}"
            )

        utm_epsg = self._get_utm_epsg(bbox)
        out_crs = f"EPSG:{utm_epsg}"
        utm_bounds = _bbox_to_utm_bounds(bbox, utm_epsg)

        size = float(resolution or self.resolution)
        downloaded: dict[str, Path] = {}
        for asset_key in asset_keys:
            out_path = output_dir / f"{asset_key}.tif"
            try:
                logger.info(
                    f"Downloading Sentinel-1 RTC {asset_key} from "
                    f"{signed_item.assets[asset_key].href[:80]}..."
                )
                gdal.Warp(
                    str(out_path),
                    f"/vsicurl/{signed_item.assets[asset_key].href}",
                    dstSRS=out_crs,
                    outputBounds=utm_bounds,
                    xRes=size,
                    yRes=size,
                    resampleAlg="near",
                    srcNodata=SENTINEL1_RTC_NODATA,
                    dstNodata=SENTINEL1_NODATA,
                    # RTC COGs are already terrain corrected and projected;
                    # this is a plain reprojection, not a GCP geolocation.
                    creationOptions=gdal_warp_creation_options(
                        settings, dtype=np.float32
                    ),
                )
            except Exception as exc:
                logger.warning(f"Failed to download band {asset_key}: {exc}")
                out_path.unlink(missing_ok=True)
                continue

            if out_path.is_file() and out_path.stat().st_size > 0:
                downloaded[asset_key] = out_path
                logger.info(f"Saved Sentinel-1 RTC band {asset_key} -> {out_path}")
            else:
                logger.warning(f"Sentinel-1 RTC band {asset_key} produced an empty raster")
                out_path.unlink(missing_ok=True)

        if not downloaded:
            raise DownloadError(f"No bands could be downloaded for {item.id}")

        self._check_coverage(list(downloaded.values())[0], item.id, min_coverage_ratio)
        if settings.output_format == "zarr":
            return self._warped_to_zarr(output_dir, downloaded, settings)
        return downloaded

    # -- metadata ------------------------------------------------------
    def _create_mtl_metadata(self, item, output_dir: Path) -> Path:
        """Write ``MTL.json`` for an RTC scene (parent fields + RTC specifics)."""
        mtl_path = super()._create_mtl_metadata(item, output_dir)
        with open(mtl_path) as handle:
            mtl = json.load(handle)

        mtl["processing_level"] = "L1 GRD (RTC gamma-0)"
        # RTC items lack s1:product_identifier; fall back to the item id.
        mtl["product_identifier"] = (
            item.properties.get("s1:product_identifier") or item.id
        )
        mtl["radiometry"] = {
            "measure": "gamma0",
            "scale": "linear power",
            "provider_nodata": SENTINEL1_RTC_NODATA,
            "output_nodata": SENTINEL1_NODATA,
        }
        mtl["geolocation"] = {
            "method": "provider-rtc",
            "dem": "Copernicus DEM GLO-30",
            "note": (
                "Bands come from the sentinel-1-rtc collection, already "
                "radiometric terrain corrected and map-projected; the clip "
                "is a plain reprojection with no GCP involvement."
            ),
        }
        mtl["METADATA"]["PRODUCT_METADATA"]["PROCESSING_LEVEL"] = "RTC gamma-0"

        with open(mtl_path, "w") as handle:
            json.dump(mtl, handle, indent=2, default=str)
        logger.info(f"Updated MTL.json with RTC fields at {mtl_path}")
        return mtl_path
