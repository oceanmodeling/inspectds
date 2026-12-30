from __future__ import annotations

import enum
import importlib.metadata
import importlib.util
import os
import re
import warnings
from collections import abc
from contextlib import contextmanager
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    import xarray

IS_GRIB_AVAILABLE = bool(importlib.util.find_spec("cfgrib"))
IS_SELAFIN_AVAILABLE = bool(importlib.util.find_spec("xarray_selafin"))
IS_ICECHUNK_AVAILABLE = bool(importlib.util.find_spec("icechunk"))
IS_DASK_AVAILABLE = bool(importlib.util.find_spec("dask"))


def natural_sort_key(name: abc.Hashable) -> tuple[str | int, ...]:
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", str(name)))


def sorted_names(names: abc.Iterable[abc.Hashable]) -> list[abc.Hashable]:
    return sorted(names, key=natural_sort_key)


if TYPE_CHECKING:
    # Static definition (all optional members present) so type checkers can see
    # DATASET_TYPE.GRIB/SELAFIN/ICECHUNK. The runtime enum below only contains the
    # members whose optional dependency is installed. Access to the optional ones
    # is always guarded by the matching IS_*_AVAILABLE flag.
    class DATASET_TYPE(str, enum.Enum):
        AUTO = "auto"
        NETCDF = "netcdf"
        ZARR = "zarr"
        TIFF = "tiff"
        GRIB = "grib"
        SELAFIN = "selafin"
        ICECHUNK = "icechunk"

else:
    _DATASET_TYPES = {"AUTO": "auto", "NETCDF": "netcdf", "ZARR": "zarr", "TIFF": "tiff"}
    if IS_GRIB_AVAILABLE:
        _DATASET_TYPES["GRIB"] = "grib"
    if IS_SELAFIN_AVAILABLE:
        _DATASET_TYPES["SELAFIN"] = "selafin"
    if IS_ICECHUNK_AVAILABLE:
        _DATASET_TYPES["ICECHUNK"] = "icechunk"
    DATASET_TYPE = enum.Enum("DATASET_TYPE", _DATASET_TYPES, type=str)

SUPPORTED_DATASETS = {member.value for member in DATASET_TYPE if member.name != "AUTO"}


def echo_variable_attributes(ds: xarray.Dataset) -> None:
    lines = []
    lines.append("Variable Attributes:")
    for name in sorted_names(ds.variables):
        da = ds.variables[name]
        dims = ", ".join(da.dims)  # type: ignore[arg-type]
        lines.append(f"\t{da.dtype} {name}({dims})")
        for key in sorted_names(da.attrs):
            lines.append(f"\t\t{name}:{key} = {da.attrs[key]}")
    typer.echo("\n".join(lines))


def echo_coordinates(ds: xarray.Dataset) -> None:
    from xarray.core import formatting

    coord_names = sorted_names(ds.coords)
    lines = ["Coordinates:"]
    if coord_names:
        max_name_length = max(len(str(name)) for name in coord_names)
        col_width = max(max_name_length, 7) + 6
        for name in coord_names:
            lines.append(
                formatting.summarize_variable(
                    name,
                    ds.variables[name],
                    col_width=col_width,
                    is_index=name in ds.xindexes,
                )
            )
    else:
        lines.append("    *empty*")
    typer.echo("\n".join(lines))


def echo_global_attributes(ds: xarray.Dataset) -> None:
    lines = []
    lines.append("Global attributes:")
    for key in sorted_names(ds.attrs):
        lines.append(f"\t:{key} = {ds.attrs[key]}")
    typer.echo("\n".join(lines))


def echo_dataset(
    ds: xarray.Dataset,
    dimensions: bool,
    coordinates: bool,
    variables: bool,
    variable_attributes: bool,
    global_attributes: bool,
) -> None:
    if dimensions:
        dimensions_text = ", ".join(f"{key}: {ds.sizes[key]}" for key in sorted_names(ds.sizes))
        typer.echo(f"Dimensions: ({dimensions_text})")
    if coordinates:
        echo_coordinates(ds)
    if variables:
        data_var_names = sorted_names(ds.data_vars)
        typer.echo(ds[data_var_names].data_vars)
    if variable_attributes:
        echo_variable_attributes(ds)
    if global_attributes:
        echo_global_attributes(ds)


def _silence_icechunk_warning() -> None:
    if "ICECHUNK_LOG" not in os.environ:
        import icechunk as ic

        ic.set_logs_filter("warn,icechunk_arrow_object_store=error")


def is_icechunk_repo(path: Path) -> bool:
    import icechunk as ic

    _silence_icechunk_warning()
    return bool(ic.Repository.exists(ic.local_filesystem_storage(str(path))))


def open_icechunk_store(path: Path) -> Any:
    import icechunk as ic

    _silence_icechunk_warning()
    storage = ic.local_filesystem_storage(str(path))
    config = ic.Repository.fetch_config(storage)
    prefixes = (config.virtual_chunk_containers or {}) if config is not None else {}
    # Authorize the recorded local (file://) virtual-chunk containers so that a
    # virtualizarr-backed archive can resolve its references (e.g. to load
    # coordinate values) from the source files. icechunk >=2 wants an explicit
    # no-auth sentinel for local containers; 1.x has no such type and takes None.
    sentinel = getattr(getattr(ic, "credentials", None), "LocalFileSystemAccess", None)
    authorized: dict[str, Any] = {prefix: sentinel for prefix in prefixes if prefix.startswith("file://")}
    repo = ic.Repository.open(storage, authorize_virtual_chunk_access=authorized)
    return repo.readonly_session("main").store


# Xarray can infer the datatype on its own.
# Nevertheless:
# 1. it raises RunTime warnings
# 2. we want to pass extra arguments to `xr.open_dataset()`
# 3. we want to allow the user to override the inferring
# This is why we keep this function
def infer_dataset_type(path: Path) -> DATASET_TYPE:
    if path.suffix in (".grb", ".grib", ".grib2"):
        if IS_GRIB_AVAILABLE:
            dataset_type = DATASET_TYPE.GRIB
        else:
            msg = "GRIB file detected, but GRIB support is not available. Please install 'cfgrib'."
            typer.echo(msg)
            raise typer.Exit(code=1)
    elif path.suffix in (".slf", ".selafin"):
        if IS_SELAFIN_AVAILABLE:
            dataset_type = DATASET_TYPE.SELAFIN
        else:
            msg = "SELAFIN file detected, but SELAFIN support is not available. Please install 'xarray-selafin'."
            typer.echo(msg)
            raise typer.Exit(code=1)
    elif path.is_dir() and IS_ICECHUNK_AVAILABLE and is_icechunk_repo(path):
        dataset_type = DATASET_TYPE.ICECHUNK
    elif path.is_dir() or path.suffix == ".zarr" or path.suffix == ".zip":
        dataset_type = DATASET_TYPE.ZARR
    elif path.suffix in (".tif", ".tiff"):
        dataset_type = DATASET_TYPE.TIFF
    else:
        dataset_type = DATASET_TYPE.NETCDF
    return dataset_type


def get_kwargs(dataset_type: DATASET_TYPE) -> dict[str, Any]:
    open_dataset_kwargs: dict[str, Any] = {}
    if IS_GRIB_AVAILABLE and dataset_type == DATASET_TYPE.GRIB:
        open_dataset_kwargs.update(
            dict(
                engine="cfgrib",
                backend_kwargs={"indexpath": ""},
            )
        )
    elif dataset_type == DATASET_TYPE.ZARR or (
        IS_ICECHUNK_AVAILABLE and dataset_type == DATASET_TYPE.ICECHUNK
    ):
        open_dataset_kwargs.update(
            dict(
                engine="zarr",
                consolidated=False,
            )
        )
    elif dataset_type == DATASET_TYPE.TIFF:
        open_dataset_kwargs.update(
            dict(
                engine="rasterio",
            )
        )
    elif dataset_type == DATASET_TYPE.NETCDF:
        open_dataset_kwargs.update(
            dict(
                engine="netcdf4",
            )
        )
    elif IS_SELAFIN_AVAILABLE and dataset_type == DATASET_TYPE.SELAFIN:
        open_dataset_kwargs.update(
            dict(
                mask_and_scale=None,
                engine="selafin",
            )
        )
    else:
        raise ValueError("WTF??? Unknown Dataset type...")
    return open_dataset_kwargs


def get_filename_or_obj(path: Path, dataset_type: DATASET_TYPE) -> Any:
    if IS_ICECHUNK_AVAILABLE and dataset_type == DATASET_TYPE.ICECHUNK:
        return open_icechunk_store(path)
    if dataset_type == DATASET_TYPE.ZARR and path.suffix == ".zip":
        from zarr.storage import ZipStore

        return ZipStore(path, mode="r")
    return path


def _open_source(source: Any, **kwargs: Any) -> xarray.Dataset:
    import xarray as xr

    # Some NetCDF files have a scalar variable with the same name as a dimension.
    # https://github.com/pydata/xarray/issues/1709#issuecomment-343714896
    drop_variables: list[str] = []
    while True:
        try:
            # Even an empty drop list makes rioxarray lose the close callback.
            return xr.open_dataset(source, **kwargs, drop_variables=drop_variables or None)
        except Exception as exc:
            match = re.search(r"'([^']+)' already exists as a scalar variable", str(exc))
            if not match or match[1] in drop_variables:
                raise
            drop_variables.append(match[1])
            warnings.warn(f"Dropping scalar variable: {match[1]}", RuntimeWarning)


@contextmanager
def open_dataset(
    paths: list[Path], dataset_type: DATASET_TYPE, mask_and_scale: bool
) -> abc.Iterator[xarray.Dataset]:
    import xarray as xr

    if dataset_type == DATASET_TYPE.AUTO:
        dataset_type = infer_dataset_type(paths[0])
        if any(infer_dataset_type(path) != dataset_type for path in paths[1:]):
            raise typer.BadParameter("All paths must have the same dataset type.")

    kwargs = {"mask_and_scale": mask_and_scale, **get_kwargs(dataset_type)}
    if len(paths) > 1:
        if not IS_DASK_AVAILABLE:
            typer.echo("Multiple files require Dask. Please install 'inspectds[multi]'.")
            raise typer.Exit(code=1)
        kwargs["chunks"] = {}

    # Use open_mfdataset's coordinate-based combination, but close each input
    # even if a later file fails to open. Scalar-variable retries are per file.
    with ExitStack() as stack:
        try:
            datasets = []
            for path in paths:
                source = get_filename_or_obj(path, dataset_type)
                if not isinstance(source, Path):
                    stack.callback(source.close)
                datasets.append(stack.enter_context(_open_source(source, **kwargs)))
            ds = (
                datasets[0]
                if len(datasets) == 1
                else xr.combine_by_coords(datasets, combine_attrs="override")
            )
        except Exception as exc:
            typer.echo(f"Couldn't open {dataset_type.value} dataset: {exc}")
            raise typer.Exit(code=33) from exc
        assert isinstance(ds, xr.Dataset)
        yield ds


def version_callback(value: bool) -> None:
    if value:
        version = importlib.metadata.version("inspectds")
        typer.echo(f"inspectds version: {version}")
        raise typer.Exit(code=0)


app = typer.Typer(
    add_completion=False,
    add_help_option=True,
    help=f"Print a dataset's metadata. Supports: {SUPPORTED_DATASETS}",
)


@app.command(no_args_is_help=True)
def inspect_dataset(
    paths: list[Path] = typer.Argument(dir_okay=True, file_okay=True, exists=True, readable=True, help="One or more paths. Multiple datasets are combined by coordinates."),
    dataset_type: DATASET_TYPE = typer.Option(default="auto", help="The dataset type. If 'auto', then it gets inferred from PATH"),
    mask_and_scale: bool = typer.Option(False, help="Whether to mask and scale the dataset"),
    dimensions: bool = typer.Option(default=True, help="Whether to include 'Dimensions' in the output"),
    coordinates: bool = typer.Option(default=True, help="Whether to include 'Coordinates' in the output"),
    variables: bool = typer.Option(default=True, help="Whether to include 'Variables' in the output"),
    variable_attributes: bool = typer.Option(default=False, help="Whether to include the variable attributes in the output"),
    global_attributes: bool = typer.Option(default=False, help="Whether to include the global attributes in the output"),
    full: bool = typer.Option(default=False, help="Display full output. Overrides any other option"),
    load: bool = typer.Option(default=False, help="Load the data from disk. Only use on small datasets"),
    version: bool = typer.Option(False, "--version", help="Display the version", callback=version_callback, is_eager=True),
) -> int:  # fmt: skip
    # Zarr v3 stores that use numcodecs codecs (e.g. blosc/zlib-compressed data, or
    # virtualizarr-backed icechunk archives) emit a ZarrUserWarning on open/read. It
    # is irrelevant when only inspecting metadata, so silence it.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="Numcodecs codecs are not in the Zarr version 3 specification"
        )
        with open_dataset(paths, dataset_type, mask_and_scale) as ds:
            # Make sure that all the coordinates are loaded
            for coord in ds.coords:
                ds[coord].load()

            if load:
                ds.load()

            if full:
                dimensions = coordinates = variables = variable_attributes = global_attributes = True

            echo_dataset(
                ds=ds,
                dimensions=dimensions,
                coordinates=coordinates,
                variables=variables,
                variable_attributes=variable_attributes,
                global_attributes=global_attributes,
            )
    return 0
