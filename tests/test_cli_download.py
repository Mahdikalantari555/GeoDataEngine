"""CliRunner coverage for the downloader's lossless output flags."""

import json
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from data_engine.cli.interface import FETCHER_CLASS_NAMES, cli

ROI_GEOJSON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [48.262, 30.968], [48.268, 31.034], [48.214, 31.038],
                    [48.206, 30.973], [48.262, 30.968],
                ]],
            },
        }
    ],
}


@pytest.fixture
def roi_file(tmp_path):
    path = tmp_path / 'roi.geojson'
    path.write_text(json.dumps(ROI_GEOJSON), encoding='utf-8')
    return path


def invoke_download(roi_file, output_dir, *extra_args):
    args = [
        'download', '--roi', str(roi_file), '-o', str(output_dir),
        '-s', '2025-09-15', '-e', '2025-12-04',
        *extra_args,
    ]
    return CliRunner().invoke(cli, args)


def test_default_format_and_profile_reach_fetcher(tmp_path, roi_file):
    output_dir = tmp_path / 'out'
    result_row = {
        'scene_id': 'LC08_L1TP_166038_2025_09_15',
        'date': '2025-09-15',
        'bands_downloaded': 8,
        'directory': str(output_dir),
    }

    with patch('data_engine.cli.interface.PlanetaryComputerLandsatFetcher') as fetcher_cls:
        fetcher_cls.return_value.fetch_scenes.return_value = [result_row]
        result = invoke_download(roi_file, output_dir)

    assert result.exit_code == 0, result.output
    fetcher_cls.assert_called_once_with(max_cloud_cover=70.0)
    call = fetcher_cls.return_value.fetch_scenes.call_args
    assert call.args[0] == ROI_GEOJSON
    assert call.args[1] == (datetime(2025, 9, 15), datetime(2025, 12, 4))
    assert call.args[2] == str(output_dir)
    assert call.kwargs['output_format'] == 'geotiff'
    assert call.kwargs['compression_profile'] == 'default'
    assert call.kwargs['min_cloud_cover'] == 70.0
    assert call.kwargs['resolution'] == 30.0
    assert call.kwargs['min_coverage_ratio'] == 0.55
    assert 'mask_clouds' not in call.kwargs  # Landsat has no such kwarg
    assert 'Downloaded 1 scene(s)' in result.output


def test_zarr_and_maximum_flags_passed_case_insensitively(tmp_path, roi_file):
    output_dir = tmp_path / 'out'

    with (
        patch('data_engine.cli.interface.SentinelPlanetaryComputerFetcher') as sentinel_cls,
        patch('data_engine.cli.interface.PlanetaryComputerLandsatFetcher') as landsat_cls,
    ):
        sentinel_cls.return_value.fetch_scenes.return_value = []
        result = invoke_download(
            roi_file, output_dir,
            '--satellite', 'sentinel-2',
            '--format', 'ZARR',
            '--compression-profile', 'MAXIMUM',
            '--resolution', '10',
            '--min-coverage-ratio', '0.8',
            '--cloud-threshold', '20',
            '--mask-clouds',
        )

    assert result.exit_code == 0, result.output
    assert not landsat_cls.called
    sentinel_cls.assert_called_once_with(max_cloud_cover=20.0)
    kwargs = sentinel_cls.return_value.fetch_scenes.call_args.kwargs
    assert kwargs['output_format'] == 'zarr'
    assert kwargs['compression_profile'] == 'maximum'
    assert kwargs['resolution'] == 10.0
    assert kwargs['min_coverage_ratio'] == 0.8
    assert kwargs['min_cloud_cover'] == 20.0
    assert 'mask_clouds' not in kwargs  # flag only reaches HLS fetchers


def test_fast_profile_and_hls_cloud_mask(tmp_path, roi_file):
    output_dir = tmp_path / 'out'

    with patch('data_engine.cli.interface.HLSS30Fetcher') as hls_cls:
        hls_cls.return_value.fetch_scenes.return_value = []
        result = invoke_download(
            roi_file, output_dir,
            '--satellite', 'hls-s30',
            '--format', 'zarr',
            '--compression-profile', 'fast',
            '--mask-clouds',
        )

    assert result.exit_code == 0, result.output
    kwargs = hls_cls.return_value.fetch_scenes.call_args.kwargs
    assert kwargs['output_format'] == 'zarr'
    assert kwargs['compression_profile'] == 'fast'
    assert kwargs['mask_clouds'] is True


@pytest.mark.parametrize('satellite', list(FETCHER_CLASS_NAMES))
def test_satellite_maps_to_fetcher_class(satellite, tmp_path, roi_file):
    output_dir = tmp_path / 'out'
    expected = FETCHER_CLASS_NAMES[satellite]

    with ExitStack() as stack:
        mocks = {
            name: stack.enter_context(patch(f'data_engine.cli.interface.{name}'))
            for name in sorted(set(FETCHER_CLASS_NAMES.values()))
        }
        mocks[expected].return_value.fetch_scenes.return_value = []
        result = invoke_download(roi_file, output_dir, '--satellite', satellite)

    assert result.exit_code == 0, result.output
    mocks[expected].assert_called_once()
    for name, mock in mocks.items():
        if name != expected:
            mock.assert_not_called()


@pytest.mark.parametrize('extra_args', [
    ['--format', 'netcdf'],
    ['--compression-profile', 'ultra'],
    ['--satellite', 'modis'],
])
def test_unknown_choices_are_rejected(extra_args, tmp_path, roi_file):
    with patch('data_engine.cli.interface.PlanetaryComputerLandsatFetcher') as fetcher_cls:
        result = invoke_download(roi_file, tmp_path / 'out', *extra_args)

    assert result.exit_code == 2
    assert 'Invalid value' in result.output
    fetcher_cls.assert_not_called()


def test_dry_run_makes_no_fetcher_call(tmp_path, roi_file):
    output_dir = tmp_path / 'out'

    with patch('data_engine.cli.interface.PlanetaryComputerLandsatFetcher') as fetcher_cls:
        result = invoke_download(
            roi_file, output_dir,
            '--dry-run',
            '--format', 'zarr',
            '--compression-profile', 'maximum',
            '--satellite', 'landsat-8',
        )

    assert result.exit_code == 0, result.output
    fetcher_cls.assert_not_called()
    fetcher_cls.return_value.fetch_scenes.assert_not_called()
    assert 'PlanetaryComputerLandsatFetcher' in result.output
    assert 'zarr' in result.output
    assert 'maximum' in result.output
    assert 'Dry run' in result.output


@pytest.mark.parametrize('error', [
    'NoSceneFoundError',
    'DownloadError',
])
def test_fetcher_errors_become_click_exceptions(error, tmp_path, roi_file):
    from data_engine.io.errors import DownloadError, NoSceneFoundError

    errors = {'NoSceneFoundError': NoSceneFoundError, 'DownloadError': DownloadError}
    failure = errors[error]('catalog lookup failed')

    with patch('data_engine.cli.interface.PlanetaryComputerLandsatFetcher') as fetcher_cls:
        fetcher_cls.return_value.fetch_scenes.side_effect = failure
        result = invoke_download(roi_file, tmp_path / 'out')

    assert result.exit_code == 1
    assert 'catalog lookup failed' in result.output


def test_invalid_date_is_rejected(tmp_path, roi_file):
    result = CliRunner().invoke(cli, [
        'download', '--roi', str(roi_file), '-o', str(tmp_path / 'out'),
        '-s', '15-09-2025', '-e', '2025-12-04',
    ])

    assert result.exit_code == 2
    assert 'Invalid date format' in result.output
