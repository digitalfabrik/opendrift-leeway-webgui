"""
Safe delivery of webhooks to user-supplied URLs.

Webhook URLs are controlled by users, so requests to them must not be able to
reach services on the host itself or in internal networks (server-side request
forgery). The destination is therefore resolved once, checked against
non-public address ranges and the connection is then made to exactly that
checked address, so a second DNS lookup cannot return something else.
"""

import ipaddress
import logging
import socket
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

#: The URL schemes that are allowed for webhooks and their default ports
DEFAULT_PORTS = {"http": 80, "https": 443}

#: IPv6 ranges that embed or translate to IPv4 addresses and could be used to
#: reach internal IPv4 hosts through a gateway (NAT64, 6to4, Teredo)
IPV6_TRANSLATION_NETWORKS = tuple(
    ipaddress.ip_network(network) for network in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)

#: Timeout in seconds for connecting to and reading from a webhook destination
TIMEOUT = 10


class UnsafeWebhookURL(Exception):
    """
    Raised when a webhook URL is malformed or does not point to a public address.
    """


class PinnedHostnameAdapter(HTTPAdapter):
    """
    HTTPS adapter for requests that are sent to an IP address literal while the
    certificate is still requested (SNI) and verified for the original hostname.
    """

    def __init__(self, hostname, **kwargs):
        """
        :param hostname: The hostname the certificate has to be valid for
        :type hostname: str
        """
        #: The hostname the certificate has to be valid for
        self.hostname = hostname
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        """
        Pass the original hostname to urllib3 for SNI and certificate verification.
        """
        pool_kwargs["server_hostname"] = self.hostname
        pool_kwargs["assert_hostname"] = self.hostname
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def is_public_address(address):
    """
    Check whether an IP address is a globally reachable unicast address.

    :param address: The IP address to check
    :type address: str

    :return: Whether requests to this address are allowed
    :rtype: bool
    """
    try:
        ip_address = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip_address.version == 6:
        if ip_address.ipv4_mapped:
            ip_address = ip_address.ipv4_mapped
        elif any(ip_address in network for network in IPV6_TRANSLATION_NETWORKS):
            return False
    return ip_address.is_global and not ip_address.is_multicast


def resolve_public_address(url):
    """
    Resolve the host of a webhook URL and make sure it is safe to connect to.

    :param url: The webhook URL
    :type url: str

    :raises UnsafeWebhookURL: If the URL is malformed, cannot be resolved or
                              resolves to at least one non-public address

    :return: The parsed URL, the ASCII hostname, the port and the address to connect to
    :rtype: tuple
    """
    try:
        parts = urlsplit(url)
        port = parts.port
        hostname = parts.hostname
    except ValueError as exc:
        raise UnsafeWebhookURL("The URL is malformed.") from exc
    if parts.scheme not in DEFAULT_PORTS:
        raise UnsafeWebhookURL("Only http and https URLs are allowed.")
    if not hostname:
        raise UnsafeWebhookURL("The URL does not contain a hostname.")
    port = port or DEFAULT_PORTS[parts.scheme]
    try:
        hostname = hostname.encode("idna").decode("ascii")
        results = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UnsafeWebhookURL(f"The hostname {hostname} could not be resolved.") from exc
    addresses = [result[4][0] for result in results]
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise UnsafeWebhookURL("The URL has to point to a public internet address.")
    return parts, hostname, port, addresses[0]


def post_webhook(url, payload):
    """
    POST a JSON payload to a webhook URL without following redirects.

    The request is sent to the address that was checked by
    :func:`resolve_public_address`, not to whatever the hostname resolves to
    at connection time.

    :param url: The webhook URL
    :type url: str

    :param payload: The JSON-serializable request body
    :type payload: dict

    :raises UnsafeWebhookURL: If the URL does not point to a public address
    :raises requests.RequestException: If the request fails

    :return: The response of the webhook destination
    :rtype: requests.Response
    """
    parts, hostname, port, address = resolve_public_address(url)
    host = hostname if port == DEFAULT_PORTS[parts.scheme] else f"{hostname}:{port}"
    literal = f"[{address.split('%', 1)[0]}]" if ":" in address else address
    pinned_url = urlunsplit((parts.scheme, f"{literal}:{port}", parts.path, parts.query, ""))
    auth = (parts.username, parts.password or "") if parts.username else None
    with requests.Session() as session:
        # Ignore proxy settings and .netrc, a proxy would resolve the hostname again
        session.trust_env = False
        session.mount("https://", PinnedHostnameAdapter(hostname))
        return session.post(
            pinned_url,
            json=payload,
            headers={"Host": host},
            auth=auth,
            timeout=TIMEOUT,
            allow_redirects=False,
        )
