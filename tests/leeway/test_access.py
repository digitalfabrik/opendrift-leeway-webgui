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
