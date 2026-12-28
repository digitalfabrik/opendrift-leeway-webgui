import shutil
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from opendrift_leeway_webgui.api.v1.serializers import (
    DriftSerializer,
    ParticlesSerializer,
    SearchPatternSerializer,
    SearchPatternsSerializer,
    WaypointSerializer,
)
from opendrift_leeway_webgui.leeway.models import LeewaySimulation

DRIFT = Path(__file__).parent.parent / "leeway" / "data" / "search_pattern_drift.geojson"

#: The "nearby" scenario of the reference file of the calculation
QUERY = {
    "latitude": 33.8,
    "longitude": 11.1,
    "time": "2026-12-01T08:00:00Z",
    "speed": 10,
    "spacing": 1,
}


@pytest.fixture
def simulation(settings):
    """
    A finished simulation of the user "owner" with a result
    """
    owner = get_user_model().objects.create_user(username="owner", password="owner-password")
    simulation = LeewaySimulation.objects.create(user=owner, name="Case 7", latitude=34, longitude=11.35)
    result = Path(settings.SIMULATION_OUTPUT) / f"{simulation.uuid}.geojson"
    shutil.copy(DRIFT, result)
    simulation.geojson.name = result.name
    simulation.save()
    yield simulation
    result.unlink()


def client_for(user):
    """
    :return: An API client authenticated as the given user
    :rtype: ~rest_framework.test.APIClient
    """
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.mark.django_db(transaction=True)
def test_search_patterns(simulation):
    """
    Test planning all search patterns for a simulation
    """
    url = f"/api/v1/simulations/{simulation.uuid}/search-patterns/"
    response = client_for(simulation.user).get(url, QUERY)
    assert response.status_code == 200
    result = response.json()
    assert set(result) == set(SearchPatternsSerializer().fields)
    assert result["simulation_start"] == "2026-12-01T06:00:00Z"
    assert result["vessel_before_simulation"] is False
    assert [pattern["id"] for pattern in result["patterns"]] == [
        "expanding-square",
        "sector",
        "parallel-sweep",
        "creeping-line",
        "track-line",
    ]
    for pattern in result["patterns"]:
        assert pattern["ok"] is True
        # The documented fields are the fields of the response
        assert set(pattern) == set(SearchPatternSerializer().fields)
        assert set(pattern["waypoints"][0]) == set(WaypointSerializer().fields)
    # Values of the reference file of the calculation, the sweep width defaults to the spacing
    sector = result["patterns"][1]
    assert len(sector["waypoints"]) == 8
    assert sector["swept_share"] == pytest.approx(0.6667, abs=1e-4)
    assert sector["search_area"]["type"] == "Polygon"
    assert result["patterns"][4]["search_area"] is None

    # A larger search area needs a longer search
    wider = client_for(simulation.user).get(url, {**QUERY, "containment": 99}).json()
    assert wider["patterns"][2]["search_hours"] > result["patterns"][2]["search_hours"]

    # Patterns which cannot be planned are reported with a reason
    response = client_for(simulation.user).get(url, {**QUERY, "spacing": 0.01})
    assert response.status_code == 200
    square = response.json()["patterns"][0]
    assert square == {
        "id": "expanding-square",
        "name": "Expanding square (SS)",
        "ok": False,
        "reason": "Too many legs. Increase the track spacing.",
    }


@pytest.mark.django_db(transaction=True)
def test_search_patterns_validation(simulation):
    """
    Test that invalid vessel data is rejected
    """
    client = client_for(simulation.user)
    url = f"/api/v1/simulations/{simulation.uuid}/search-patterns/"
    response = client.get(url)
    assert response.status_code == 400
    assert set(response.json()) == {"latitude", "longitude", "speed", "spacing"}
    for invalid in ({"speed": 0}, {"latitude": 91}, {"containment": 100}, {"time": "yesterday"}, {"spacing": "nan"}):
        response = client.get(url, {**QUERY, **invalid})
        assert response.status_code == 400, invalid
        assert set(response.json()) == set(invalid)


@pytest.mark.django_db(transaction=True)
def test_search_patterns_access(simulation):
    """
    Test that search patterns are only planned for the owner of a simulation with a result
    """
    other = get_user_model().objects.create_user(username="other", password="other-password")
    for path in ("search-patterns/", "search-patterns/sector/gpx/", "particles/", "drift/"):
        url = f"/api/v1/simulations/{simulation.uuid}/{path}"
        assert APIClient().get(url, QUERY).status_code in (401, 403)
        assert client_for(other).get(url, QUERY).status_code == 404

    pending = LeewaySimulation.objects.create(user=simulation.user, latitude=34, longitude=11.35)
    for path in ("search-patterns/", "search-patterns/sector/gpx/", "particles/", "drift/"):
        response = client_for(simulation.user).get(f"/api/v1/simulations/{pending.uuid}/{path}", QUERY)
        assert response.status_code == 409
        assert response.json() == {"detail": "This simulation has no result yet."}

    # The result was removed or is from a version without time steps
    pending.geojson.name = f"{pending.uuid}.geojson"
    pending.save()
    url = f"/api/v1/simulations/{pending.uuid}/search-patterns/"
    response = client_for(simulation.user).get(url, QUERY)
    assert response.status_code == 409
    assert "no longer available" in response.json()["detail"]
    Path(pending.geojson.path).write_text('{"type": "GeometryCollection", "geometries": []}', encoding="utf-8")
    try:
        response = client_for(simulation.user).get(url, QUERY)
    finally:
        Path(pending.geojson.path).unlink()
    assert response.status_code == 409
    assert "does not contain time steps" in response.json()["detail"]


@pytest.mark.django_db(transaction=True)
def test_search_pattern_gpx(simulation):
    """
    Test the export of a search pattern as GPX route
    """
    client = client_for(simulation.user)
    url = f"/api/v1/simulations/{simulation.uuid}/search-patterns/sector/gpx/"
    response = client.get(url, QUERY)
    assert response.status_code == 200
    assert response["Content-Type"] == "application/gpx+xml"
    assert response["Content-Disposition"] == 'attachment; filename="case-7-sector-search-vs.gpx"'
    gpx = response.content.decode("utf-8")
    assert "<name>Case 7 Sector search (VS)</name>" in gpx
    assert gpx.count("<rtept ") == 8
    assert "opencpn" not in gpx

    response = client.get(url, {**QUERY, "opencpn": "true"})
    assert response.status_code == 200
    assert response["Content-Disposition"] == 'attachment; filename="case-7-sector-search-vs-opencpn.gpx"'
    assert "<opencpn:planned_speed>10.00</opencpn:planned_speed>" in response.content.decode("utf-8")

    # The route is the one of the planned pattern
    planned = client.get(f"/api/v1/simulations/{simulation.uuid}/search-patterns/", QUERY).json()["patterns"][1]
    for waypoint in planned["waypoints"]:
        assert f'lat="{waypoint["latitude"]:.6f}" lon="{waypoint["longitude"]:.6f}"' in gpx
        assert f"<time>{waypoint['time']}</time>" in gpx

    assert client.get(f"/api/v1/simulations/{simulation.uuid}/search-patterns/zigzag/gpx/", QUERY).status_code == 404
    url = f"/api/v1/simulations/{simulation.uuid}/search-patterns/creeping-line/gpx/"
    response = client.get(url, {**QUERY, "spacing": 0.01})
    assert response.status_code == 409
    assert response.json() == {"detail": "Too many legs. Increase the track spacing."}


@pytest.mark.django_db(transaction=True)
def test_particles(simulation):
    """
    Test the simulated positions at a point in time
    """
    client = client_for(simulation.user)
    url = f"/api/v1/simulations/{simulation.uuid}/particles/"
    response = client.get(url)
    assert response.status_code == 200
    result = response.json()
    assert set(result) == set(ParticlesSerializer().fields)
    assert result["time"] == "2026-12-02T06:00:00Z"
    assert (len(result["afloat"]), len(result["stranded"])) == (20, 4)

    result = client.get(url, {"time": "2026-12-01T06:30:00Z"}).json()
    assert result["time"] == "2026-12-01T06:30:00Z"
    assert (len(result["afloat"]), len(result["stranded"])) == (24, 0)
    assert client.get(url, {"time": "soon"}).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_drift(simulation):
    """
    Test the simulated positions at all time steps
    """
    response = client_for(simulation.user).get(f"/api/v1/simulations/{simulation.uuid}/drift/")
    assert response.status_code == 200
    result = response.json()
    assert set(result) == set(DriftSerializer().fields)
    assert (result["times"][0], result["times"][-1]) == ("2026-12-01T06:00:00Z", "2026-12-02T06:00:00Z")
    assert len(result["particles"]) == 24
    for particle in result["particles"]:
        assert set(particle) == {"afloat_until", "positions"}
        assert len(particle["positions"]) == len(result["times"])
    assert sum(particle["afloat_until"] is not None for particle in result["particles"]) == 4


@pytest.mark.django_db(transaction=True)
def test_search_patterns_in_schema(simulation):
    """
    Test that the search pattern endpoints are part of the API documentation
    """
    response = client_for(simulation.user).get("/api/v1/schema/", HTTP_ACCEPT="application/json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    patterns = paths["/api/v1/simulations/{uuid}/search-patterns/"]["get"]
    assert {parameter["name"] for parameter in patterns["parameters"]} >= {"latitude", "speed", "sweep_width", "uuid"}
    assert "/api/v1/simulations/{uuid}/search-patterns/{pattern}/gpx/" in paths
    assert "/api/v1/simulations/{uuid}/particles/" in paths
    assert "/api/v1/simulations/{uuid}/drift/" in paths
