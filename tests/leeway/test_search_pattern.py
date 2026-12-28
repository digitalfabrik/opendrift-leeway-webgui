"""
Tests of the search pattern calculation.

``data/search_pattern_expected.json`` holds the plans which the former implementation in
the browser calculated for ``data/search_pattern_drift.geojson``. They guard the
calculation against unintended changes. If a change is intended, update the file.
"""

import itertools
import json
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
    Test results with one timestamp per position and a stranded flag
    """
    times = ["2026-12-01T06:00:00Z", "2026-12-01T07:00:00Z", "2026-12-01T08:00:00Z"]
    model = search_pattern.parse_geojson(
        make_geojson(
            [
                ([[11, 34], [11.1, 34], [11.2, 34]], {"times": times}),
                ([[11, 34], [11.1, 34.1]], {"times": times[:2], "stranded": True}),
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


def test_simplify():
    """
    Test the simplification of long lines, which must not be limited by the recursion depth
    """
    zigzag = [(i * 0.01, i % 2) for i in range(5000)]
    assert search_pattern.simplify(zigzag, 0) == zigzag
    assert search_pattern.simplify(zigzag, 2) == [zigzag[0], zigzag[-1]]
    assert search_pattern.simplify([(0, 0), (1, 0.01), (2, 0), (2, 5)], 0.1) == [(0, 0), (2, 0), (2, 5)]
