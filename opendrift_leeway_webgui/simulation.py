# pylint: disable=too-many-function-args
"""
Wrapper/Helper script for Leeway simulations with OpenDrift.

Use it with the docker container by mounting a directory and copying the file to it:

docker run -it --volume ./simulation:/code/leeway opendrift/opendrift python3 leeway/simulation.py\
    --longitude 11.9545 --latitude 35.2966 --start-time "2022-12-05 03:00" --duration 12
"""

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timedelta

# pylint: disable=import-error
import cartopy.crs as ccrs

# pylint: disable=import-error, disable=no-name-in-module
import copernicusmarine
import matplotlib.pyplot as plt
import numpy as np

# pylint: disable=import-error
from cartopy.mpl import gridliner
from matplotlib import ticker
from matplotlib.collections import LineCollection
from matplotlib.colors import ListedColormap
from opendrift.models.leeway import Leeway
from opendrift.readers import reader_global_landmask
from opendrift.readers.reader_netCDF_CF_generic import Reader

INPUTDIR = "/tmp/code/leeway/input"


def main():  # noqa: C901
    """Run opendrift leeway simulation"""
    parser = argparse.ArgumentParser(description="Simulate drift of object")
    parser.add_argument("--longitude", help="Start longitude of the drifting object", type=float)
    parser.add_argument("--latitude", help="Start latitude of the drifting object", type=float)
    parser.add_argument(
        "--start-time",
        help="Starting time (YYYY-MM-DD HH:MM) of the simulation. Default: Now",
        default=datetime.now().strftime("%Y-%m-%d %H:%M"),
    )
    parser.add_argument(
        "--duration",
        help="Duration of the simulation in hours. Default: 12h.",
        type=int,
        default=12,
    )
    parser.add_argument(
        "--object-type",
        help=(
            "Object type integer ID from https://github.com/OpenDrift/"
            "opendrift/blob/master/opendrift/models/OBJECTPROP.DAT"
        ),
        type=int,
        default=27,
    )
    parser.add_argument("--number", help="Number of drifters simulated.", type=int, default=100)
    parser.add_argument(
        "--radius",
        help=("Radius for distributing drifting particles around the start coordinates in meters."),
        type=int,
        default=1000,
    )
    parser.add_argument("--id", help="ID used for result image name.", default=str(uuid.uuid4()))
    parser.add_argument(
        "--no-web",
        help="Disable fetching simulation data from web.",
        action="store_true",
        default=False,
    )

    args = parser.parse_args()

    simulation = Leeway(loglevel=50)

    local_sources = [
        os.path.join(INPUTDIR, data_file) for data_file in os.listdir(INPUTDIR) if data_file.endswith(".nc")
    ]
    sources = []
    if not args.no_web:
        if os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") not in (
            None,
            "",
            "None",
        ):
            print("Using CMEMS")
            cmems_dataset_ids = [
                "cmems_mod_med_phy-cur_anfc_4.2km_PT15M-i",
                "cmems_mod_glo_phy_anfc_merged-uv_PT1H-i",
                "cmems_obs-wind_glo_phy_nrt_l4_0.125deg_PT1H",
            ]
            print("Using CMEMS datasets:\n - {}".format("\n - ".join(cmems_dataset_ids)))
            readers = []
            for dataset_id in cmems_dataset_ids:
                try:
                    ds = copernicusmarine.open_dataset(dataset_id=dataset_id, chunk_size_limit=0)
                    print(f"Opened {dataset_id}:")
                    print(ds)
                except Exception as exc:
                    print(f"ERROR opening {dataset_id}: {exc}", file=sys.stderr)
                    raise
                readers.append(Reader(ds, name=dataset_id))
            simulation.add_reader(readers)
        else:
            sources += [
                "https://tds.hycom.org/thredds/dodsC/FMRC_ESPC-D-V02_uv3z/FMRC_ESPC-D-V02_uv3z_best.ncd",
            ]
        sources += [
            "https://pae-paha.pacioos.hawaii.edu/thredds/dodsC/ncep_global/NCEP_Global_Atmospheric_Model_best.ncd",
        ]
    sources += local_sources
    print("Using sources:\n - {}".format("\n - ".join(sources)))
    simulation.add_readers_from_list(sources, lazy=False)

    reader_landmask = reader_global_landmask.Reader()
    simulation.add_reader([reader_landmask])

    simulation.seed_elements(
        lon=args.longitude,
        lat=args.latitude,
        time=datetime.strptime(args.start_time, "%Y-%m-%d %H:%M"),
        number=args.number,
        radius=args.radius,
        object_type=args.object_type,
    )

    outfile = os.path.join("/tmp/code", "leeway", "output", args.id)

    ds = simulation.run(duration=timedelta(hours=args.duration), time_step=600, outfile=f"{outfile}.nc")

    # Plotting results
    # OpenDrift stores positions as float32, which is too imprecise for arc second tick labels
    lon = ds["lon"].values.astype(np.float64)
    lat = ds["lat"].values.astype(np.float64)
    lon[lon == 0] = np.nan
    lat[lat == 0] = np.nan

    geojson = trajectories_to_geojson(lon, lat, ds["time"].values, stranded_steps(ds["status"]))

    crs = ccrs.Mercator()  # Mercator projection to have angle true projection
    gcrs = ccrs.PlateCarree(globe=crs.globe)  # PlateCarree for straight lines

    fig = plt.figure(figsize=(8, 8))  # figsize set low to get small files
    ax = plt.axes(projection=crs)

    # base map layer
    ax.add_wms(wms="https://sgx.geodatenzentrum.de/wms_topplus_open", layers=["web"])
    # quote source: Kartendarstellung: © Bundesamt für Kartographie und Geodäsie
    # (2021), Datenquellen:
    # https://gdz.bkg.bund.de/index.php/default/wms-topplusopen-wms-topplus-open.html

    stranded = None
    active = None
    for i in range(lon.shape[0]):
        lon_max_idx = np.where(np.isnan(lon[i, ...]))[0][0] - 1 if np.isnan(lon[i, -1]) else -1
        lat_max_idx = np.where(np.isnan(lat[i, ...]))[0][0] - 1 if np.isnan(lat[i, -1]) else -1

        points = np.array([lon[i, ...], lat[i, ...]]).T.reshape(-1, 1, 2)
        segments = np.concatenate([points[:-1], points[1:]], axis=1)

        lc = LineCollection(segments, cmap="jet", norm=plt.Normalize(0, args.duration), transform=gcrs)
        lc.set_array(np.linspace(0, args.duration, len(segments)))
        lc.set_linewidth(2)
        line = ax.add_collection(lc)

        initial = ax.scatter(
            lon[i, 0],
            lat[i, 0],
            transform=gcrs,
            color="green",
            zorder=100 + i,
            s=15,
            edgecolor="black",
            linewidth=0.5,
        )
        if lon_max_idx > 0:
            stranded = ax.scatter(
                lon[i, lon_max_idx],
                lat[i, lat_max_idx],
                transform=gcrs,
                color="red",
                zorder=100 + i + 1,
                s=15,
                edgecolor="black",
                linewidth=0.5,
            )
        else:
            active = ax.scatter(
                lon[i, lon_max_idx],
                lat[i, lat_max_idx],
                transform=gcrs,
                color="blue",
                zorder=100 + i + 1,
                s=15,
                edgecolor="black",
                linewidth=0.5,
            )

    # print legend for points
    initial.set_label("Initial")
    if stranded is not None:
        stranded.set_label("Stranded")
    if active is not None:
        active.set_label("Active")

    ax.legend(loc="center right", bbox_to_anchor=(0, 0.5))

    # add colorbar with hours
    cbar = fig.colorbar(line, location="bottom")
    cbar.set_label("Hours")

    # set map extent
    x_max = np.nanmax(lon)
    x_min = np.nanmin(lon)
    y_max = np.nanmax(lat)
    y_min = np.nanmin(lat)

    dis_x = (x_max - x_min) * 0.02
    dis_y = (y_max - y_min) * 0.02
    extent = [
        floor_min(x_min - dis_x),
        ceil_min(x_max + dis_x),
        floor_min(y_min - dis_y),
        ceil_min(y_max + dis_y),
    ]
    ax.set_extent(extent)

    # prepare gridlines on good position
    x_step = 1 / 60  # step size for grid lines a line every minute
    x_step_div = 10  # num of zebra stripes between grid lines
    y_step = 1 / 60
    y_step_div = 10

    x_ticks = get_ticks(extent[0], extent[1], x_step)
    y_ticks = get_ticks(extent[2], extent[3], y_step)

    # check if too many grid lines:
    if len(x_ticks) > 100:  # a line every 5 minutes
        x_step = 1 / 12
        x_step_div = 5
        x_ticks = get_ticks(extent[0], extent[1], x_step)
    if len(y_ticks) > 100:
        y_step = 1 / 12
        y_step_div = 5
        y_ticks = get_ticks(extent[2], extent[3], y_step)
    if len(x_ticks) > 100:  # a line every 10 minutes
        x_step = 1 / 6
        x_step_div = 10
        x_ticks = get_ticks(extent[0], extent[1], x_step)
    if len(y_ticks) > 100:
        y_step = 1 / 6
        y_step_div = 10
        y_ticks = get_ticks(extent[2], extent[3], y_step)

    xloc = ticker.FixedLocator(x_ticks)
    yloc = ticker.FixedLocator(y_ticks)

    longitude_formatter = gridliner.LongitudeFormatter(
        dms=True, auto_hide=False, number_format=".0f", seconds_number_format=".0f"
    )
    latitude_formatter = gridliner.LatitudeFormatter(
        dms=True, auto_hide=False, number_format=".0f", seconds_number_format=".0f"
    )

    gl = ax.gridlines(draw_labels=True, linewidth=1, color="gray", alpha=0.5, rotate_labels=True)
    gl.ylocator = yloc
    gl.xlocator = xloc
    # Labels on bottom and right only (set both old and new cartopy attribute names)
    gl.xlabels_top = False
    gl.ylabels_left = False
    gl.top_labels = False
    gl.bottom_labels = True
    gl.left_labels = False
    gl.right_labels = True
    gl.xformatter = longitude_formatter
    gl.yformatter = latitude_formatter

    # add zebra frame
    zebra_x = np.arange(extent[0], extent[1] + x_step / x_step_div, x_step / x_step_div)
    zebra_y = np.arange(extent[2], extent[3] + y_step / y_step_div, y_step / y_step_div)

    if len(zebra_x) > 200 or len(zebra_y) > 200:
        x_step_div = 2
        zebra_x = np.arange(extent[0], extent[1] + x_step / x_step_div, x_step / x_step_div)
        y_step_div = 2
        zebra_y = np.arange(extent[2], extent[3] + y_step / y_step_div, y_step / y_step_div)

    points = np.array([zebra_x, np.zeros_like(zebra_x) + extent[2]]).T.reshape(-1, 1, 2)
    lc = get_zebra_line(points, gcrs)
    line = ax.add_collection(lc)
    points = np.array([zebra_x, np.zeros_like(zebra_x) + extent[3]]).T.reshape(-1, 1, 2)
    lc = get_zebra_line(points, gcrs)
    line = ax.add_collection(lc)
    points = np.array([np.zeros_like(zebra_y) + extent[0], zebra_y]).T.reshape(-1, 1, 2)
    lc = get_zebra_line(points, gcrs)
    line = ax.add_collection(lc)
    points = np.array([np.zeros_like(zebra_y) + extent[1], zebra_y]).T.reshape(-1, 1, 2)
    lc = get_zebra_line(points, gcrs)
    line = ax.add_collection(lc)

    start = datetime.strptime(args.start_time, "%Y-%m-%d %H:%M")
    end = start + timedelta(hours=args.duration)

    plt.title(
        f"Leeway Simulation Object Type: {simulation.leewayprop[args.object_type]['OBJKEY']}\n"
        f" From {start.strftime('%Y-%m-%d %H:%M')} to {end.strftime('%Y-%m-%d %H:%M')} UTC"
    )
    fig.text(
        0,
        0,
        "Kartendarstellung: © Bundesamt für Kartographie und Geodäsie (2021),\nDatenquellen:"
        " https://gdz.bkg.bund.de/index.php/default/wms-topplusopen-wms-topplus-open.html",
        fontsize=8,
    )

    fig.savefig(f"{outfile}.png")
    with open(f"{outfile}.geojson", "w", encoding="utf-8") as fp:
        json.dump(geojson, fp)

    print(f"Success: {outfile}.png written.")


def floor_min(decimal):
    """
    floor funtion for arc minutes
    """
    deg = np.floor(decimal)
    minutes = (decimal - deg) * 60
    minutes = np.floor(minutes)
    return deg + (minutes / 60)


def ceil_min(decimal):
    """
    ceil fnction for arc minutes
    """
    deg = np.floor(decimal)
    minutes = (decimal - deg) * 60
    minutes = np.ceil(minutes)
    return deg + (minutes / 60)


def get_ticks(start, stop, step):
    """
    Get grid line positions between start and stop (both inclusive), rounded to
    whole arc seconds to avoid labels like 43°1′60″ caused by floating point errors

    :param start: first grid line position in degrees
    :type start: float
    :param stop: last grid line position in degrees
    :type stop: float
    :param step: distance between grid lines in degrees
    :type step: float
    :return: grid line positions in degrees
    :rtype: numpy.ndarray
    """
    ticks = np.arange(start, stop + step / 2, step)
    return np.round(ticks * 3600) / 3600


def get_zebra_line(points, gcrs):
    """
    Define a blak/white dashed line for a map frame
    """
    segments = np.concatenate([points[:-1], points[1:]], axis=1)
    cmap = ListedColormap(["k", "w"])
    lc = LineCollection(segments, cmap=cmap, norm=plt.Normalize(0, 1), transform=gcrs)
    array = np.zeros(points.shape[0])
    array[::2] = 1
    lc.set_array(array)
    lc.set_linewidth(4)
    return lc


def stranded_steps(status):
    """
    Determine the time step at which each particle stranded during the simulation.

    :param status: status variable of the simulation result with dimensions (trajectories, time steps)
    :type status: xarray.DataArray
    :return: one time step index per trajectory, -1 if the particle did not strand
    :rtype: numpy.ndarray
    """
    meanings = str(status.attrs.get("flag_meanings", "")).split()
    values = np.atleast_1d(status.attrs.get("flag_values", []))
    if "stranded" not in meanings or len(values) != len(meanings):
        return np.full(status.shape[0], -1)
    is_stranded = status.values == values[meanings.index("stranded")]
    return np.where(is_stranded.any(axis=1), is_stranded.argmax(axis=1), -1)


def iso_time(time):
    """
    Format a time step as ISO 8601 UTC timestamp.

    :param time: time step
    :type time: numpy.datetime64
    :return: timestamp like ``2022-12-05T03:00:00Z``
    :rtype: str
    """
    return f"{np.datetime_as_string(time, unit='s')}Z"


def trajectories_to_geojson(lon, lat, times, stranded):
    """
    Convert particle trajectories to a GeoJSON FeatureCollection of LineStrings.

    Each feature is the trajectory of one particle. The positions are equally spaced
    in time: ``coordinates[i]`` is the particle position ``i * time_step`` seconds
    after ``start_time``. The trajectory ends with the last valid position, e.g. where
    the particle stranded. The ``stranded_time`` property holds the UTC timestamp at
    which the particle stranded, or ``None`` if it was still drifting at the end.

    :param lon: longitudes of shape (trajectories, time steps), NaN where invalid
    :type lon: numpy.ndarray
    :param lat: latitudes of shape (trajectories, time steps), NaN where invalid
    :type lat: numpy.ndarray
    :param times: equally spaced time steps of the simulation
    :type times: numpy.ndarray
    :param stranded: one time step index per trajectory, -1 if the particle did not strand
    :type stranded: numpy.ndarray
    :return: GeoJSON FeatureCollection
    :rtype: dict
    """
    features = []
    if len(times) < 2:
        return {"type": "FeatureCollection", "features": features}
    time_step = float((times[1] - times[0]) / np.timedelta64(1, "s"))
    for lon_row, lat_row, stranded_step in zip(lon, lat, stranded):
        valid = np.isfinite(lon_row) & np.isfinite(lat_row)
        if not valid.any():
            continue
        # Only a run of positions without gaps can be described by a fixed interval
        first = int(valid.argmax())
        gaps = np.flatnonzero(~valid[first:])
        end = first + int(gaps[0]) if gaps.size else len(valid)
        # A LineString needs at least two positions
        if end - first < 2:
            continue
        stranded_time = None
        if stranded_step >= 0:
            stranded_time = iso_time(times[min(max(int(stranded_step), first), end - 1)])
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[float(lo), float(la)] for lo, la in zip(lon_row[first:end], lat_row[first:end])],
                },
                "properties": {
                    "start_time": iso_time(times[first]),
                    "time_step": time_step,
                    "stranded_time": stranded_time,
                },
            }
        )

    return {"type": "FeatureCollection", "features": features}


if __name__ == "__main__":
    main()
