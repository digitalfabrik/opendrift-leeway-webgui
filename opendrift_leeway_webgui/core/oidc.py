"""
Helpers for the optional OpenID Connect login (e.g. via Keycloak)
"""

import logging

from django.contrib.auth import get_user_model
from mozilla_django_oidc.auth import default_username_algo

logger = logging.getLogger(__name__)


def generate_username(email, claims):
    """
    Generate the username for a user which is created on the first OIDC login.

    The ``preferred_username`` claim of the identity provider is used if it is still available,
    otherwise the username is derived from the e-mail address.

    :param email: The e-mail address of the user
    :type email: str

    :param claims: The claims returned by the identity provider
    :type claims: dict

    :return: The username for the new user
    :rtype: str
    """
    user_model = get_user_model()
    username = str(claims.get("preferred_username") or "").strip()
    max_length = user_model._meta.get_field(user_model.USERNAME_FIELD).max_length
    if username and len(username) <= max_length and not user_model.objects.filter(username__iexact=username).exists():
        return username
    logger.info("Preferred username %r is not available, deriving the username from the e-mail address", username)
    return default_username_algo(email, claims)
