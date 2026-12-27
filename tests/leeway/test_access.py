import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from opendrift_leeway_webgui.leeway.models import LeewaySimulation


@pytest.mark.django_db(transaction=True)
def test_simulation_detail_only_visible_to_owner(client):
    """
    Test that the simulation detail view is only accessible by the owner of the simulation
    """
    user_model = get_user_model()
    owner = user_model.objects.create_user(username="owner", password="owner-password")
    other = user_model.objects.create_user(username="other", password="other-password")
    simulation = LeewaySimulation.objects.create(
        user=owner,
        name="Confidential case name",
        latitude=33.97,
        longitude=11.35,
        traceback="Confidential traceback",
    )
    detail = reverse("simulation_detail", kwargs={"pk": simulation.pk})

    # Anonymous users are redirected to the login page
    response = client.get(detail)
    assert response.status_code == 302

    # Other users must not see the simulation
    client.force_login(other)
    response = client.get(detail)
    assert response.status_code == 404
    assert "Confidential case name" not in response.content.decode("utf-8")

    # The owner can see the simulation
    client.force_login(owner)
    response = client.get(detail)
    assert response.status_code == 200
    assert "Confidential case name" in response.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
def test_search_pattern_only_visible_to_owner(client):
    """
    Test that the search pattern view is only accessible by the owner of the simulation
    and that its scripts are not included in other views
    """
    user_model = get_user_model()
    owner = user_model.objects.create_user(username="owner", password="owner-password")
    other = user_model.objects.create_user(username="other", password="other-password")
    simulation = LeewaySimulation.objects.create(
        user=owner,
        name="Confidential case name",
        latitude=33.97,
        longitude=11.35,
    )
    search_pattern = reverse("simulation_search_pattern", kwargs={"pk": simulation.pk})

    # Anonymous users are redirected to the login page
    response = client.get(search_pattern)
    assert response.status_code == 302

    # Other users must not see the simulation
    client.force_login(other)
    response = client.get(search_pattern)
    assert response.status_code == 404
    assert "Confidential case name" not in response.content.decode("utf-8")

    # Without a result, the owner sees the page without the map scripts
    client.force_login(owner)
    response = client.get(search_pattern)
    assert response.status_code == 200
    assert "Confidential case name" in response.content.decode("utf-8")
    assert "search-pattern.js" not in response.content.decode("utf-8")

    # With a result, the map scripts and the GeoJSON URL are included
    simulation.geojson.name = f"{simulation.uuid}.geojson"
    simulation.save()
    response = client.get(search_pattern)
    content = response.content.decode("utf-8")
    assert "search-pattern.js" in content
    assert "leaflet.js" in content
    assert f"/simulation-files/{simulation.uuid}.geojson" in content

    # Other views do not load the map scripts
    response = client.get(reverse("simulation_list"))
    assert response.status_code == 200
    assert "<script" not in response.content.decode("utf-8")
