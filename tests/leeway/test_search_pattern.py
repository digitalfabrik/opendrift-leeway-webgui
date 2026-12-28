"""
Tests of the search pattern calculation.

``data/search_pattern_expected.json`` holds the plans for ``data/search_pattern_drift.geojson``.
They guard the calculation against unintended changes. If a change is intended, update the
file. The plans were calculated by the former implementation in the browser, except for the
parallel sweep and the creeping line, whose legs follow the search area over time since.
"""

import itertools
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from opendrift_leeway_webgui.leeway import search_pattern

DATA = Path(__file__).parent / "data"
DRIFT = DATA / "search_pattern_drift.geojson"
EXPECTED = json.loads((DATA / "search_pattern_expected.json").read_text(encoding="utf-8"))
CASES = [(entry["scenario"], expected) for entry in EXPECTED["scenarios"] for expected in entry["patterns"]]


def make_search(model, scenario):
    """
    :return: The vessel and the options of a scenario of the reference file
    :rtype: tuple
    """
    vessel = search_pattern.make_vessel(
        model,
        scenario["latitude"],
        scenario["longitude"],
        datetime.fromisoformat(scenario["time"]),
        scenario["speed"],
    )
    options = search_pattern.Options(scenario["spacing"], scenario["sweep_width"], scenario["containment"] / 100)
    return vessel, options


def make_geojson(tracks):
    """
    :param tracks: One tuple of coordinates and properties per trajectory
    :type tracks: list
    :return: A simulation result
    :rtype: dict
    """
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coordinates},
                "properties": properties,
            }
            for coordinates, properties in tracks
        ],
    }


def test_model():
    """
    Test the time grid and the particles afloat of the model
    """
    model = search_pattern.load_model(DRIFT)
    assert search_pattern.iso_time(model.t0) == "2026-12-01T06:00:00Z"
    assert model.end_hours == pytest.approx(EXPECTED["end_hours"])
    assert model.px.shape == (24, 25)
    # Three particles strand and the trajectory of one ends early
    assert sorted(model.afloat_until.tolist())[:5] == [8, 14, 17, 21, float("inf")]
    # The file is only parsed once
    assert search_pattern.load_model(DRIFT) is model


@pytest.mark.parametrize(
    "scenario,expected", CASES, ids=[f"{scenario['name']}-{expected['id']}" for scenario, expected in CASES]
)
def test_plan_matches_reference(scenario, expected):
    """
    Test that the patterns are planned like in the reference file
    """
    model = search_pattern.load_model(DRIFT)
    vessel, options = make_search(model, scenario)
    pattern = search_pattern.get_pattern(expected["id"])
    if not expected["ok"]:
        with pytest.raises(search_pattern.PlanningError) as error:
            search_pattern.plan(model, vessel, options, pattern)
        assert str(error.value) == expected["reason"]
        return

    plan = search_pattern.plan(model, vessel, options, pattern)
    approx = lambda value: pytest.approx(value, abs=1e-7)  # noqa: E731
    assert plan.t_start - vessel.t == approx(expected["transit"])
    assert plan.t_end - plan.t_start == approx(expected["search"])
    assert plan.t_end - vessel.t == approx(expected["total"])
    assert plan.t_reference == approx(expected["t_reference"])
    assert plan.length == approx(expected["length"])
    assert plan.swept == approx(expected["swept"])
    assert plan.required_hours == approx(expected["required_hours"])
    assert plan.sigmas == approx(expected["sigmas"])
    assert plan.stats["sigma1"] == approx(expected["sigma1"])
    assert plan.stats["sigma2"] == approx(expected["sigma2"])
    assert plan.stats["theta"] == approx(expected["theta"])
    if expected["area"] is None:
        assert plan.area is None
    else:
        assert plan.area == approx((expected["area"]["a"], expected["area"]["b"]))
    assert len(plan.points) == len(expected["points"])
    for point, (lon, lat, hours) in zip(plan.points, expected["points"]):
        assert model.unproject(point[0], point[1]) == approx((lon, lat))
        assert point[2] == approx(hours)
    assert len(search_pattern.particles_at(model, plan.t_reference)[0]) == expected["afloat"]
    assert len(search_pattern.particles_at(model, plan.t_reference, afloat=False)[0]) == expected["stranded"]

    described = search_pattern.describe_plan(model, plan)
    assert described["beyond_simulation"] == expected["beyond_simulation"]
    assert described["required_duration_hours"] == pytest.approx(expected["required_hours"], abs=1e-6)
    assert described["required_until"] == model.iso_time(expected["required_hours"])
    assert described["waypoints"][0]["name"] == "CSP"
    assert described["waypoints"][-1]["time"] == described["search_end"]
    assert (described["search_area"] is None) == (expected["area"] is None)

    if "gpx" in expected:
        created = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        name = f"Test {pattern.name}"
        assert search_pattern.to_gpx(model, plan, name, created) == expected["gpx"]
        counter = itertools.count(1)
        gpx = search_pattern.to_gpx(model, plan, name, created, guid=lambda: f"guid-{next(counter)}")
        assert gpx == expected["gpx_opencpn"]


def test_describe_plan():
    """
    Test courses and distances of the waypoints of a plan
    """
    model = search_pattern.load_model(DRIFT)
    vessel, options = make_search(model, EXPECTED["scenarios"][0]["scenario"])
    result = search_pattern.plan_patterns(model, vessel, options)
    assert result["simulation_start"] == "2026-12-01T06:00:00Z"
    assert result["simulation_end"] == "2026-12-02T06:00:00Z"
    assert result["vessel_before_simulation"] is False
    assert [pattern["id"] for pattern in result["patterns"]] == [pattern.id for pattern in search_pattern.PATTERNS]
    sector = result["patterns"][1]
    assert sector["ok"] is True
    # The distances over ground add up to the transit and the search track
    distances = [waypoint["distance"] for waypoint in sector["waypoints"]]
    assert sum(distances[1:]) == pytest.approx(sector["track_length"], abs=1e-3)
    assert distances[0] == pytest.approx(sector["transit_hours"] * vessel.speed, abs=1e-3)
    # The vessel starts south-west of the drifting objects
    assert 0 < sector["waypoints"][0]["course"] < 90
    ring = sector["search_area"]["coordinates"][0]
    assert ring[0] == ring[-1]
    assert len(ring) == search_pattern.AREA_OUTLINE_POINTS + 1
    json.dumps(result)


def test_describe_particles():
    """
    Test the positions of the particles afloat and stranded
    """
    model = search_pattern.load_model(DRIFT)
    start = search_pattern.describe_particles(model, datetime(2026, 12, 1, 6, tzinfo=timezone.utc))
    assert start["time"] == "2026-12-01T06:00:00Z"
    assert (len(start["afloat"]), len(start["stranded"])) == (24, 0)
    end = search_pattern.describe_particles(model)
    assert end["time"] == "2026-12-02T06:00:00Z"
    assert (len(end["afloat"]), len(end["stranded"])) == (20, 4)
    # Times outside of the simulation are limited to it
    assert search_pattern.describe_particles(model, datetime(2027, 1, 1, tzinfo=timezone.utc)) == end
    assert all(11 < lon < 13 and 33 < lat < 35 for lon, lat in end["afloat"] + end["stranded"])


def test_describe_drift():
    """
    Test that the positions at all time steps match the positions at a point in time
    """
    model = search_pattern.load_model(DRIFT)
    drift = search_pattern.describe_drift(model)
    assert len(drift["times"]) == 25
    assert (drift["times"][0], drift["times"][1], drift["times"][-1]) == (
        "2026-12-01T06:00:00Z",
        "2026-12-01T07:00:00Z",
        "2026-12-02T06:00:00Z",
    )
    assert len(drift["particles"]) == 24
    assert all(len(particle["positions"]) == 25 for particle in drift["particles"])
    assert sorted(particle["afloat_until"] for particle in drift["particles"] if particle["afloat_until"]) == [
        "2026-12-01T14:00:00Z",
        "2026-12-01T20:00:00Z",
        "2026-12-01T23:00:00Z",
        "2026-12-02T03:00:00Z",
    ]
    for index, time in ((0, datetime(2026, 12, 1, 6, tzinfo=timezone.utc)), (24, None)):
        expected = search_pattern.describe_particles(model, time)
        afloat = [
            particle["positions"][index]
            for particle in drift["particles"]
            if particle["afloat_until"] is None or drift["times"][index] < particle["afloat_until"]
        ]
        stranded = [
            particle["positions"][index]
            for particle in drift["particles"]
            if particle["positions"][index] not in afloat
        ]
        assert afloat == expected["afloat"]
        assert sorted(stranded) == sorted(expected["stranded"])


def test_results_without_times():
    """
    Test that results which cannot be used are rejected
    """
    with pytest.raises(search_pattern.DriftResultError, match="does not contain time steps"):
        search_pattern.parse_geojson({"type": "GeometryCollection", "geometries": []})
    with pytest.raises(search_pattern.DriftResultError, match="does not contain time steps"):
        search_pattern.parse_geojson(make_geojson([([[11, 34], [11.1, 34]], {})]))
    with pytest.raises(search_pattern.DriftResultError, match="too short"):
        search_pattern.parse_geojson(
            make_geojson([([[11, 34]], {"start_time": "2026-12-01T06:00:00Z", "time_step": 3600})])
        )


def test_results_of_older_simulations():
    """
    Test that results with one timestamp per position are not supported any more
    """
    times = ["2026-12-01T06:00:00Z", "2026-12-01T07:00:00Z", "2026-12-01T08:00:00Z"]
    with pytest.raises(search_pattern.DriftResultError, match="does not contain time steps"):
        search_pattern.parse_geojson(make_geojson([([[11, 34], [11.1, 34], [11.2, 34]], {"times": times})]))


def test_stranded_particle():
    """
    Test a particle which strands before the end of the simulation
    """
    properties = {"start_time": "2026-12-01T06:00:00Z", "time_step": 3600}
    model = search_pattern.parse_geojson(
        make_geojson(
            [
                ([[11, 34], [11.1, 34], [11.2, 34]], properties),
                ([[11, 34], [11.1, 34.1]], {**properties, "stranded_time": "2026-12-01T07:00:00Z"}),
            ]
        )
    )
    assert model.hours == [0, 1, 2]
    assert model.afloat_until.tolist() == [float("inf"), 1]
    # The stranded particle stays at its last position but does not move the datum any more
    assert model.py[1].tolist() == pytest.approx([0, 6, 6])
    assert model.mean_y == pytest.approx([0, 0, 0])


def test_all_stranded():
    """
    Test that no pattern with a search area is planned once all particles have stranded
    """
    properties = {
        "start_time": "2026-12-01T06:00:00Z",
        "time_step": 3600,
        "stranded_time": "2026-12-01T07:00:00Z",
    }
    model = search_pattern.parse_geojson(
        make_geojson(
            [
                ([[11, 34], [11.1, 34]], properties),
                ([[11, 34.1], [11.1, 34.1], [11.2, 34.1]], {**properties, "stranded_time": "2026-12-01T08:00:00Z"}),
            ]
        )
    )
    vessel = search_pattern.make_vessel(model, 34, 11, datetime(2026, 12, 1, 9, tzinfo=timezone.utc), 10)
    with pytest.raises(search_pattern.PlanningError) as error:
        search_pattern.plan(model, vessel, search_pattern.Options(1, 1, 0.9), search_pattern.PATTERNS[0])
    assert str(error.value) == search_pattern.ALL_STRANDED


def make_spreading_model(turn=0.0, hours=48):
    """
    :param turn: The angle in degrees by which the particles turn around the datum per hour
    :type turn: float
    :param hours: The length of the simulation in hours
    :type hours: int
    :return: The model of particles which drift east and spread out to three times the
             size they started with, along an ellipse twice as long as wide
    :rtype: ~opendrift_leeway_webgui.leeway.search_pattern.DriftModel
    """
    properties = {"start_time": "2026-12-01T06:00:00Z", "time_step": 3600}
    tracks = []
    for k in range(40):
        radius = 0.5 + 0.5 * (k % 4)
        u = 2 * radius * math.cos(k * math.pi / 20)
        v = radius * math.sin(k * math.pi / 20)
        track = []
        for hour in range(hours + 1):
            scale = (1 + 2 * hour / hours) / 60
            angle = math.radians(turn * hour)
            x = u * math.cos(angle) - v * math.sin(angle)
            y = u * math.sin(angle) + v * math.cos(angle)
            # One degree of longitude is as long as one degree of latitude at the equator
            track.append([10 + hour / 60 + x * scale, y * scale])
        tracks.append((track, properties))
    return search_pattern.parse_geojson(make_geojson(tracks))


def relative_legs(model, plan):
    """
    :return: The legs of a ladder pattern relative to the drifting datum, each as tuple of
             the time in the middle of the leg, its length and its direction in degrees
    :rtype: list
    """
    legs = []
    for start, end in zip(plan.points[::2], plan.points[1::2]):
        datum_start = search_pattern.datum_at(model, start[2])
        datum_end = search_pattern.datum_at(model, end[2])
        dx = (end[0] - datum_end[0]) - (start[0] - datum_start[0])
        dy = (end[1] - datum_end[1]) - (start[1] - datum_start[1])
        legs.append(((start[2] + end[2]) / 2, math.hypot(dx, dy), math.degrees(math.atan2(dy, dx)) % 180))
    return legs


@pytest.mark.parametrize("pattern_id,axis", [("parallel-sweep", "sigma1"), ("creeping-line", "sigma2")])
def test_legs_follow_growing_search_area(pattern_id, axis):
    """
    Test that every leg is as long as the search area at the time at which it is sailed
    """
    model = make_spreading_model()
    vessel = search_pattern.make_vessel(model, 0, 10, datetime(2026, 12, 1, 6, tzinfo=timezone.utc), 8)
    options = search_pattern.Options(0.5, 0.5, 0.9)
    plan = search_pattern.plan(model, vessel, options, search_pattern.get_pattern(pattern_id))
    legs = relative_legs(model, plan)
    assert len(legs) > 5
    # The search takes long enough for the area to grow considerably
    assert legs[-1][0] - legs[0][0] > 10
    assert legs[-1][1] > 1.5 * legs[0][1]
    for time, length, _ in legs:
        stats = search_pattern.cloud_stats(model, time)
        assert length == pytest.approx(2 * plan.sigmas * stats[axis] - options.spacing, rel=0.02)
    # The legs reach the far side of the area as it is when the search ends
    stats = search_pattern.cloud_stats(model, plan.t_end)
    across = plan.sigmas * stats["sigma2" if axis == "sigma1" else "sigma1"]
    last = plan.points[-1]
    datum = search_pattern.datum_at(model, last[2])
    angle = math.radians(legs[-1][2])
    distance = abs((last[1] - datum[1]) * math.cos(angle) - (last[0] - datum[0]) * math.sin(angle))
    assert distance == pytest.approx(across - options.spacing / 2, rel=0.05)
    assert plan.swept > 0.8


def test_legs_follow_turning_search_area():
    """
    Test that the legs turn with the search area, but only so far that they do not cross
    """
    model = make_spreading_model(turn=0.5)
    vessel = search_pattern.make_vessel(model, 0, 10, datetime(2026, 12, 1, 6, tzinfo=timezone.utc), 8)
    options = search_pattern.Options(0.5, 0.5, 0.9)
    plan = search_pattern.plan(model, vessel, options, search_pattern.PATTERNS[2])
    legs = relative_legs(model, plan)
    first = math.degrees(search_pattern.cloud_stats(model, legs[0][0])["theta"]) % 180
    assert legs[0][2] == pytest.approx(first, abs=0.5)
    # The legs turn in the direction in which the area turns
    assert legs[-1][2] - legs[0][2] > 2
    for (_, length, direction), (time, _, following) in zip(legs, legs[1:]):
        turned = math.radians(following - direction)
        assert 0 <= turned * length / 2 <= search_pattern.MAX_LEG_ROTATION * options.spacing + 1e-6
        # The legs never turn further than the search area
        assert following <= math.degrees(search_pattern.cloud_stats(model, time)["theta"]) % 180 + 0.5


def test_ladder_ends_when_nothing_is_afloat():
    """
    Test that a ladder pattern ends once all particles have stranded during the search
    """
    properties = {"start_time": "2026-12-01T06:00:00Z", "time_step": 3600}
    stranded = {**properties, "stranded_time": "2026-12-01T10:00:00Z"}
    tracks = [
        ([[11 + dx, dy]] * 13, stranded if dx or dy else properties) for dx in (-0.1, 0, 0.1) for dy in (-0.05, 0, 0.05)
    ]
    # The last particle afloat leaves the simulation later
    tracks[4] = (tracks[4][0][:7], properties)
    model = search_pattern.parse_geojson(make_geojson(tracks))
    vessel = search_pattern.make_vessel(model, 0, 11, datetime(2026, 12, 1, 6, tzinfo=timezone.utc), 5)
    plan = search_pattern.plan(model, vessel, search_pattern.Options(0.5, 0.5, 0.9), search_pattern.PATTERNS[2])
    assert plan.t_start < 6 < plan.t_end
    # No leg is started after the last particle has left the simulation
    assert all(start[2] < 6.5 for start in plan.points[::2])
    assert plan.stats is not None


def test_simplify():
    """
    Test the simplification of long lines, which must not be limited by the recursion depth
    """
    zigzag = [(i * 0.01, i % 2) for i in range(5000)]
    assert search_pattern.simplify(zigzag, 0) == zigzag
    assert search_pattern.simplify(zigzag, 2) == [zigzag[0], zigzag[-1]]
    assert search_pattern.simplify([(0, 0), (1, 0.01), (2, 0), (2, 5)], 0.1) == [(0, 0), (2, 0), (2, 5)]
