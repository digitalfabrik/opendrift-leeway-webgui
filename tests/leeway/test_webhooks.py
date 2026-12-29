import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from opendrift_leeway_webgui.leeway import webhooks
from opendrift_leeway_webgui.leeway.models import Webhook
from opendrift_leeway_webgui.leeway.tasks import deliver_webhook


def _fake_getaddrinfo(*addresses):
    """
    Build a replacement for :func:`socket.getaddrinfo` that returns fixed addresses
    """

    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    return getaddrinfo


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fe80::1%eth0",
        "fc00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "not-an-address",
    ],
)
def test_non_public_addresses_are_rejected(address):
    """
    Test that loopback, private, link-local, multicast and translated addresses are not allowed
    """
    assert not webhooks.is_public_address(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c", "::ffff:93.184.215.14"])
def test_public_addresses_are_accepted(address):
    """
    Test that globally reachable addresses are allowed
    """
    assert webhooks.is_public_address(address)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:6379/",
        "http://localhost/",
        "http://[::1]:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",
        "http://0x7f.1/",
        "ftp://example.com/",
        "http:///path",
    ],
)
def test_unsafe_urls_are_rejected(url):
    """
    Test that URLs pointing to internal destinations are rejected without any mocking
    """
    with pytest.raises(webhooks.UnsafeWebhookURL):
        webhooks.resolve_public_address(url)


def test_hostname_with_any_private_address_is_rejected(monkeypatch):
    """
    Test that a hostname is rejected if only one of its addresses is internal
    """
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.215.14", "10.0.0.1"))
    with pytest.raises(webhooks.UnsafeWebhookURL):
        webhooks.resolve_public_address("https://rebind.example.com/hook")


def test_public_hostname_is_resolved(monkeypatch):
    """
    Test that the checked address, hostname and port are returned for a public destination
    """
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.215.14"))
    _, hostname, port, address = webhooks.resolve_public_address("https://example.com/hook")
    assert (hostname, port, address) == ("example.com", 443, "93.184.215.14")


def test_request_is_sent_to_checked_address(monkeypatch):
    """
    Test that the request goes to the address that was checked, keeps the
    original host header and does not follow redirects
    """
    received = []

    class Handler(BaseHTTPRequestHandler):
        """
        Record the request and answer with a redirect to an internal URL
        """

        # pylint: disable=invalid-name
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received.append((self.path, self.headers["Host"], self.rfile.read(length)))
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:1/internal")
            self.end_headers()

        def do_GET(self):
            received.append(("followed redirect", None, None))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # The hostname does not exist, so the request only succeeds if the checked address is used
        monkeypatch.setattr(
            webhooks, "resolve_public_address", lambda url: (webhooks.urlsplit(url), "hook.invalid", port, "127.0.0.1")
        )
        response = webhooks.post_webhook(f"http://hook.invalid:{port}/hook?a=b", {"uuid": "1234"})
    finally:
        server.shutdown()
        server.server_close()
    assert response.status_code == 307
    assert received == [("/hook?a=b", f"hook.invalid:{port}", b'{"uuid": "1234"}')]


@pytest.mark.django_db(transaction=True)
def test_webhook_form_rejects_internal_urls(client, monkeypatch):
    """
    Test that webhooks can only be created for public destinations
    """
    user = get_user_model().objects.create_user(username="alice", password="secret")
    client.force_login(user)

    for url in ("http://127.0.0.1:6379/", "http://localhost:8000/admin/", "http://169.254.169.254/"):
        response = client.post(reverse("webhook_create"), {"url": url})
        assert response.status_code == 200
        assert response.context["form"].errors["url"]
    assert not Webhook.objects.exists()

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.215.14"))
    response = client.post(reverse("webhook_create"), {"url": "https://example.com/hook"})
    assert response.status_code == 302
    assert Webhook.objects.get().user == user


@pytest.mark.django_db(transaction=True)
def test_delivery_to_internal_url_is_blocked(monkeypatch):
    """
    Test that a stored webhook with an internal URL is neither requested nor retried
    """
    user = get_user_model().objects.create_user(username="alice", password="secret")
    webhook = Webhook.objects.create(user=user, url="http://127.0.0.1:6379/")

    def fail(*args, **kwargs):
        raise AssertionError("No request must be sent")

    monkeypatch.setattr(webhooks.requests.Session, "post", fail)
    # Runs the task synchronously, a retry would raise an exception
    deliver_webhook.apply([webhook.pk, "00000000-0000-0000-0000-000000000000"], throw=True)
