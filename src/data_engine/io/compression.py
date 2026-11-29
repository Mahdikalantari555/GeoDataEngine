"""Lossless compression policy and Zarr output for downloaded scenes.

The benchmark in ``openspec/changes/add-lossless-download-compression``
established that ZSTD with a predictor is the best lossless GeoTIFF codec and
that Blosc+ZSTD with byte shuffle is the best Zarr codec.  This module keeps
that policy in one place so every download path uses the same settings.

Zarr is imported lazily: it is a declared dependency of both the engine and the
desktop lite stack, but importing this module must stay cheap for callers that
only write GeoTIFFs.
"""

from __future__ import annotations

import gzip
import json
import logging
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.transform import Affine

#: Formats accepted by the downloader's ``output_format`` flag.
OUTPUT_FORMATS: tuple[str, ...] = ("geotiff", "zarr")

#: Named compression profiles exposed on the downloader and in the GUI.
PROFILES: tuple[str, ...] = ("fast", "default", "maximum")

#: Codecs that change pixel values and are therefore forbidden for science data.
LOSSY_CODECS: frozenset[str] = frozenset(
    {"jpeg", "jpg", "webp", "jp2", "lerc", "jxl", "quantize", "bitround"}
)

INDEX_FILENAME = "bands.json"

logger = logging.getLogger(__name__)

# Report the ZSTD -> DEFLATE fallback once per process, not for every write.
_ZSTD_FALLBACK_LOGGED = False


class CompressionError(ValueError):
    """Raised for an invalid output format, profile or lossy codec."""


class CompressionProfile(str, Enum):
    """Named codec levels, ordered from fastest to smallest."""

    FAST = "fast"
    DEFAULT = "default"
    MAXIMUM = "maximum"

    @property
    def geotiff_level(self) -> int:
        return {"fast": 1, "default": 3, "maximum": 9}[self.value]

    @property
    def zarr_clevel(self) -> int:
        return {"fast": 1, "default": 5, "maximum": 9}[self.value]


def normalize_output_format(value: str | None) -> str:
    """Validate the downloader's output-format flag."""
    fmt = str(value or "geotiff").lower()
    if fmt not in OUTPUT_FORMATS:
        raise CompressionError(
            f"Unknown output format {value!r}; expected one of {list(OUTPUT_FORMATS)}"
        )
    return fmt


def normalize_profile(value: str | CompressionProfile | None) -> CompressionProfile:
    """Validate a named compression profile."""
    if isinstance(value, CompressionProfile):
        return value
    name = str(value or "default").lower()
    try:
        return CompressionProfile(name)
    except ValueError as exc:
        raise CompressionError(
            f"Unknown compression profile {value!r}; expected one of {list(PROFILES)}"
        ) from exc


@dataclass(frozen=True)
class CompressionSettings:
    """Resolved options for one download.

    ``compression`` is an optional explicit GeoTIFF codec for callers that need
    LZW/DEFLATE compatibility; lossy names are rejected.
    """

    output_format: str = "geotiff"
    profile: CompressionProfile = CompressionProfile.DEFAULT
    zarr_format: int = 2
    zarr_layout: str = "directory"  # directory | zip | sharded
    compression: str | None = None
    chunks: tuple[int, int] = (256, 256)

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_format", normalize_output_format(self.output_format))
        object.__setattr__(self, "profile", normalize_profile(self.profile))
        if self.zarr_format not in (2, 3):
            raise CompressionError(f"Unsupported Zarr format: {self.zarr_format}")
        if self.zarr_layout not in ("directory", "zip", "sharded"):
            raise CompressionError(f"Unsupported Zarr layout: {self.zarr_layout}")
        if self.compression is not None:
            codec = str(self.compression).lower()
            if codec in LOSSY_CODECS:
                raise CompressionError(f"Lossy compression is not allowed: {self.compression}")
        if self.zarr_layout == "sharded" and self.zarr_format != 3:
            raise CompressionError("Zarr sharding requires zarr_format=3")

    @classmethod
    def from_options(
        cls,
        output_format: str | None = None,
        compression_profile: str | CompressionProfile | None = None,
        *,
        zarr_format: int = 2,
        zarr_layout: str = "directory",
        compression: str | None = None,
        chunks: tuple[int, int] = (256, 256),
    ) -> CompressionSettings:
        return cls(
            output_format=normalize_output_format(output_format),
            profile=normalize_profile(compression_profile),
            zarr_format=zarr_format,
            zarr_layout=zarr_layout,
            compression=compression,
            chunks=chunks,
        )

    def with_profile(self, profile: str | CompressionProfile) -> CompressionSettings:
        return replace(self, profile=normalize_profile(profile))


@lru_cache(maxsize=1)
def zstd_supported() -> bool:
    """Whether this GDAL/rasterio build can write ZSTD-compressed GeoTIFFs."""
    try:
        from rasterio.io import MemoryFile

        with MemoryFile() as mem, mem.open(
            driver="GTiff", height=2, width=2, count=1, dtype="uint8", compress="zstd"
        ) as dst:
            dst.write(np.zeros((2, 2), dtype="uint8"), 1)
    except Exception:
        return False
    return True


def tile_options(height: int, width: int, tile: int = 256) -> dict[str, Any]:
    """Avoid padding small ROI grids into oversized tiles.

    A 205x264 ROI tiled at 256 px expands to 256x512 pixels before compression;
    stripped GeoTIFFs store exactly the clipped grid.
    """
    if height >= tile and width >= tile:
        return {"tiled": True, "blockxsize": tile, "blockysize": tile}
    return {"tiled": False}


def gdal_creation_options(
    data: np.ndarray, settings: CompressionSettings | None = None
) -> dict[str, Any]:
    """Rasterio creation options implementing the lossless policy."""
    global _ZSTD_FALLBACK_LOGGED

    settings = settings or CompressionSettings()
    explicit = settings.compression
    if explicit is not None and str(explicit).lower() in LOSSY_CODECS:
        raise CompressionError(f"Lossy compression is not allowed: {explicit}")

    if explicit:
        codec = str(explicit).lower()
    elif zstd_supported():
        codec = "zstd"
    else:
        codec = "deflate"
        if not _ZSTD_FALLBACK_LOGGED:
            logger.warning(
                "ZSTD compression is unavailable in this GDAL/rasterio build; "
                "falling back to DEFLATE level %d for lossless GeoTIFF output.",
                settings.profile.geotiff_level,
            )
            _ZSTD_FALLBACK_LOGGED = True

    options: dict[str, Any] = {"compress": codec}
    if np.issubdtype(data.dtype, np.floating):
        options["predictor"] = 3
    elif data.dtype.itemsize > 1:
        options["predictor"] = 2
    if codec == "zstd":
        # GDAL honours ZSTD_LEVEL for ZSTD; ZLEVEL is a different (deflate) knob.
        options["zstd_level"] = settings.profile.geotiff_level
    elif codec == "deflate":
        options["zlevel"] = settings.profile.geotiff_level
    options.update(tile_options(data.shape[0], data.shape[1]))
    return options


def gdal_warp_creation_options(
    settings: CompressionSettings | None = None, *, dtype: Any = np.float32
) -> list[str]:
    """GDAL ``Warp(creationOptions=...)`` strings for the lossless policy.

    ``gdal.Warp`` creates the output itself (it must follow the GCP warp for
    GRD), so its creation options are strings rather than rasterio kwargs.  The
    dtype is supplied by the caller because Warp has not opened the destination
    when the options are built.
    """
    settings = settings or CompressionSettings()
    options = gdal_creation_options(np.empty((2, 2), dtype=dtype), settings)
    mapping = {
        "compress": "COMPRESS",
        "predictor": "PREDICTOR",
        "zstd_level": "ZSTD_LEVEL",
        "zlevel": "ZLEVEL",
        "tiled": "TILED",
    }
    result = []
    for key, value in options.items():
        if key in mapping:
            if key == "tiled":
                result.append(f"TILED={'YES' if value else 'NO'}")
            else:
                result.append(f"{mapping[key]}={value}")
    return result


def create_geotiff(
    path: str | Path,
    data: np.ndarray,
    *,
    crs: Any,
    transform: Any,
    nodata: float | None = None,
    settings: CompressionSettings | None = None,
) -> Path:
    """Write a single-band GeoTIFF with the lossless policy and exact dtype."""
    path = Path(path)
    options = gdal_creation_options(data, settings)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=data.shape[0],
        width=data.shape[1],
        count=1,
        dtype=data.dtype,
        crs=crs,
        transform=transform,
        nodata=nodata,
        **options,
    ) as dst:
        dst.write(data, 1)
    return path


# ---------------------------------------------------------------------------
# Zarr
# ---------------------------------------------------------------------------


@dataclass
class BandData:
    """A band read back from either GeoTIFF or Zarr storage."""

    array: np.ndarray
    crs: Any
    transform: Any
    nodata: float | None = None

    @property
    def dtype(self) -> np.dtype:
        return self.array.dtype


def _zarr_codecs(settings: CompressionSettings) -> dict[str, Any]:
    """Return the compressor arguments for the requested Zarr format."""
    from zarr import codecs as zc

    level = settings.profile.zarr_clevel
    if settings.zarr_format == 2:
        import numcodecs

        return {
            "compressor": numcodecs.Blosc(cname="zstd", clevel=level, shuffle=1)
        }
    return {
        "compressors": [
            zc.BloscCodec(cname="zstd", clevel=level, shuffle="shuffle")
        ]
    }


def _create_zarr_array(
    group: Any,
    name: str,
    data: np.ndarray,
    *,
    chunks: tuple[int, ...],
    fill_value: Any,
    settings: CompressionSettings,
) -> Any:
    """Create an array through the v2 or v3 Zarr API."""
    kwargs = dict(shape=data.shape, dtype=data.dtype, chunks=chunks)
    if data.ndim == 2:
        kwargs["attributes"] = {"nodata": _as_json_scalar(fill_value)}
    codecs = _zarr_codecs(settings)
    if settings.zarr_format == 3:
        kwargs.update(compressors=codecs["compressors"])
        if settings.zarr_layout == "sharded":
            kwargs["shards"] = (data.shape[0], *chunks[1:])
    else:
        kwargs.update(compressor=codecs["compressor"])
    try:
        array = group.create_array(name, fill_value=fill_value, **kwargs)
    except TypeError:  # zarr 2.x used create_dataset
        kwargs.pop("compressors", None)
        array = group.create_dataset(name, fillvalue=fill_value, **kwargs)
    array[:] = data
    return array


def _as_json_scalar(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, float) and np.isnan(value):
        return "NaN"
    return value


def _transform_list(transform: Any) -> list[float]:
    if isinstance(transform, Affine):
        return list(transform)[:6]
    return [float(v) for v in transform]


def write_zarr_scene(
    path: str | Path,
    bands: dict[str, np.ndarray],
    *,
    crs: Any,
    transform: Any,
    nodata: dict[str, Any] | None = None,
    settings: CompressionSettings | None = None,
) -> dict[str, Path]:
    """Write bands to a Zarr store and return band -> logical path mapping.

    A ``bands.json`` index beside the store records the layout so readers can
    resolve bands without knowing whether the store is a directory or a zip.
    """
    import zarr

    settings = settings or CompressionSettings()
    nodata = nodata or {}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    store: Any = (
        zarr.storage.ZipStore(path, mode="w")
        if settings.zarr_layout == "zip"
        else str(path)
    )
    try:
        group = zarr.create_group(
            store=store,
            zarr_format=settings.zarr_format,  # type: ignore[arg-type]  # runtime accepts 2 and 3
            overwrite=True,
            attributes={
                "crs": str(crs),
                "transform": _transform_list(transform),
                "zarr_format": settings.zarr_format,
                "compression_profile": settings.profile.value,
            },
        )
        for name, data in bands.items():
            fill = nodata.get(name)
            if fill is None:
                fill = np.nan if np.issubdtype(data.dtype, np.floating) else 0
            chunks = (1, *settings.chunks) if data.ndim == 3 else settings.chunks
            _create_zarr_array(
                group, name, data, chunks=chunks, fill_value=fill, settings=settings
            )
    finally:
        if settings.zarr_layout == "zip":
            store.close()

    index = {
        "store": path.name,
        "layout": settings.zarr_layout,
        "zarr_format": settings.zarr_format,
        "compression_profile": settings.profile.value,
        "crs": str(crs),
        "transform": _transform_list(transform),
        "bands": {name: f"{path.name}/{name}" for name in bands},
    }
    (path.parent / INDEX_FILENAME).write_text(
        json.dumps(index, indent=2), encoding="utf-8"
    )
    band_paths: dict[str, str] = index["bands"]  # type: ignore[assignment]
    return {name: Path(logical) for name, logical in band_paths.items()}


def read_band(scene_dir: str | Path, band: str) -> BandData:
    """Read a band from a downloaded scene, GeoTIFF or Zarr."""
    import zarr

    scene_dir = Path(scene_dir)
    index_path = scene_dir / INDEX_FILENAME
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        store = scene_dir / index["store"]
        if index.get("layout") == "zip":
            opened: Any = zarr.storage.ZipStore(store, mode="r")
            array = zarr.open_array(store=opened, path=band, mode="r")
        else:
            array = zarr.open_array(store=str(store), path=band, mode="r")
        raw_nodata = array.attrs.get("nodata")
        nodata = float(np.nan) if raw_nodata == "NaN" else raw_nodata
        return BandData(
            array=np.asarray(array[:]),
            crs=index["crs"],
            transform=Affine(*index["transform"]),
            nodata=nodata,  # type: ignore[arg-type]
        )

    with rasterio.open(scene_dir / f"{band}.tif") as src:
        return BandData(
            array=src.read(1), crs=src.crs, transform=src.transform, nodata=src.nodata
        )


def materialize_geotiff(scene_dir: str | Path, band: str, target: str | Path) -> Path:
    """Write a temporary GeoTIFF copy for pipeline code that needs file paths."""
    data = read_band(scene_dir, band)
    return create_geotiff(
        target,
        data.array,
        crs=data.crs,
        transform=data.transform,
        nodata=data.nodata,
    )


# ---------------------------------------------------------------------------
# ROI sidecar
# ---------------------------------------------------------------------------


def write_roi_sidecar(directory: str | Path, roi: dict[str, Any] | bytes) -> Path:
    """Write a gzip-compressed GeoJSON sidecar (deterministic mtime)."""
    if isinstance(roi, bytes):
        payload = roi
    else:
        payload = json.dumps(roi, separators=(",", ":")).encode("utf-8")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "roi.geojson.gz"
    with path.open("wb") as handle:
        handle.write(gzip.compress(payload, compresslevel=9, mtime=0))
    return path


def read_roi_sidecar(path: str | Path) -> dict[str, Any]:
    """Read a gzip-compressed GeoJSON sidecar."""
    payload: dict[str, Any] = json.loads(
        gzip.decompress(Path(path).read_bytes()).decode("utf-8")
    )
    return payload


__all__ = [
    "BandData",
    "CompressionError",
    "CompressionProfile",
    "CompressionSettings",
    "INDEX_FILENAME",
    "LOSSY_CODECS",
    "OUTPUT_FORMATS",
    "PROFILES",
    "create_geotiff",
    "gdal_creation_options",
    "gdal_warp_creation_options",
    "materialize_geotiff",
    "normalize_output_format",
    "normalize_profile",
    "read_band",
    "read_roi_sidecar",
    "tile_options",
    "write_roi_sidecar",
    "write_zarr_scene",
    "zstd_supported",
]
