import logging
import re
import uuid

from django.http import Http404, HttpResponse
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from knox.views import LoginView as KnoxLoginView
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.authentication import BasicAuthentication, SessionAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ...leeway import search_pattern
from .serializers import (
    DriftSerializer,
    LeewaySimulationSerializer,
    ParticlesQuerySerializer,
    ParticlesSerializer,
    SearchPatternGpxQuerySerializer,
    SearchPatternQuerySerializer,
    SearchPatternsSerializer,
)

logger = logging.getLogger(__name__)


class ResultNotUsable(APIException):
    """
    The simulation has no result (yet) from which search patterns can be planned
    """

    status_code = status.HTTP_409_CONFLICT
    default_detail = "This simulation has no result yet."
    default_code = "result_not_usable"


class LoginView(KnoxLoginView):
    """
    Obtain an API token with username and password via HTTP Basic authentication
    """

    #: Allow obtaining a token with username and password or an existing session
    authentication_classes = (BasicAuthentication, SessionAuthentication)

    @extend_schema(
        summary="Obtain an API token",
        description=(
            "Authenticate with your username and password via HTTP Basic "
            "authentication (header `Authorization: Basic <base64(username:password)>`) "
            "to obtain a new API token. No request body is required.\n\n"
            "Use the returned token in subsequent requests with the header "
            "`Authorization: Token <token>`.\n\n"
            "Example: `curl -X POST -u username:password "
            "https://leeway.tuerantuer.org/api/v1/auth/login/`"
        ),
        request=None,
        responses=inline_serializer(
            name="LoginResponse",
            fields={
                "expiry": serializers.DateTimeField(allow_null=True),
                "token": serializers.CharField(),
            },
        ),
        tags=["auth"],
    )
    def post(self, request, format=None):  # pylint: disable=redefined-builtin
        return super().post(request, format=format)


# pylint: disable=too-many-ancestors
class LeewaySimulationViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    A viewset for simulations of the authenticated user, with the option to

    - Create new simulations
    - List all existing simulations
    - Retrieve a single simulation record
    - Plan search patterns for a finished simulation
    """

    #: Only enable this viewset for authenticated users
    permission_classes = (IsAuthenticated,)

    #: The serializer to use for simulations
    serializer_class = LeewaySimulationSerializer

    #: Use UUID as the lookup field instead of the integer primary key
    lookup_field = "uuid"

    def get_queryset(self):
        """
        Only return the simulations of the current user
        """
        return self.request.user.leewaysimulation_set.all()

    def perform_create(self, serializer):
        """
        Automatically set the user field on creation
        """
        serializer.save(user=self.request.user)

    def get_drift_model(self):
        """
        Load the result of the requested simulation

        :raises ResultNotUsable: If the simulation has no result or it has no time steps
        :return: The simulation and the model of its drift
        :rtype: tuple
        """
        simulation = self.get_object()
        if not simulation.geojson:
            raise ResultNotUsable()
        try:
            return simulation, search_pattern.load_model(simulation.geojson.path)
        except FileNotFoundError as exc:
            raise ResultNotUsable("The result of this simulation is no longer available.") from exc
        except search_pattern.DriftResultError as exc:
            raise ResultNotUsable(str(exc)) from exc

    @staticmethod
    def get_search(request, model, serializer_class):
        """
        Validate the query parameters of a search

        :param request: The current request
        :type request: ~rest_framework.request.Request
        :param model: The model of the drift
        :type model: ~opendrift_leeway_webgui.leeway.search_pattern.DriftModel
        :param serializer_class: The serializer for the query parameters
        :type serializer_class: type
        :return: The validated parameters, the vessel and the options of the search
        :rtype: tuple
        """
        serializer = serializer_class(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data
        vessel = search_pattern.make_vessel(
            model,
            params["latitude"],
            params["longitude"],
            params.get("time") or timezone.now(),
            params["speed"],
        )
        options = search_pattern.Options(
            params["spacing"],
            params.get("sweep_width", params["spacing"]),
            params["containment"] / 100,
        )
        return params, vessel, options

    @extend_schema(
        summary="Plan search patterns",
        description=(
            "Plan all search patterns for a search vessel on top of the simulated drift. "
            "The patterns move with the drift: the waypoints are positions over ground and "
            "already include the drift during the search. Request the patterns again "
            "whenever position, time or speed of the vessel change.\n\n"
            "The legs of the parallel sweep and of the creeping line follow the search area "
            "while it grows and turns during the search: each leg is planned for the search "
            "area at the time at which it is sailed. `search_area` is the area in the middle "
            "of the search, so early legs are shorter and late legs longer than its outline.\n\n"
            "Simulated objects which have stranded are left out of the search area. "
            "The plan is a decision aid and does not replace coordination with the "
            "responsible rescue coordination centre."
        ),
        parameters=[SearchPatternQuerySerializer],
        responses=SearchPatternsSerializer,
        tags=["search patterns"],
    )
    @action(detail=True, url_path="search-patterns")
    def search_patterns(self, request, **kwargs):
        """
        Plan all search patterns for the simulation
        """
        _, model = self.get_drift_model()
        _, vessel, options = self.get_search(request, model, SearchPatternQuerySerializer)
        return Response(search_pattern.plan_patterns(model, vessel, options))

    @extend_schema(
        summary="Export a search pattern as GPX route",
        description=(
            "The route starts at the commence search point (CSP), followed by the waypoints "
            "of the pattern. The vessel position is not part of the route."
        ),
        parameters=[
            OpenApiParameter(
                "pattern",
                OpenApiTypes.STR,
                OpenApiParameter.PATH,
                enum=[pattern.id for pattern in search_pattern.PATTERNS],
            ),
            SearchPatternGpxQuerySerializer,
        ],
        responses={(200, "application/gpx+xml"): OpenApiTypes.STR},
        tags=["search patterns"],
    )
    @action(detail=True, url_path=r"search-patterns/(?P<pattern>[a-z-]+)/gpx")
    def search_pattern_gpx(self, request, pattern=None, **kwargs):
        """
        Export one search pattern for the simulation as GPX route
        """
        try:
            pattern = search_pattern.get_pattern(pattern)
        except KeyError as exc:
            raise Http404 from exc
        simulation, model = self.get_drift_model()
        params, vessel, options = self.get_search(request, model, SearchPatternGpxQuerySerializer)
        try:
            plan = search_pattern.plan(model, vessel, options, pattern)
        except search_pattern.PlanningError as exc:
            raise ResultNotUsable(str(exc)) from exc
        name = f"{simulation.name or simulation.uuid} {pattern.name}"
        gpx = search_pattern.to_gpx(
            model,
            plan,
            name,
            timezone.now(),
            guid=(lambda: str(uuid.uuid4())) if params["opencpn"] else None,
        )
        filename = re.sub(r"[^A-Za-z0-9]+", "-", name + (" opencpn" if params["opencpn"] else ""))
        return HttpResponse(
            gpx,
            content_type="application/gpx+xml",
            headers={"Content-Disposition": f'attachment; filename="{filename.strip("-").lower()}.gpx"'},
        )

    @extend_schema(
        summary="Simulated positions at a point in time",
        description=(
            "The positions of the simulated objects at a point in time, e.g. at the "
            "`reference_time` of a search pattern. Positions between the time steps of "
            "the simulation are interpolated."
        ),
        parameters=[ParticlesQuerySerializer],
        responses=ParticlesSerializer,
        tags=["search patterns"],
    )
    @action(detail=True)
    def particles(self, request, **kwargs):
        """
        Return the simulated positions at a point in time
        """
        _, model = self.get_drift_model()
        serializer = ParticlesQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(search_pattern.describe_particles(model, serializer.validated_data.get("time")))

    @extend_schema(
        summary="Simulated positions at all time steps",
        description=(
            "The positions of the simulated objects at every time step of the simulation, "
            "to show the drift over time without further requests. Interpolate linearly "
            "between two time steps for the positions in between. An object is afloat at "
            "a time before its `afloat_until`."
        ),
        responses=DriftSerializer,
        tags=["search patterns"],
    )
    @action(detail=True)
    def drift(self, request, **kwargs):
        """
        Return the simulated positions at all time steps
        """
        _, model = self.get_drift_model()
        return Response(search_pattern.describe_drift(model))
