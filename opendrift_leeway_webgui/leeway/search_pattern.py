"""
Search pattern planning for Leeway simulations.

The patterns are calculated from the GeoJSON result of a simulation (see
``trajectories_to_geojson`` in ``simulation.py``). This module is the only implementation
of the calculation: the API serves its results and the search pattern view only draws them.

Units: nautical miles, knots and hours (relative to the first simulation time step).
Positions are projected to a local flat east/north plane around the seeding position.
Angles are mathematical angles (counterclockwise from east) unless stated otherwise.
"""

import bisect
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import numpy as np

logger = logging.getLogger(__name__)

NM_PER_DEGREE = 60
MS_PER_HOUR = 3600000

#: Patterns with more waypoints than this are not planned
MAX_WAYPOINTS = 400

#: Number of corners of the outline of the search area
AREA_OUTLINE_POINTS = 72

#: How often the time of a leg and the search area at that time are calculated from each other
LEG_ITERATIONS = 3

#: Limit of the rotation from one leg to the next: the ends of two neighbouring legs are
#: at most this share of the track spacing closer together or further apart than the spacing
MAX_LEG_ROTATION = 0.25

#: Direction of the legs relative to the long axis of the search area
LADDER_TURNS = {
    # Legs parallel to the long side of the search area
    "parallel-sweep": 0.0,
    # Legs parallel to the short side of the search area
    "creeping-line": math.pi / 2,
}

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

TOO_MANY_LEGS = "Too many legs. Increase the track spacing."
TOO_SLOW_FOR_PATTERN = "The vessel is too slow to sail this pattern."
TOO_SLOW_FOR_OBJECT = "The vessel is too slow to reach the drifting object."
TRACK_TOO_SHORT = "The drift track up to the arrival time is too short."
ALL_STRANDED = "All simulated objects have stranded by the time of the search."


class SearchPatternError(Exception):
    """
    Base class of the errors raised by this module. The message is meant for the user.
    """


class DriftResultError(SearchPatternError):
    """
    The result of a simulation cannot be used to plan search patterns.
    """


class PlanningError(SearchPatternError):
    """
    A pattern cannot be planned for the given vessel and options.
    """


# pylint: disable=too-few-public-methods
class Pattern:
    """
    A type of search pattern.

    :param identifier: The identifier used in the API
    :type identifier: str
    :param name: The name shown to users
    :type name: str
    """

    def __init__(self, identifier, name):
        self.id = identifier
        self.name = name


#: The available patterns in the order in which they are listed
PATTERNS = (
    Pattern("expanding-square", "Expanding square (SS)"),
    Pattern("sector", "Sector search (VS)"),
    Pattern("parallel-sweep", "Parallel sweep (PS)"),
    Pattern("creeping-line", "Creeping line (CS)"),
    Pattern("track-line", "Track line (TS)"),
)


# pylint: disable=too-few-public-methods
class Vessel:
    """
    The search vessel at the time of its last known position.

    :param x: Position east of the model origin in nautical miles
    :type x: float
    :param y: Position north of the model origin in nautical miles
    :type y: float
    :param t: Time of the position in hours after the start of the simulation
    :type t: float
    :param speed: Speed in knots
    :type speed: float
    """

    def __init__(self, x, y, t, speed):
        self.x = x
        self.y = y
        self.t = t
        self.speed = speed


# pylint: disable=too-few-public-methods
class Options:
    """
    The options of a search.

    :param spacing: Distance between the legs in nautical miles
    :type spacing: float
    :param sweep_width: Sweep width in nautical miles, only used for the swept share
    :type sweep_width: float
    :param containment: Share (between 0 and 1) of the simulated positions covered by the search area
    :type containment: float
    """

    def __init__(self, spacing, sweep_width, containment):
        self.spacing = spacing
        self.sweep_width = sweep_width
        self.containment = containment


# pylint: disable=too-few-public-methods,too-many-instance-attributes
class DriftModel:
    """
    Particle positions of a simulation on a common time grid. Use :func:`parse_geojson`
    or :func:`load_model` to create it.
    """

    def __init__(self):
        #: Time of the first time step in milliseconds since the epoch
        self.t0 = 0
        #: Hours after ``t0`` of each time step
        self.hours = []
        #: Longitude of the origin of the local plane
        self.lon0 = 0.0
        #: Latitude of the origin of the local plane
        self.lat0 = 0.0
        #: Nautical miles per degree of longitude at the origin
        self.kx = 1.0
        #: Positions east of the origin, shape (particles, time steps)
        self.px = np.empty((0, 0))
        #: Positions north of the origin, shape (particles, time steps)
        self.py = np.empty((0, 0))
        #: Hours from which each particle is no longer afloat, infinite if it drifts until the end
        self.afloat_until = np.empty(0)
        #: Mean position (datum) of the particles afloat at each time step
        self.mean_x = []
        #: Mean position (datum) of the particles afloat at each time step
        self.mean_y = []

    @property
    def end_hours(self):
        """
        :return: The length of the simulation in hours
        :rtype: float
        """
        return self.hours[-1]

    def project(self, lon, lat):
        """
        :param lon: Longitude in degrees
        :type lon: float
        :param lat: Latitude in degrees
        :type lat: float
        :return: Position on the local plane in nautical miles
        :rtype: tuple
        """
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * NM_PER_DEGREE

    def unproject(self, x, y):
        """
        :param x: Position east of the origin in nautical miles
        :type x: float
        :param y: Position north of the origin in nautical miles
        :type y: float
        :return: Longitude and latitude in degrees
        :rtype: tuple
        """
        return self.lon0 + x / self.kx, self.lat0 + y / NM_PER_DEGREE

    def hours_at(self, time):
        """
        :param time: A point in time
        :type time: ~datetime.datetime
        :return: Hours after the start of the simulation
        :rtype: float
        """
        return ((time - EPOCH) / timedelta(milliseconds=1) - self.t0) / MS_PER_HOUR

    def iso_time(self, hours):
        """
        :param hours: Hours after the start of the simulation
        :type hours: float
        :return: UTC timestamp like ``2022-12-05T03:00:00Z``
        :rtype: str
        """
        return iso_time(self.t0 + hours * MS_PER_HOUR)


# pylint: disable=too-few-public-methods,too-many-instance-attributes
class Plan:
    """
    A planned search pattern, see :func:`plan`.
    """

    def __init__(self, pattern, vessel, points):
        #: The type of the pattern
        self.pattern = pattern
        #: The vessel the pattern was planned for
        self.vessel = vessel
        #: Waypoints over ground as (x, y, hours), starting with the commence search point
        self.points = points
        #: Time for which the particles and the search area are representative
        self.t_reference = 0.0
        #: Result of :func:`cloud_stats` at the reference time
        self.stats = None
        #: Half axes (a, b) of the search area, None for patterns without search area
        self.area = None
        #: Number of standard deviations covered by the search area
        self.sigmas = 0.0
        #: Share of the particles afloat which the vessel passes within half the sweep width
        self.swept = 0.0
        #: The simulation has to reach at least this far (hours) for the plan to be reliable
        self.required_hours = 0.0

    @property
    def t_start(self):
        """
        :return: Hours at which the vessel is at the commence search point
        :rtype: float
        """
        return self.points[0][2]

    @property
    def t_end(self):
        """
        :return: Hours at which the search is completed
        :rtype: float
        """
        return self.points[-1][2]

    @property
    def length(self):
        """
        :return: Length of the search track over ground in nautical miles
        :rtype: float
        """
        return path_length(self.points)


# ── Model ────────────────────────────────────────────────────────


def iso_time(milliseconds):
    """
    :param milliseconds: Milliseconds since the epoch
    :type milliseconds: float
    :return: UTC timestamp like ``2022-12-05T03:00:00Z``, fractions of a second are cut off
    :rtype: str
    """
    time = EPOCH + timedelta(seconds=int(milliseconds) // 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    """
    :param value: ISO 8601 timestamp, UTC is assumed if it has no time zone
    :type value: str
    :return: Milliseconds since the epoch, None if the value is not a timestamp
    :rtype: int
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed - EPOCH) // timedelta(milliseconds=1)


def track_times(properties, count):
    """
    Times of the positions of a trajectory and the time at which it stranded. The positions
    are ``time_step`` seconds apart, starting at ``start_time``.

    :param properties: The properties of the GeoJSON feature
    :type properties: dict
    :param count: The number of positions of the trajectory
    :type count: int
    :return: Times in milliseconds and the stranding time (None if the particle did not
             strand), or None if the feature has no usable times
    :rtype: tuple
    """
    start = parse_time(properties.get("start_time"))
    try:
        step = float(properties.get("time_step")) * 1000
    except (TypeError, ValueError):
        return None
    if count == 0 or start is None or not math.isfinite(step) or step <= 0:
        return None
    milliseconds = [math.floor(start + k * step + 0.5) for k in range(count)]
    stranded = None
    if isinstance(properties.get("stranded_time"), str):
        stranded = parse_time(properties["stranded_time"])
        if stranded is None:
            stranded = milliseconds[-1]
    return milliseconds, stranded


def fill_gaps(values):
    """
    Replace missing values by the previous value, or by the first value at the beginning.

    :param values: Values with NaN where they are missing
    :type values: numpy.ndarray
    :return: The values without gaps
    :rtype: numpy.ndarray
    """
    valid = ~np.isnan(values)
    source = np.maximum.accumulate(np.where(valid, np.arange(len(values)), 0))
    filled = values[source]
    first = int(valid.argmax())
    filled[:first] = values[first]
    return filled


def read_tracks(geojson):
    """
    :param geojson: The parsed GeoJSON result of a simulation
    :type geojson: dict
    :return: The trajectories with usable times, each as tuple of the times in milliseconds,
             the coordinates and the stranding time (None if the particle did not strand)
    :rtype: list
    """
    if (
        not isinstance(geojson, dict)
        or geojson.get("type") != "FeatureCollection"
        or not isinstance(geojson.get("features"), list)
    ):
        return []
    tracks = []
    for feature in geojson["features"]:
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        if (
            not isinstance(geometry, dict)
            or geometry.get("type") != "LineString"
            or not isinstance(geometry.get("coordinates"), list)
        ):
            continue
        times = track_times(feature.get("properties") or {}, len(geometry["coordinates"]))
        if times is None:
            continue
        coordinates = np.asarray(geometry["coordinates"], dtype=float)
        tracks.append((times[0], coordinates, times[1]))
    return tracks


# pylint: disable=too-many-locals
def parse_geojson(geojson):
    """
    Convert the simulation GeoJSON into particle positions on a common time grid.
    A particle is afloat until it strands or its trajectory ends before the simulation
    does. Up to that time it is part of the pattern calculation like any other particle.
    From then on it stays at its last position for display but is left out.

    :param geojson: The parsed GeoJSON result of a simulation
    :type geojson: dict
    :raises DriftResultError: If the result has no time steps or is too short
    :return: The model of the drift
    :rtype: DriftModel
    """
    tracks = read_tracks(geojson)
    if not tracks:
        raise DriftResultError(
            "The result of this simulation does not contain time steps. "
            "Run the simulation again to plan search patterns."
        )
    grid = sorted({value for milliseconds, _, _ in tracks for value in milliseconds})
    if len(grid) < 2:
        raise DriftResultError("The simulation is too short to plan search patterns.")
    index_of = {value: index for index, value in enumerate(grid)}

    model = DriftModel()
    for _, coordinates, _ in tracks:
        model.lon0 += coordinates[0, 0] / len(tracks)
        model.lat0 += coordinates[0, 1] / len(tracks)
    model.t0 = grid[0]
    model.hours = [(value - grid[0]) / MS_PER_HOUR for value in grid]
    model.kx = NM_PER_DEGREE * math.cos(model.lat0 * math.pi / 180)
    model.px = np.full((len(tracks), len(grid)), np.nan)
    model.py = np.full((len(tracks), len(grid)), np.nan)
    model.afloat_until = np.full(len(tracks), np.inf)
    for row, (milliseconds, coordinates, stranded) in enumerate(tracks):
        columns = [index_of[value] for value in milliseconds]
        model.px[row, columns], model.py[row, columns] = model.project(coordinates[:, 0], coordinates[:, 1])
        model.px[row] = fill_gaps(model.px[row])
        model.py[row] = fill_gaps(model.py[row])
        last = milliseconds[-1]
        until = math.inf
        if stranded is not None:
            until = min(stranded, last)
        elif last < grid[-1]:
            until = last
        model.afloat_until[row] = (until - grid[0]) / MS_PER_HOUR

    # The datum is the mean of the particles afloat. If none is left, it stays where it was.
    afloat = np.asarray(model.hours)[np.newaxis, :] < model.afloat_until[:, np.newaxis]
    counts = afloat.sum(axis=0)
    sum_x = np.where(afloat, model.px, 0).sum(axis=0)
    sum_y = np.where(afloat, model.py, 0).sum(axis=0)
    for i, count in enumerate(counts):
        if count > 0:
            model.mean_x.append(float(sum_x[i] / count))
            model.mean_y.append(float(sum_y[i] / count))
        elif i > 0:
            model.mean_x.append(model.mean_x[-1])
            model.mean_y.append(model.mean_y[-1])
        else:
            model.mean_x.append(float(model.px[:, 0].mean()))
            model.mean_y.append(float(model.py[:, 0].mean()))
    return model


@lru_cache(maxsize=16)
def _load_model(path, modified):  # pylint: disable=unused-argument
    """
    :param path: The path of the GeoJSON file
    :type path: str
    :param modified: The modification time of the file, to notice changed files
    :type modified: int
    :return: The model of the drift
    :rtype: DriftModel
    """
    try:
        with open(path, encoding="utf-8") as file:
            geojson = json.load(file)
    except ValueError as exc:
        raise DriftResultError("The simulation result could not be read.") from exc
    return parse_geojson(geojson)


def load_model(path):
    """
    Read the GeoJSON result of a simulation. The models of the files read last are kept
    in memory, as the patterns of a simulation are usually requested many times in a row.

    :param path: The path of the GeoJSON file
    :type path: str
    :raises FileNotFoundError: If the file does not exist
    :raises DriftResultError: If the result cannot be used to plan search patterns
    :return: The model of the drift, which must not be modified
    :rtype: DriftModel
    """
    return _load_model(str(path), os.stat(path).st_mtime_ns)


def locate(model, t):
    """
    Find the time step interval containing t. Times outside the simulation are clamped.

    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :return: The index of the time step before t and the fraction of the interval at t
    :rtype: tuple
    """
    hours = model.hours
    if t <= hours[0]:
        return 0, 0.0
    if t >= hours[-1]:
        return len(hours) - 2, 1.0
    low = bisect.bisect_right(hours, t) - 1
    return low, (t - hours[low]) / (hours[low + 1] - hours[low])


def datum_at(model, t):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :return: Mean position (datum) of the particles afloat at time t
    :rtype: tuple
    """
    i, fraction = locate(model, t)
    return (
        model.mean_x[i] + (model.mean_x[i + 1] - model.mean_x[i]) * fraction,
        model.mean_y[i] + (model.mean_y[i + 1] - model.mean_y[i]) * fraction,
    )


def positions_at(model, t):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :return: The x and the y coordinates of all particles at time t
    :rtype: tuple
    """
    i, fraction = locate(model, t)
    return (
        model.px[:, i] + (model.px[:, i + 1] - model.px[:, i]) * fraction,
        model.py[:, i] + (model.py[:, i + 1] - model.py[:, i]) * fraction,
    )


def particles_at(model, t, afloat=True):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :param afloat: Whether to return the particles still afloat at time t, or those which
                   stranded (or otherwise left the simulation) by then
    :type afloat: bool
    :return: The x and the y coordinates of the particles
    :rtype: tuple
    """
    x, y = positions_at(model, t)
    chosen = (t < model.afloat_until) == afloat
    return x[chosen], y[chosen]


def cloud_stats(model, t):
    """
    Mean, standard deviations along the principal axes and orientation of the particles afloat.

    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :return: Dictionary with ``mean``, ``sigma1``, ``sigma2`` and ``theta``,
             None if no particle is afloat at time t
    :rtype: dict
    """
    x, y = particles_at(model, t)
    if len(x) == 0:
        return None
    mean_x = float(x.mean())
    mean_y = float(y.mean())
    sxx = float(((x - mean_x) ** 2).mean())
    syy = float(((y - mean_y) ** 2).mean())
    sxy = float(((x - mean_x) * (y - mean_y)).mean())
    half = (sxx + syy) / 2
    delta = math.sqrt(((sxx - syy) / 2) ** 2 + sxy**2)
    return {
        "mean": (mean_x, mean_y),
        "sigma1": math.sqrt(max(half + delta, 0)),
        "sigma2": math.sqrt(max(half - delta, 0)),
        "theta": 0.5 * math.atan2(2 * sxy, sxx - syy),
    }


def drift_direction(model, t, fallback):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :param fallback: The direction to return if the datum does not move
    :type fallback: float
    :return: Direction in which the datum drifts at time t
    :rtype: float
    """
    before = datum_at(model, t - 0.25)
    after = datum_at(model, t + 0.25)
    if math.hypot(after[0] - before[0], after[1] - before[1]) < 1e-6:
        return fallback
    return math.atan2(after[1] - before[1], after[0] - before[0])


# ── Vessel movement ──────────────────────────────────────────────


def intercept(origin, t_start, target, speed):
    """
    Time at which a vessel leaving ``origin`` at ``t_start`` with ``speed`` meets a moving
    target. Solves ``|target(t) - origin| = speed * (t - t_start)``.

    :param origin: The position (x, y) of the vessel at ``t_start``
    :type origin: tuple
    :param t_start: Hours after the start of the simulation
    :type t_start: float
    :param target: Function returning the position (x, y) of the target at a time
    :type target: collections.abc.Callable
    :param speed: The speed of the vessel in knots
    :type speed: float
    :return: Hours after the start of the simulation, None if the target is not reached
    :rtype: float
    """
    t = t_start
    for _ in range(200):
        point = target(t)
        arrival = t_start + math.hypot(point[0] - origin[0], point[1] - origin[1]) / speed
        if not math.isfinite(arrival) or arrival - t_start > 1000:
            return None
        if abs(arrival - t) < 1e-6:
            return arrival
        t = arrival
    return None


def sail(model, vessel, waypoints):
    """
    Sail the waypoints one after another.

    :param model: The model of the drift
    :type model: DriftModel
    :param vessel: The search vessel
    :type vessel: Vessel
    :param waypoints: Waypoints (x, y, fixed). They are offsets to the drifting datum
                      unless they are ``fixed`` (ground coordinates).
    :type waypoints: list
    :raises PlanningError: If the vessel is too slow to reach a waypoint
    :return: The waypoints over ground with their arrival times as (x, y, hours)
    :rtype: list
    """
    position = (vessel.x, vessel.y)
    t = vessel.t
    points = []
    for x, y, fixed in waypoints:
        if fixed:

            def target(time, x=x, y=y):
                return x, y

        else:

            def target(time, x=x, y=y):
                datum = datum_at(model, time)
                return datum[0] + x, datum[1] + y

        arrival = intercept(position, t, target, vessel.speed)
        if arrival is None:
            raise PlanningError(TOO_SLOW_FOR_PATTERN)
        position = target(arrival)
        t = arrival
        points.append((position[0], position[1], t))
    return points


# ── Pattern geometry (offsets to the datum) ──────────────────────


def sector_pattern(radius, drift):
    """
    Sector search (VS): three passes through the datum, all turns 120° to starboard.

    :param radius: The radius of the search area in nautical miles
    :type radius: float
    :param drift: The direction of the first leg
    :type drift: float
    :return: The variants of the pattern, each a list of waypoints (x, y, fixed)
    :rtype: list
    """
    waypoints = [(0.0, 0.0, False)]
    for degrees in (0, 60, 240, 300, 120, 180):
        angle = drift - degrees * math.pi / 180
        waypoints.append((radius * math.cos(angle), radius * math.sin(angle), False))
    waypoints.append((0.0, 0.0, False))
    return [waypoints]


def expanding_square_pattern(radius, spacing, drift):
    """
    Expanding square (SS): legs S, S, 2S, 2S, ... turning to starboard.

    :param radius: Half the width of the search area in nautical miles
    :type radius: float
    :param spacing: The distance between the legs in nautical miles
    :type spacing: float
    :param drift: The direction of the first leg
    :type drift: float
    :raises PlanningError: If the pattern has too many legs
    :return: The variants of the pattern, each a list of waypoints (x, y, fixed)
    :rtype: list
    """
    rounds = max(1, math.ceil(2 * radius / spacing))
    if 2 * rounds + 2 > MAX_WAYPOINTS:
        raise PlanningError(TOO_MANY_LEGS)
    lengths = [k for k in range(1, rounds + 1) for _ in range(2)] + [rounds]
    waypoints = [(0.0, 0.0, False)]
    heading = drift
    x = y = 0.0
    for length in lengths:
        x += length * spacing * math.cos(heading)
        y += length * spacing * math.sin(heading)
        waypoints.append((x, y, False))
        heading -= math.pi / 2
    return [waypoints]


def ladder_frame(model, t, sigmas, spacing, turn, previous=None):
    """
    The rectangle around the search area which a ladder of parallel legs has to cover at
    time t. The legs follow the long axis of the search area as it turns, but only by a
    limited angle from one leg to the next. The rectangle always contains the search area,
    also if the legs lag behind its orientation.

    :param model: The model of the drift
    :type model: DriftModel
    :param t: Hours after the start of the simulation
    :type t: float
    :param sigmas: The number of standard deviations covered by the search area
    :type sigmas: float
    :param spacing: The distance between the legs in nautical miles
    :type spacing: float
    :param turn: The direction of the legs relative to the long axis of the search area
    :type turn: float
    :param previous: The frame of the previous leg, None for the first leg
    :type previous: tuple
    :return: The direction of the legs and half the rectangle sides along and across the
             legs in nautical miles, None if no particle is afloat at time t
    :rtype: tuple
    """
    stats = cloud_stats(model, t)
    if stats is None:
        return None
    angle = stats["theta"] + turn
    if previous is not None:
        # An axis has no direction, so it never turns by more than a quarter of a circle
        change = (angle - previous[0] + math.pi / 2) % math.pi - math.pi / 2
        limit = MAX_LEG_ROTATION * spacing / previous[1]
        angle = previous[0] + min(max(change, -limit), limit)
    cos = math.cos(angle - stats["theta"])
    sin = math.sin(angle - stats["theta"])
    half_a = sigmas * stats["sigma1"]
    half_b = sigmas * stats["sigma2"]
    return (
        angle,
        max(math.hypot(half_a * cos, half_b * sin), spacing / 2),
        max(math.hypot(half_a * sin, half_b * cos), spacing / 2),
    )


# pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
def sail_ladder(model, vessel, t_arrival, sigmas, spacing, turn, flip_u=1, flip_v=1):
    """
    Sail a ladder of parallel legs across the search area. The search area grows, turns
    and drifts during the search, so every leg is planned for the search area at the time
    at which it is sailed: its length and direction follow the area at that time. The
    distance to the previous leg takes into account that the objects which have not been
    passed yet spread out with the area.

    :param model: The model of the drift
    :type model: DriftModel
    :param vessel: The search vessel
    :type vessel: Vessel
    :param t_arrival: Hours at which the vessel could reach the datum, as first estimate
                      of the time of the first leg
    :type t_arrival: float
    :param sigmas: The number of standard deviations covered by the search area
    :type sigmas: float
    :param spacing: The distance between the legs in nautical miles
    :type spacing: float
    :param turn: The direction of the legs relative to the long axis of the search area
    :type turn: float
    :param flip_u: 1 or -1, the end of the first leg at which the search starts
    :type flip_u: int
    :param flip_v: 1 or -1, the side of the search area on which the search starts
    :type flip_v: int
    :raises PlanningError: If the pattern has too many legs, the vessel is too slow or
                           no particle is afloat
    :return: The waypoints over ground with their arrival times as (x, y, hours)
    :rtype: list
    """
    points = []
    position = vessel
    frame = None
    estimate = t_arrival
    side = -flip_u
    # Share of the width of the search area (from -1 to 1) up to which it has been searched
    searched = -1.0
    while searched < 1 - 1e-9:
        if len(points) + 2 > MAX_WAYPOINTS:
            raise PlanningError(TOO_MANY_LEGS)
        leg = None
        for _ in range(LEG_ITERATIONS):
            candidate = ladder_frame(model, estimate, sigmas, spacing, turn, frame)
            if candidate is None:
                break
            angle, along, across = candidate
            half_leg = max(along - spacing / 2, spacing / 4)
            # Half the spacing beyond the searched part, but not outside of the search area
            v = min(searched * across + spacing / 2, across - spacing / 2)
            waypoints = [
                (
                    u * math.cos(angle) - flip_v * v * math.sin(angle),
                    u * math.sin(angle) + flip_v * v * math.cos(angle),
                    False,
                )
                for u in (side * half_leg, -side * half_leg)
            ]
            leg = (candidate, v, sail(model, position, waypoints))
            estimate = (leg[2][0][2] + leg[2][1][2]) / 2
        if leg is None:
            if not points:
                raise PlanningError(ALL_STRANDED)
            # Nothing is afloat any more, so the search ends here
            break
        frame, v, sailed = leg
        points += sailed
        searched = (v + spacing / 2) / frame[2]
        position = Vessel(sailed[-1][0], sailed[-1][1], sailed[-1][2], vessel.speed)
        estimate = position.t
        side = -side
    return points


def plan_ladder(model, vessel, t_arrival, sigmas, spacing, turn):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param vessel: The search vessel
    :type vessel: Vessel
    :param t_arrival: Hours at which the vessel could reach the datum
    :type t_arrival: float
    :param sigmas: The number of standard deviations covered by the search area
    :type sigmas: float
    :param spacing: The distance between the legs in nautical miles
    :type spacing: float
    :param turn: The direction of the legs relative to the long axis of the search area
    :type turn: float
    :raises PlanningError: If the pattern cannot be planned
    :return: The waypoints (x, y, hours) of the ladder which is completed first, out of
             the four ladders starting in each corner of the search area
    :rtype: list
    """
    points = None
    for flip_u in (1, -1):
        for flip_v in (1, -1):
            candidate = sail_ladder(model, vessel, t_arrival, sigmas, spacing, turn, flip_u, flip_v)
            if points is None or candidate[-1][2] < points[-1][2]:
                points = candidate
    return points


def build_pattern(pattern, area, drift, spacing):
    """
    :param pattern: The type of the pattern, an expanding square or a sector search
    :type pattern: Pattern
    :param area: The half axes (a, b) of the search area in nautical miles
    :type area: tuple
    :param drift: The direction in which the datum drifts
    :type drift: float
    :param spacing: The distance between the legs in nautical miles
    :type spacing: float
    :raises PlanningError: If the pattern has too many legs
    :return: The variants of the pattern, each a list of waypoints (x, y, fixed)
    :rtype: list
    """
    if pattern.id == "expanding-square":
        return expanding_square_pattern(area[0], spacing, drift)
    if pattern.id == "sector":
        return sector_pattern(area[0], drift)
    raise ValueError(f"Pattern {pattern.id} is not built around the datum")


def simplify(points, tolerance):
    """
    Simplify a polyline (Douglas-Peucker).

    :param points: The points (x, y) of the line
    :type points: list
    :param tolerance: The largest distance by which the result may deviate from the line
    :type tolerance: float
    :return: The remaining points
    :rtype: list
    """
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    sections = [(0, len(points) - 1)]
    while sections:
        start, end = sections.pop()
        first = points[start]
        last = points[end]
        length = math.hypot(last[0] - first[0], last[1] - first[1])
        worst = 0
        index = start
        for i in range(start + 1, end):
            if length < 1e-9:
                distance = math.hypot(points[i][0] - first[0], points[i][1] - first[1])
            else:
                distance = (
                    abs(
                        (last[0] - first[0]) * (first[1] - points[i][1])
                        - (first[0] - points[i][0]) * (last[1] - first[1])
                    )
                    / length
                )
            if distance > worst:
                worst = distance
                index = i
        if worst > tolerance:
            keep[index] = True
            sections.append((start, index))
            sections.append((index, end))
    return [point for point, kept in zip(points, keep) if kept]


def offset_line(points, offset):
    """
    Shift a polyline sideways.

    :param points: The points (x, y) of the line
    :type points: list
    :param offset: The distance in nautical miles, positive to port of the direction of travel
    :type offset: float
    :return: Waypoints (x, y, fixed) over ground
    :rtype: list
    """
    shifted = []
    for i, point in enumerate(points):
        previous = points[max(i - 1, 0)]
        following = points[min(i + 1, len(points) - 1)]
        length = math.hypot(following[0] - previous[0], following[1] - previous[1]) or 1
        shifted.append(
            (
                point[0] - (following[1] - previous[1]) / length * offset,
                point[1] + (following[0] - previous[0]) / length * offset,
                True,
            )
        )
    return shifted


def track_line_waypoints(model, t_arrival, spacing):
    """
    Track line search (TS): from the present datum back along the simulated mean
    drift track to the seeding position and return on the other side of the track.

    :param model: The model of the drift
    :type model: DriftModel
    :param t_arrival: Hours at which the vessel reaches the datum
    :type t_arrival: float
    :param spacing: The distance between the two legs in nautical miles
    :type spacing: float
    :raises PlanningError: If the drift track is too short or the pattern has too many legs
    :return: Waypoints (x, y, fixed) over ground
    :rtype: list
    """
    track = [datum_at(model, t_arrival)]
    for i in range(locate(model, t_arrival)[0], -1, -1):
        track.append((model.mean_x[i], model.mean_y[i]))
    line = simplify(track, spacing / 4)
    if path_length(line) < spacing / 2:
        raise PlanningError(TRACK_TOO_SHORT)
    if 2 * len(line) > MAX_WAYPOINTS:
        raise PlanningError(TOO_MANY_LEGS)
    return offset_line(line, spacing / 2) + offset_line(line, -spacing / 2)[::-1]


# ── Evaluation ───────────────────────────────────────────────────


def distance_to_origin(ax, ay, bx, by):
    """
    :param ax: The x coordinates of the starts of the lines
    :type ax: numpy.ndarray
    :param ay: The y coordinates of the starts of the lines
    :type ay: numpy.ndarray
    :param bx: The x coordinates of the ends of the lines
    :type bx: numpy.ndarray
    :param by: The y coordinates of the ends of the lines
    :type by: numpy.ndarray
    :return: Smallest distance of each straight line from a to b to the origin
    :rtype: numpy.ndarray
    """
    dx = bx - ax
    dy = by - ay
    squared = dx * dx + dy * dy
    with np.errstate(divide="ignore", invalid="ignore"):
        fraction = np.where(squared < 1e-12, 0, np.clip(-(ax * dx + ay * dy) / squared, 0, 1))
    return np.hypot(ax + fraction * dx, ay + fraction * dy)


def swept_share(model, points, sweep_width):
    """
    Share of the particles afloat at the start of the search that come within half the
    sweep width of the vessel while it sails the search legs. Vessel and particles both
    move. A particle that strands during the search can only be found before it strands.

    :param model: The model of the drift
    :type model: DriftModel
    :param points: The waypoints over ground with their arrival times as (x, y, hours)
    :type points: list
    :param sweep_width: The sweep width in nautical miles
    :type sweep_width: float
    :return: Share between 0 and 1
    :rtype: float
    """
    afloat = int(np.count_nonzero(points[0][2] < model.afloat_until))
    if afloat == 0:
        return 0.0
    closest = np.full(len(model.afloat_until), np.inf)
    for start, end in zip(points, points[1:]):
        # The particles move along straight lines between the time steps of the simulation
        inner = model.hours[bisect.bisect_right(model.hours, start[2]) : bisect.bisect_left(model.hours, end[2])]
        previous = None
        for t in [start[2], *inner, end[2]]:
            fraction = (t - start[2]) / (end[2] - start[2]) if end[2] > start[2] else 0
            x, y = positions_at(model, t)
            relative = (
                t,
                x - (start[0] + (end[0] - start[0]) * fraction),
                y - (start[1] + (end[1] - start[1]) * fraction),
            )
            if previous is not None:
                distance = distance_to_origin(previous[1], previous[2], relative[1], relative[2])
                distance[previous[0] >= model.afloat_until] = np.inf
                np.minimum(closest, distance, out=closest)
            previous = relative
    return int(np.count_nonzero(closest <= sweep_width / 2)) / afloat


def path_length(points):
    """
    :param points: Points whose first two items are x and y
    :type points: list
    :return: The length of the line through the points
    :rtype: float
    """
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))


def get_pattern(pattern_id):
    """
    :param pattern_id: The identifier of a pattern
    :type pattern_id: str
    :raises KeyError: If there is no such pattern
    :return: The type of the pattern
    :rtype: Pattern
    """
    for pattern in PATTERNS:
        if pattern.id == pattern_id:
            return pattern
    raise KeyError(pattern_id)


def plan(model, vessel, options, pattern):
    """
    Plan one pattern.

    :param model: The model of the drift
    :type model: DriftModel
    :param vessel: The search vessel
    :type vessel: Vessel
    :param options: The options of the search
    :type options: Options
    :param pattern: The type of the pattern
    :type pattern: Pattern
    :raises PlanningError: If the pattern cannot be planned
    :return: The planned track with its times
    :rtype: Plan
    """
    t_arrival = intercept((vessel.x, vessel.y), vessel.t, lambda time: datum_at(model, time), vessel.speed)
    if t_arrival is None:
        raise PlanningError(TOO_SLOW_FOR_OBJECT)

    # The search area contains the requested share of a normal distribution fitted to the particles
    sigmas = math.sqrt(-2 * math.log(1 - options.containment))
    t_reference = t_arrival
    area = None

    if pattern.id == "track-line":
        # These waypoints are fixed over ground
        points = sail(model, vessel, track_line_waypoints(model, t_arrival, options.spacing))
        required_hours = t_arrival
    elif pattern.id in LADDER_TURNS:
        # Every leg is planned for the search area at the time at which it is sailed
        points = plan_ladder(model, vessel, t_arrival, sigmas, options.spacing, LADDER_TURNS[pattern.id])
        t_reference = (points[0][2] + points[-1][2]) / 2
        stats = cloud_stats(model, t_reference)
        if stats is None:
            raise PlanningError(ALL_STRANDED)
        area = (
            max(sigmas * stats["sigma1"], options.spacing / 2),
            max(sigmas * stats["sigma2"], options.spacing / 2),
        )
        required_hours = points[-1][2]
    else:
        # The area depends on the time of the search and vice versa, so iterate a few times
        for _ in range(3):
            stats = cloud_stats(model, t_reference)
            if stats is None:
                raise PlanningError(ALL_STRANDED)
            area = (
                max(sigmas * stats["sigma1"], options.spacing / 2),
                max(sigmas * stats["sigma2"], options.spacing / 2),
            )
            drift = drift_direction(model, t_reference, stats["theta"])
            points = None
            for waypoints in build_pattern(pattern, area, drift, options.spacing):
                candidate = sail(model, vessel, waypoints)
                if points is None or candidate[-1][2] < points[-1][2]:
                    points = candidate
            t_reference = (points[0][2] + points[-1][2]) / 2
        required_hours = points[-1][2]

    result = Plan(pattern, vessel, points)
    result.t_reference = t_reference
    result.stats = cloud_stats(model, t_reference)
    if result.stats is None:
        raise PlanningError(ALL_STRANDED)
    result.area = area
    result.sigmas = sigmas
    result.swept = swept_share(model, points, options.sweep_width)
    result.required_hours = required_hours
    return result


# ── Results for the API ──────────────────────────────────────────


def waypoint_name(index):
    """
    :param index: The index of a waypoint of a plan
    :type index: int
    :return: The name of the waypoint, ``CSP`` for the commence search point
    :rtype: str
    """
    return "CSP" if index == 0 else f"WP{index:02d}"


def area_outline(model, result):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param result: A planned pattern
    :type result: Plan
    :return: The outline of the search area as GeoJSON polygon, None if the pattern has none
    :rtype: dict
    """
    if result.area is None:
        return None
    theta = result.stats["theta"]
    ring = []
    for k in range(AREA_OUTLINE_POINTS):
        angle = k / AREA_OUTLINE_POINTS * 2 * math.pi
        u = result.sigmas * result.stats["sigma1"] * math.cos(angle)
        v = result.sigmas * result.stats["sigma2"] * math.sin(angle)
        lon, lat = model.unproject(
            result.stats["mean"][0] + u * math.cos(theta) - v * math.sin(theta),
            result.stats["mean"][1] + u * math.sin(theta) + v * math.cos(theta),
        )
        ring.append([round(lon, 6), round(lat, 6)])
    ring.append(ring[0])
    return {"type": "Polygon", "coordinates": [ring]}


def describe_plan(model, result):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param result: A planned pattern
    :type result: Plan
    :return: The plan in geographic coordinates and UTC, ready to be serialized
    :rtype: dict
    """
    waypoints = []
    previous = (result.vessel.x, result.vessel.y)
    for index, point in enumerate(result.points):
        lon, lat = model.unproject(point[0], point[1])
        distance = math.hypot(point[0] - previous[0], point[1] - previous[1])
        course = math.degrees(math.atan2(point[0] - previous[0], point[1] - previous[1])) % 360
        waypoints.append(
            {
                "name": waypoint_name(index),
                "latitude": round(lat, 6),
                "longitude": round(lon, 6),
                "time": model.iso_time(point[2]),
                # True course over ground and distance from the previous waypoint (or the vessel)
                "course": None if distance < 0.005 else round(course, 2) % 360,
                "distance": round(distance, 4),
            }
        )
        previous = point
    datum_lon, datum_lat = model.unproject(*result.stats["mean"])
    return {
        "id": result.pattern.id,
        "name": result.pattern.name,
        "ok": True,
        "reason": None,
        "transit_hours": round(result.t_start - result.vessel.t, 6),
        "search_hours": round(result.t_end - result.t_start, 6),
        "total_hours": round(result.t_end - result.vessel.t, 6),
        "search_start": model.iso_time(result.t_start),
        "search_end": model.iso_time(result.t_end),
        "track_length": round(result.length, 4),
        "swept_share": round(result.swept, 4),
        "reference_time": model.iso_time(result.t_reference),
        "datum": {"latitude": round(datum_lat, 6), "longitude": round(datum_lon, 6)},
        "search_area": area_outline(model, result),
        "required_until": model.iso_time(result.required_hours),
        "required_duration_hours": round(result.required_hours, 6),
        "beyond_simulation": bool(result.required_hours > model.end_hours + 1e-6),
        "waypoints": waypoints,
    }


def make_vessel(model, latitude, longitude, time, speed):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param latitude: Latitude of the vessel in degrees
    :type latitude: float
    :param longitude: Longitude of the vessel in degrees
    :type longitude: float
    :param time: Time of the position
    :type time: ~datetime.datetime
    :param speed: Speed in knots
    :type speed: float
    :return: The vessel on the local plane of the model
    :rtype: Vessel
    """
    x, y = model.project(longitude, latitude)
    return Vessel(x, y, model.hours_at(time), speed)


def plan_patterns(model, vessel, options):
    """
    Plan all patterns.

    :param model: The model of the drift
    :type model: DriftModel
    :param vessel: The search vessel
    :type vessel: Vessel
    :param options: The options of the search
    :type options: Options
    :return: The simulation period and one entry per pattern, ready to be serialized.
             Patterns which cannot be planned have ``ok`` set to False and a ``reason``.
    :rtype: dict
    """
    patterns = []
    for pattern in PATTERNS:
        try:
            patterns.append(describe_plan(model, plan(model, vessel, options, pattern)))
        except PlanningError as exc:
            patterns.append({"id": pattern.id, "name": pattern.name, "ok": False, "reason": str(exc)})
    return {
        "simulation_start": model.iso_time(0),
        "simulation_end": model.iso_time(model.end_hours),
        "vessel_before_simulation": bool(vessel.t < 0),
        "patterns": patterns,
    }


def describe_particles(model, time=None):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :param time: A point in time, the end of the simulation by default
    :type time: ~datetime.datetime
    :return: The positions (longitude, latitude) of the simulated objects which are afloat
             and of those which have stranded by then, ready to be serialized
    :rtype: dict
    """
    hours = model.end_hours if time is None else min(max(model.hours_at(time), 0), model.end_hours)
    result = {"time": model.iso_time(hours)}
    for key, afloat in (("afloat", True), ("stranded", False)):
        lon, lat = model.unproject(*particles_at(model, hours, afloat))
        result[key] = np.round(np.column_stack((lon, lat)), 5).tolist()
    return result


def describe_drift(model):
    """
    :param model: The model of the drift
    :type model: DriftModel
    :return: The time steps of the simulation and for each simulated object its position
             (longitude, latitude) at each time step and the time from which it is no longer
             afloat, ready to be serialized
    :rtype: dict
    """

    def timestamp(hours):
        # Round, as the hours of a time step can be slightly below the full millisecond
        return iso_time(round(model.t0 + hours * MS_PER_HOUR))

    lon, lat = model.unproject(model.px, model.py)
    positions = np.round(np.stack((lon, lat), axis=-1), 5).tolist()
    return {
        "times": [timestamp(hours) for hours in model.hours],
        "particles": [
            {"afloat_until": None if math.isinf(until) else timestamp(until), "positions": track}
            for track, until in zip(positions, model.afloat_until.tolist())
        ],
    }


# ── GPX export ───────────────────────────────────────────────────


def escape_xml(text):
    """
    :param text: Any text
    :type text: str
    :return: The text with the special characters of XML replaced by character references
    :rtype: str
    """
    return re.sub(r"[<>&\"']", lambda match: f"&#{ord(match.group())};", str(text))


def to_gpx(model, result, name, created, guid=None):
    """
    Export a planned pattern as GPX 1.1 route. The route starts at the commence search
    point (CSP), followed by the waypoints of the pattern. The vessel position is not
    part of the route, as plotters navigate to the first waypoint from where they are.

    :param model: The model of the drift
    :type model: DriftModel
    :param result: A planned pattern
    :type result: Plan
    :param name: The name of the route
    :type name: str
    :param created: The time of the export
    :type created: ~datetime.datetime
    :param guid: Function returning a unique id. If given, the route carries the OpenCPN
                 extensions (planned speed, departure, symbols).
    :type guid: collections.abc.Callable
    :return: The GPX document
    :rtype: str
    """
    speed = result.vessel.speed
    description = (
        f"{result.pattern.name}, {result.length:.1f} nm search track at {speed:.1f} kn, "
        f"search from {model.iso_time(result.t_start)} to {model.iso_time(result.t_end)}"
    )
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="OpenDrift Leeway WebGUI" xmlns="http://www.topografix.com/GPX/1/1"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
        + (' xmlns:opencpn="http://www.opencpn.org"' if guid else "")
        + ' xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/1/1/gpx.xsd">',
        "  <metadata>",
        f"    <name>{escape_xml(name)}</name>",
        f"    <time>{iso_time((created - EPOCH) / timedelta(milliseconds=1))}</time>",
        "  </metadata>",
        "  <rte>",
        f"    <name>{escape_xml(name)}</name>",
        f"    <desc>{escape_xml(description)}</desc>",
    ]
    if guid:
        lines += [
            "    <extensions>",
            f"      <opencpn:guid>{escape_xml(guid())}</opencpn:guid>",
            "      <opencpn:viz>1</opencpn:viz>",
            "      <opencpn:start>CSP</opencpn:start>",
            f"      <opencpn:end>{waypoint_name(len(result.points) - 1)}</opencpn:end>",
            f"      <opencpn:planned_speed>{speed:.2f}</opencpn:planned_speed>",
            f"      <opencpn:planned_departure>{model.iso_time(result.t_start)}</opencpn:planned_departure>",
            "      <opencpn:time_display>UTC</opencpn:time_display>",
            "    </extensions>",
        ]
    for index, point in enumerate(result.points):
        lon, lat = model.unproject(point[0], point[1])
        lines += [
            f'    <rtept lat="{lat:.6f}" lon="{lon:.6f}">',
            f"      <time>{model.iso_time(point[2])}</time>",
            f"      <name>{waypoint_name(index)}</name>",
        ]
        if guid:
            lines += [
                "      <sym>diamond</sym>",
                "      <type>WPT</type>",
                "      <extensions>",
                f"        <opencpn:guid>{escape_xml(guid())}</opencpn:guid>",
                "        <opencpn:viz>1</opencpn:viz>",
                "        <opencpn:viz_name>1</opencpn:viz_name>",
                "      </extensions>",
            ]
        lines.append("    </rtept>")
    lines += ["  </rte>", "</gpx>"]
    return "\n".join(lines) + "\n"
