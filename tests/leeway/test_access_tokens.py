import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from knox.models import AuthToken
from rest_framework.test import APIClient


@pytest.mark.django_db(transaction=True)
def test_access_token_views_require_login(client):
    """
    Test that anonymous users cannot list, generate or revoke access tokens
    """
    assert client.get(reverse("access_token_list")).status_code == 302
    assert client.post(reverse("access_token_create")).status_code == 302
    assert client.post(reverse("access_token_revoke")).status_code == 302
    assert not AuthToken.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_generate_use_and_revoke_access_token(client):
    """
    Test that a generated access token does not expire, grants API access and can be revoked
    """
    user = get_user_model().objects.create_user(username="alice", password="secret")
    client.force_login(user)

    # Tokens cannot be generated with a GET request
    assert client.get(reverse("access_token_create")).status_code == 405

    response = client.post(reverse("access_token_create"))
    assert response.status_code == 200
    token = response.context["new_token"]
    assert token in response.content.decode("utf-8")
    auth_token = AuthToken.objects.get(user=user)
    assert auth_token.expiry is None

    # The plain text token is only shown once
    response = client.get(reverse("access_token_list"))
    assert token not in response.content.decode("utf-8")
    assert auth_token.token_key in response.content.decode("utf-8")

    response = APIClient().get("/api/v1/simulations/", HTTP_AUTHORIZATION=f"Token {token}")
    assert response.status_code == 200

    response = client.post(reverse("access_token_revoke"), {"digest": auth_token.digest})
    assert response.status_code == 302
    # Session authentication is tried first, so rejected credentials result in 403 instead of 401
    response = APIClient().get("/api/v1/simulations/", HTTP_AUTHORIZATION=f"Token {token}")
    assert response.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_access_tokens_only_managed_by_owner(client):
    """
    Test that users can neither see nor revoke the access tokens of other users
    """
    user_model = get_user_model()
    owner = user_model.objects.create_user(username="owner", password="owner-password")
    other = user_model.objects.create_user(username="other", password="other-password")
    auth_token, _ = AuthToken.objects.create(user=owner, expiry=None)

    client.force_login(other)
    response = client.get(reverse("access_token_list"))
    assert auth_token.token_key not in response.content.decode("utf-8")
    response = client.post(reverse("access_token_revoke"), {"digest": auth_token.digest})
    assert response.status_code == 404
    assert AuthToken.objects.filter(pk=auth_token.pk).exists()
