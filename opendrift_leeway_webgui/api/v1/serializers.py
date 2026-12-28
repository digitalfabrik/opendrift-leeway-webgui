import math

from rest_framework import serializers

from ...leeway.models import LeewaySimulation
from ...leeway.tasks import run_leeway_simulation


class LeewaySimulationSerializer(serializers.ModelSerializer):
    """
    Serializer for the Leeway Simulations. Inherits from
    `serializers.ModelSerializer`.
    """

    #: Show username instead of id
    username = serializers.ReadOnlyField(source="user.username")

    #: Expose the model's error property (last line of traceback)
    error = serializers.ReadOnlyField()

    #: True once simulation_finished is set
    completed = serializers.SerializerMethodField()

    def get_completed(self, obj):
        """
        :param obj: The simulation instance
        :type obj: ~opendrift_leeway_webgui.leeway.models.LeewaySimulation
        :rtype: bool
        """
        return obj.simulation_finished is not None

    class Meta:
        """
        Define model and the corresponding fields
        """

        #: The model class for this serializer
        model = LeewaySimulation

        #: Exclude user field because the username is shown instead
        exclude = ["user"]

        #: Set example values for drf-spectacular Swagger documentation
        extra_kwargs = {
            "duration": {"default": 12, "help_text": "Length of simulation in hours."},
            "radius": {
                "default": 1000,
                "help_text": "Radius in meters for distributing particles around start coordinates.",
            },
        }

        #: Define fields which are shown when retrieving simulations,
        #: but cannot be set when creating new ones
        read_only_fields = [
            "uuid",
            "img",
            "netcdf",
            "geojson",
            "traceback",
            "simulation_started",
            "simulation_finished",
            "error",
            "completed",
        ]

    def create(self, validated_data):
        simulation = LeewaySimulation.objects.create(**validated_data)
        run_leeway_simulation.apply_async([simulation.uuid])
        return simulation


class FiniteFloatField(serializers.FloatField):
    """
    A number, without the special values ``nan`` and ``inf`` which Python accepts as float
    """

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not math.isfinite(value):
            self.fail("invalid")
        return value


class SearchPatternQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Query parameters for planning search patterns
    """

    latitude = FiniteFloatField(
        min_value=-90, max_value=90, help_text="Latitude of the search vessel in decimal degrees."
    )
    longitude = FiniteFloatField(
        min_value=-180, max_value=180, help_text="Longitude of the search vessel in decimal degrees."
    )
    time = serializers.DateTimeField(
        required=False,
        help_text="Time of the vessel position (ISO 8601, UTC unless an offset is given). Defaults to now.",
    )
    speed = FiniteFloatField(min_value=0.01, help_text="Speed of the search vessel in knots.")
    spacing = FiniteFloatField(
        min_value=0.01, help_text="Track spacing, the distance between the legs, in nautical miles."
    )
    sweep_width = FiniteFloatField(
        required=False,
        min_value=0.01,
        help_text=(
            "Sweep width in nautical miles. It does not change the patterns and is only used "
            "for `swept_share`. Defaults to the track spacing."
        ),
    )
    containment = FiniteFloatField(
        default=90,
        min_value=1,
        max_value=99,
        help_text="Share of the simulated positions covered by the search area in percent.",
    )


class SearchPatternGpxQuerySerializer(SearchPatternQuerySerializer):  # pylint: disable=abstract-method
    """
    Query parameters for exporting a search pattern as GPX route
    """

    opencpn = serializers.BooleanField(
        default=False,
        help_text="Add the OpenCPN extensions (planned speed, departure and waypoint symbols).",
    )


class PositionSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    A geographic position
    """

    latitude = serializers.FloatField()
    longitude = serializers.FloatField()


class WaypointSerializer(PositionSerializer):  # pylint: disable=abstract-method
    """
    A waypoint of a search pattern over ground
    """

    name = serializers.CharField(help_text="`CSP` for the commence search point, then `WP01`, `WP02`, ...")
    time = serializers.DateTimeField(help_text="Arrival time (UTC).")
    course = serializers.FloatField(
        allow_null=True,
        help_text="True course over ground from the previous waypoint (for the CSP: from the vessel) in degrees.",
    )
    distance = serializers.FloatField(
        help_text="Distance from the previous waypoint (for the CSP: from the vessel) in nautical miles."
    )


class SearchPatternSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    A planned search pattern. If it could not be planned, ``ok`` is false and only
    ``id``, ``name`` and ``reason`` are given.
    """

    id = serializers.CharField()
    name = serializers.CharField()
    ok = serializers.BooleanField(help_text="Whether the pattern could be planned.")
    reason = serializers.CharField(allow_null=True, help_text="Why the pattern could not be planned.")
    transit_hours = serializers.FloatField(
        required=False, help_text="Time from the vessel position to the commence search point."
    )
    search_hours = serializers.FloatField(required=False, help_text="Time from the commence search point to the end.")
    total_hours = serializers.FloatField(required=False)
    search_start = serializers.DateTimeField(required=False)
    search_end = serializers.DateTimeField(required=False)
    track_length = serializers.FloatField(
        required=False, help_text="Length of the search track over ground in nautical miles."
    )
    swept_share = serializers.FloatField(
        required=False,
        help_text=(
            "Share (0 to 1) of the simulated positions afloat at the start of the search "
            "which pass within half the sweep width of the vessel."
        ),
    )
    reference_time = serializers.DateTimeField(
        required=False,
        help_text="Time for which `datum` and `search_area` are given, usually the middle of the search.",
    )
    datum = PositionSerializer(required=False, help_text="Mean of the simulated positions afloat.")
    search_area = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Outline of the search area at `reference_time` as GeoJSON polygon, null for the track line search. "
            "The area changes during the search and the legs of parallel sweep and creeping line follow it."
        ),
    )
    required_until = serializers.DateTimeField(
        required=False, help_text="The simulation has to reach at least this far for the plan to be reliable."
    )
    required_duration_hours = serializers.FloatField(
        required=False, help_text="The same as duration of the simulation in hours."
    )
    beyond_simulation = serializers.BooleanField(
        required=False,
        help_text=(
            "The search ends after the simulation. The drift is assumed to stop there, so the plan is unreliable."
        ),
    )
    waypoints = WaypointSerializer(many=True, required=False)


class SearchPatternsSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The search patterns planned for a simulation
    """

    simulation_start = serializers.DateTimeField()
    simulation_end = serializers.DateTimeField()
    vessel_before_simulation = serializers.BooleanField(
        help_text="The vessel position is from before the start of the simulation."
    )
    patterns = SearchPatternSerializer(many=True)


class ParticlesQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Query parameters for the simulated positions
    """

    time = serializers.DateTimeField(
        required=False,
        help_text="ISO 8601, UTC unless an offset is given. Defaults to the end of the simulation.",
    )


class ParticlesSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The simulated positions at a point in time
    """

    time = serializers.DateTimeField(help_text="The requested time, limited to the simulation period.")
    afloat = serializers.ListField(
        child=serializers.ListField(child=serializers.FloatField(), min_length=2, max_length=2),
        help_text="Positions `[longitude, latitude]` of the simulated objects which are afloat.",
    )
    stranded = serializers.ListField(
        child=serializers.ListField(child=serializers.FloatField(), min_length=2, max_length=2),
        help_text="Positions `[longitude, latitude]` of the simulated objects which have stranded by then.",
    )


class DriftParticleSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    A simulated object during the simulation
    """

    afloat_until = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "The time from which the object is no longer afloat because it stranded or left the "
            "simulation, null if it drifts until the end. From then on it is not part of the search."
        ),
    )
    positions = serializers.ListField(
        child=serializers.ListField(child=serializers.FloatField(), min_length=2, max_length=2),
        help_text=(
            "Position `[longitude, latitude]` at each of the `times`. An object which is no longer "
            "afloat stays at its last position."
        ),
    )


class DriftSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    The simulated positions at all time steps of the simulation
    """

    times = serializers.ListField(child=serializers.DateTimeField(), help_text="The time steps of the simulation.")
    particles = DriftParticleSerializer(many=True)
