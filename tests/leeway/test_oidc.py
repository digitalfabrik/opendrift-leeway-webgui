from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from mozilla_django_oidc.auth import OIDCAuthenticationBackend

OIDC_BACKEND = "mozilla_django_oidc.auth.OIDCAuthenticationBackend"


def _login_with_claims(monkeypatch, claims):
    """
    Run the user lookup of the OIDC backend with the given claims of the identity provider
    """
    monkeypatch.setattr(OIDCAuthenticationBackend, "get_userinfo", lambda *args: claims)
    return OIDCAuthenticationBackend().get_or_create_user("access-token", "id-token", {})


@pytest.mark.django_db(transaction=True)
def test_login_page_offers_oidc_login(client):
    """
    Test that the login page offers the OIDC login next to the local login and keeps the next URL
    """
    response = client.get(reverse("login"), {"next": "/simulations/?page=2"})
    content = response.content.decode("utf-8")
    assert response.status_code == 200
    assert 'name="password"' in content
    assert "Log in with Keycloak" in content
    assert 'href="/oidc/authenticate/?next=%2Fsimulations%2F%3Fpage%3D2"' in content


@pytest.mark.django_db(transaction=True)
def test_oidc_login_redirects_to_provider(client):
    """
    Test that the OIDC login redirects to the authorization endpoint derived from the issuer
    """
    response = client.get(reverse("oidc_authentication_init"), {"next": "/simulations/"})
    assert response.status_code == 302
    url = urlparse(response.url)
    params = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "https://keycloak.example.com/realms/leeway/protocol/openid-connect/auth"
    )
    assert params["client_id"] == ["leeway"]
    assert params["redirect_uri"] == ["http://testserver/oidc/callback/"]
    assert client.session["oidc_login_next"] == "/simulations/"


@pytest.mark.django_db(transaction=True)
def test_oidc_login_failure_shows_message(client):
    """
    Test that a failed OIDC login leads back to the login page with an error message
    """
    response = client.get(reverse("oidc_authentication_callback"), follow=True)
    assert response.redirect_chain == [("/accounts/login/?oidc_error=1", 302)]
    assert "The login failed" in response.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
def test_oidc_login_creates_user(monkeypatch):
    """
    Test that unknown users are created with the username of the identity provider
    """
    user = _login_with_claims(monkeypatch, {"email": "alice@example.com", "preferred_username": "alice"})
    assert user.username == "alice"
    assert user.email == "alice@example.com"
    assert not user.has_usable_password()

    # The username is derived from the e-mail address if the preferred username is taken
    other = _login_with_claims(monkeypatch, {"email": "other@example.com", "preferred_username": "Alice"})
    assert other.pk != user.pk
    assert other.username.lower() != "alice"


@pytest.mark.django_db(transaction=True)
def test_oidc_login_matches_existing_user_by_email(monkeypatch, settings):
    """
    Test that existing users are matched by their e-mail address and that user creation can be disabled
    """
    existing = get_user_model().objects.create_user(username="bob", email="bob@example.com", password="secret")
    user = _login_with_claims(monkeypatch, {"email": "Bob@example.com", "preferred_username": "robert"})
    assert user == existing
    assert get_user_model().objects.count() == 1

    settings.OIDC_CREATE_USER = False
    assert _login_with_claims(monkeypatch, {"email": "carol@example.com"}) is None
    assert get_user_model().objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_oidc_session_is_revalidated(client):
    """
    Test that expired OIDC sessions are revalidated at the provider, except for local logins and script requests
    """
    user = get_user_model().objects.create_user(username="alice", email="alice@example.com")
    page = reverse("simulation_list")

    # Local sessions are never sent to the identity provider
    client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
    assert client.get(page).status_code == 200

    # OIDC sessions without a valid ID token are silently revalidated
    client.force_login(user, backend=OIDC_BACKEND)
    response = client.get(page)
    assert response.status_code == 302
    assert response.url.startswith("https://keycloak.example.com/realms/leeway/protocol/openid-connect/auth")
    assert parse_qs(urlparse(response.url).query)["prompt"] == ["none"]

    # Requests by scripts cannot follow the redirect and are exempted
    assert client.get("/api/v1/simulations/").status_code == 200
    assert client.get("/simulation-files/missing.png").status_code == 404
