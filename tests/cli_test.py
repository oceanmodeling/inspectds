import gc
import pathlib

import numpy as np
import pytest
import xarray as xr
from typer.testing import CliRunner

from inspectds.cli import app
from inspectds.cli import DATASET_TYPE
from inspectds.cli import echo_dataset
from inspectds.cli import get_filename_or_obj
from inspectds.cli import infer_dataset_type
from inspectds.cli import is_icechunk_repo

runner = CliRunner()


def _create_materialized_archive(archive: pathlib.Path) -> None:
    import icechunk as ic

    repo = ic.Repository.create(ic.local_filesystem_storage(str(archive)))
    session = repo.writable_session("main")
    ds = xr.Dataset(
        data_vars={"temperature": (("time", "lat"), np.arange(6.0).reshape(3, 2))},
        coords={"time": [0, 1, 2], "lat": [10.0, 20.0]},
        attrs={"title": "materialized demo"},
    )
    ds.to_zarr(session.store, zarr_format=3, consolidated=False)
    session.commit("init")


def _create_virtual_archive(archive: pathlib.Path, source_root: pathlib.Path) -> None:
    import icechunk as ic
    from obspec_utils.registry import ObjectStoreRegistry
    from obstore.store import from_url
    from virtualizarr import open_virtual_dataset
    from virtualizarr.parsers import HDFParser

    source_root.mkdir(parents=True, exist_ok=True)
    prefix = f"file://{source_root}/"
    nc = source_root / "data.nc"
    ds = xr.Dataset(
        data_vars={"temp": (("time", "lat"), np.arange(6.0).reshape(3, 2))},
        coords={"time": [0, 1, 2], "lat": [10.0, 20.0]},
        attrs={"title": "virtual demo"},
    )
    ds.to_netcdf(nc, engine="netcdf4", format="NETCDF4")

    config = ic.RepositoryConfig.default()
    container = ic.VirtualChunkContainer(prefix, ic.local_filesystem_store(str(source_root)))
    config.set_virtual_chunk_container(container)
    # icechunk >=2 wants an explicit no-auth sentinel for local containers; 1.x takes None.
    sentinel = getattr(getattr(ic, "credentials", None), "LocalFileSystemAccess", None)
    repo = ic.Repository.create(
        ic.local_filesystem_storage(str(archive)),
        config=config,
        authorize_virtual_chunk_access={prefix: sentinel},
    )
    repo.save_config()

    registry = ObjectStoreRegistry({prefix: from_url(prefix)})
    vds = open_virtual_dataset(f"file://{nc}", registry=registry, parser=HDFParser())
    session = repo.writable_session("main")
    vds.vz.to_icechunk(session.store)
    session.commit("virtual data")


def test_materialized_icechunk_archive_is_inspected(tmp_path: pathlib.Path) -> None:
    icechunk = pytest.importorskip("icechunk")
    archive = tmp_path / "materialized"
    _create_materialized_archive(archive)

    assert is_icechunk_repo(archive)
    assert infer_dataset_type(archive) == DATASET_TYPE.ICECHUNK
    assert isinstance(get_filename_or_obj(archive, DATASET_TYPE.ICECHUNK), icechunk.IcechunkStore)

    result = runner.invoke(app, [archive.as_posix(), "--full"])
    assert result.exit_code == 0
    assert "Dimensions" in result.stdout
    assert "temperature" in result.stdout
    assert "10.0 20.0" in result.stdout  # coordinate values are loaded


def test_virtual_icechunk_archive_loads_coordinates(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("icechunk")
    pytest.importorskip("virtualizarr")
    pytest.importorskip("h5py")
    pytest.importorskip("obstore")
    pytest.importorskip("obspec_utils")
    archive = tmp_path / "virtual"
    _create_virtual_archive(archive, tmp_path / "src")

    assert infer_dataset_type(archive) == DATASET_TYPE.ICECHUNK
    result = runner.invoke(app, [archive.as_posix()])
    assert result.exit_code == 0
    # The coordinate chunks live in the source netcdf; showing their values proves
    # the recorded file:// virtual-chunk container was authorized on open.
    assert "10.0 20.0" in result.stdout


def assert_line_order(stdout: str, *needles: str) -> None:
    line_numbers = []
    lines = stdout.splitlines()
    for needle in needles:
        line_numbers.append(next(index for index, line in enumerate(lines) if needle in line))
    assert line_numbers == sorted(line_numbers)


@pytest.mark.parametrize(
    "path", [pytest.param(path, id=path.name) for path in pathlib.Path("tests/data/").glob("*")]
)
def test_cli(path: pathlib.Path) -> None:
    if path.suffix == ".grib":
        pytest.importorskip("cfgrib")
    if path.suffix == ".slf":
        pytest.importorskip("xarray_selafin")
    result = runner.invoke(app, [path.as_posix()])
    assert result.exit_code == 0
    assert "Dimensions" in result.stdout
    assert "attributes" not in result.stdout


def test_multiple_files_are_combined_by_coordinate(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("dask.array")
    paths = []
    for start in (2, 0):
        path = tmp_path / f"part-{start}.nc"
        ds = xr.Dataset(
            data_vars={"temp": ("time", [12, 14], {"scale_factor": 0.5})},
            coords={"time": [start, start + 1]},
            attrs={"title": "forecast"},
        )
        ds.to_netcdf(path)
        paths.append(str(path))

    result = runner.invoke(app, [*paths, "--mask-and-scale", "--load", "--full"])

    assert result.exit_code == 0, result.output
    assert "Dimensions: (time: 4)" in result.stdout
    assert "0 1 2 3" in result.stdout
    assert "6.0 7.0 6.0 7.0" in result.stdout
    assert ":title = forecast" in result.stdout


def test_multiple_zarr_stores_are_lazy(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("dask.array")
    stores = []
    for time in (0, 1):
        store = tmp_path / f"{time}.zarr"
        ds = xr.Dataset({"temp": ("time", [time])}, coords={"time": [time]})
        ds.to_zarr(store, consolidated=False)
        stores.append(str(store))

    result = runner.invoke(app, [*stores, "--no-coordinates"])
    assert result.exit_code == 0, result.output
    assert "Dimensions: (time: 2)" in result.stdout
    assert "Coordinates:" not in result.stdout
    assert "dask.array" in result.stdout


def test_scalar_conflict_only_drops_the_variable_in_the_affected_file(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("dask.array")
    from netCDF4 import Dataset

    first, second = tmp_path / "first.nc", tmp_path / "second.nc"
    with Dataset(first, "w") as nc:
        nc.createDimension("time", 1)
        nc.createDimension("x", 2)
        nc.createVariable("time", "i4", ("time",))[:] = [0]
        nc.createVariable("x", "i4", ())[:] = 0
        nc.createVariable("temp", "i4", ("time", "x"))[:] = [[2, 3]]
    xr.Dataset({"temp": (("time", "x"), [[4, 5]])}, coords={"time": [1], "x": [10, 20]}).to_netcdf(second)

    with pytest.warns(RuntimeWarning, match="Dropping scalar variable: x"):
        result = runner.invoke(app, [str(first), str(second)])
    assert result.exit_code == 0, result.output
    assert "10 20" in result.stdout


def test_mixed_dataset_types_are_rejected() -> None:
    result = runner.invoke(app, ["tests/data/example_1.nc", "tests/data/store.zarr"])
    assert result.exit_code != 0
    assert "same dataset type" in result.output


def test_multiple_files_close_earlier_inputs_on_error(
    tmp_path: pathlib.Path, recwarn: pytest.WarningsRecorder
) -> None:
    pytest.importorskip("dask.array")
    first = tmp_path / "first.nc"
    xr.Dataset(coords={"time": [1]}).to_netcdf(first)
    broken = tmp_path / "broken.nc"
    broken.write_text("invalid")

    with xr.set_options(warn_for_unclosed_files=True):
        result = runner.invoke(app, [str(first), str(broken)])
        assert result.exit_code == 33
        assert "Couldn't open netcdf dataset" in result.stdout
        del result
        gc.collect()

    assert not any(first.name in str(w.message) and "not already closed" in str(w.message) for w in recwarn)


def test_only_multiple_files_require_dask(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("inspectds.cli.IS_DASK_AVAILABLE", False)
    path = "tests/data/example_1.nc"
    assert runner.invoke(app, [path]).exit_code == 0
    result = runner.invoke(app, [path, "tests/data/bears.nc"])
    assert result.exit_code != 0
    assert "inspectds[multi]" in result.output


def test_geotiff_is_closed(tmp_path: pathlib.Path, recwarn: pytest.WarningsRecorder) -> None:
    import rasterio
    from rasterio.transform import from_origin

    path = tmp_path / "sample.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=1,
        dtype="uint8",
        transform=from_origin(10, 20, 1, 1),
    ) as raster:
        raster.write(np.zeros((2, 2), dtype="uint8"), 1)

    with xr.set_options(warn_for_unclosed_files=True):
        result = runner.invoke(app, [str(path)])
        gc.collect()

    assert result.exit_code == 0
    assert "band_data" in result.stdout
    assert not any(path.name in str(w.message) and "not already closed" in str(w.message) for w in recwarn)


@pytest.mark.parametrize(
    "path",
    [
        pathlib.Path("tests/data/store.zarr.zip"),
        pathlib.Path("tests/data/consolidated.zarr.zip"),
    ],
)
def test_zipped_zarr_paths_are_opened_with_zipstore(path: pathlib.Path) -> None:
    zarr = pytest.importorskip("zarr")

    filename_or_obj = get_filename_or_obj(
        path=path,
        dataset_type=DATASET_TYPE.ZARR,
    )
    assert isinstance(filename_or_obj, zarr.storage.ZipStore)


def test_data_variables_are_displayed_in_natural_sort_order(capsys: pytest.CaptureFixture[str]) -> None:
    ds = xr.Dataset(
        data_vars={
            "var10": ("x", [10]),
            "var2": ("x", [2]),
            "var1": ("x", [1]),
        },
        coords={"x": [0]},
    )

    echo_dataset(
        ds=ds,
        dimensions=False,
        coordinates=False,
        variables=True,
        variable_attributes=False,
        global_attributes=False,
    )

    stdout = capsys.readouterr().out
    assert_line_order(stdout, "var1 ", "var2 ", "var10 ")


def test_dimensions_are_displayed_in_natural_sort_order(capsys: pytest.CaptureFixture[str]) -> None:
    ds = xr.Dataset(coords={"dim10": [0], "dim2": [0], "dim1": [0]})

    echo_dataset(
        ds=ds,
        dimensions=True,
        coordinates=False,
        variables=False,
        variable_attributes=False,
        global_attributes=False,
    )

    stdout = capsys.readouterr().out
    assert stdout == "Dimensions: (dim1: 1, dim2: 1, dim10: 1)\n"


def test_coordinates_are_displayed_in_natural_sort_order(capsys: pytest.CaptureFixture[str]) -> None:
    ds = xr.Dataset(
        coords={
            "coord10": ("x", [10]),
            "coord2": ("x", [2]),
            "coord1": ("x", [1]),
            "x": [0],
        },
    )

    echo_dataset(
        ds=ds,
        dimensions=False,
        coordinates=True,
        variables=False,
        variable_attributes=False,
        global_attributes=False,
    )

    stdout = capsys.readouterr().out
    assert_line_order(stdout, "coord1 ", "coord2 ", "coord10 ")


def test_attributes_are_displayed_in_natural_sort_order(capsys: pytest.CaptureFixture[str]) -> None:
    ds = xr.Dataset(
        data_vars={
            "var10": ("x", [10]),
            "var2": ("x", [2]),
            "var1": ("x", [1]),
        },
        coords={"x": [0]},
        attrs={
            "global10": 10,
            "global2": 2,
            "global1": 1,
        },
    )
    ds["var1"].attrs.update(
        {
            "attr10": 10,
            "attr2": 2,
            "attr1": 1,
        }
    )

    echo_dataset(
        ds=ds,
        dimensions=False,
        coordinates=False,
        variables=False,
        variable_attributes=True,
        global_attributes=True,
    )

    stdout = capsys.readouterr().out
    assert_line_order(stdout, "var1(x)", "var2(x)", "var10(x)")
    assert_line_order(stdout, "var1:attr1 =", "var1:attr2 =", "var1:attr10 =")
    assert_line_order(stdout, ":global1 =", ":global2 =", ":global10 =")
