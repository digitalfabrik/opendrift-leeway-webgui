"""
URL configuration for the leeway application.
See :mod:`~opendrift_leeway_webgui.core.urls` for the other namespaces of this project.

For more information on this file, see :doc:`django:topics/http/urls`.
"""

from django.urls import include, path

from .views import (
    AccessTokenCreateView,
    AccessTokenListView,
    AccessTokenRevokeView,
    IndexRedirectView,
    LeewaySimulationCreateView,
    LeewaySimulationDeleteView,
    LeewaySimulationDetailView,
    LeewaySimulationDocumentation,
    LeewaySimulationLatestSearchPatternView,
    LeewaySimulationListView,
    LeewaySimulationSearchPatternView,
    RegistrationView,
    SimulationFileView,
    WebhookCreateView,
    WebhookDeleteView,
    WebhookListView,
    WebhookTestView,
)

#: The url patterns of this module (see :doc:`django:topics/http/urls`)
urlpatterns = [
    path("", IndexRedirectView.as_view(), name="index"),
    path(
        "documentation/",
        LeewaySimulationDocumentation.as_view(),
        name="simulation_documentation",
    ),
    path(
        "simulations/",
        include(
            [
                path("", LeewaySimulationListView.as_view(), name="simulation_list"),
                path("new/", LeewaySimulationCreateView.as_view(), name="simulation_form"),
                path(
                    "latest/search-pattern/",
                    LeewaySimulationLatestSearchPatternView.as_view(),
                    name="simulation_latest_search_pattern",
                ),
                path(
                    "<pk>/",
                    LeewaySimulationDetailView.as_view(),
                    name="simulation_detail",
                ),
                path(
                    "<pk>/search-pattern/",
                    LeewaySimulationSearchPatternView.as_view(),
                    name="simulation_search_pattern",
                ),
                path(
                    "<pk>/delete/",
                    LeewaySimulationDeleteView.as_view(),
                    name="simulation_delete",
                ),
            ]
        ),
    ),
]

urlpatterns += [
    path(
        "simulation-files/<path:path>",
        SimulationFileView.as_view(),
        name="simulation_file",
    ),
    path("accounts/register/<str:token>/", RegistrationView.as_view(), name="register"),
    path(
        "access-tokens/",
        include(
            [
                path("", AccessTokenListView.as_view(), name="access_token_list"),
                path("add/", AccessTokenCreateView.as_view(), name="access_token_create"),
                path("revoke/", AccessTokenRevokeView.as_view(), name="access_token_revoke"),
            ]
        ),
    ),
    path(
        "webhooks/",
        include(
            [
                path("", WebhookListView.as_view(), name="webhook_list"),
                path("add/", WebhookCreateView.as_view(), name="webhook_create"),
                path("<pk>/delete/", WebhookDeleteView.as_view(), name="webhook_delete"),
                path("<pk>/test/", WebhookTestView.as_view(), name="webhook_test"),
            ]
        ),
    ),
]
