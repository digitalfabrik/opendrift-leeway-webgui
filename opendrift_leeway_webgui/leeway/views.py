import mimetypes
from pathlib import Path

from django.conf import settings
from django.contrib import auth, messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.views.generic import TemplateView
from django.views.generic.base import RedirectView, View
from django.views.generic.detail import DetailView
from django.views.generic.edit import CreateView, DeleteView
from django.views.generic.list import ListView
from knox.models import AuthToken

from .forms import LeewaySimulationForm, RegistrationForm, WebhookForm
from .models import InvitationToken, LeewaySimulation, Webhook
from .search_pattern import PATTERNS
from .tasks import deliver_webhook, run_leeway_simulation


class IndexRedirectView(RedirectView):
    """
    Redirect the index to the form view
    """

    pattern_name = settings.LOGIN_REDIRECT_URL


class LeewaySimulationDocumentation(TemplateView):
    """
    Display end user documentation for using the tool
    """

    template_name = "leeway/leewaysimulation_documentation.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["SERVER_EMAIL"] = settings.SERVER_EMAIL
        return context


class LeewaySimulationCreateView(LoginRequiredMixin, CreateView):
    """
    The view for rendering and submitting the simulation form
    """

    model = LeewaySimulation
    form_class = LeewaySimulationForm
    success_url = reverse_lazy("simulation_form")

    def form_invalid(self, form):
        """
        When the form is invalid, show an error message
        """
        messages.error(self.request, ("An error occurred. Simulation could not be started."))
        return super().form_invalid(form)

    def form_valid(self, form):
        """
        When the form is valid, set the current user and save the simulation
        """
        run_leeway_simulation.apply_async([form.instance.uuid])
        form.instance.user = self.request.user
        messages.success(
            self.request,
            (
                f"Request saved. You will receive an e-mail to {self.request.user.email} when "
                f"the simulation is finished.\nYour request ID is {form.instance.uuid}."
            ),
        )
        return super().form_valid(form)


# pylint: disable=too-many-ancestors
class LeewaySimulationListView(LoginRequiredMixin, ListView):
    """
    View for rendering the simulations list
    """

    model = LeewaySimulation
    context_object_name = "simulations"

    def get_queryset(self):
        """
        Only return simulations of the current user
        """
        return super().get_queryset().filter(user=self.request.user)


class LeewaySimulationDetailView(LoginRequiredMixin, DetailView):
    """
    View for rendering the simulation details
    """

    model = LeewaySimulation

    def get_queryset(self):
        """
        Only return simulations of the current user to prevent viewing other users' simulations
        """
        return super().get_queryset().filter(user=self.request.user)


class LeewaySimulationSearchPatternView(LoginRequiredMixin, DetailView):
    """
    View for planning search patterns for a search vessel on top of the simulated drift.
    The patterns are calculated by the API (see :mod:`~opendrift_leeway_webgui.leeway.search_pattern`),
    the page only sends the vessel data to it and draws the response.
    """

    #: The model of this :class:`~django.views.generic.detail.DetailView`
    model = LeewaySimulation
    #: The template to render (see :class:`~django.views.generic.base.TemplateResponseMixin`)
    template_name = "leeway/leewaysimulation_search_pattern.html"

    def get_queryset(self):
        """
        Only return simulations of the current user to prevent viewing other users' simulations
        """
        return super().get_queryset().filter(user=self.request.user)

    def get_context_data(self, **kwargs):
        """
        Add the available patterns, which are listed before the first response of the API
        """
        context = super().get_context_data(**kwargs)
        context["patterns"] = PATTERNS
        return context


class LeewaySimulationLatestSearchPatternView(LoginRequiredMixin, RedirectView):
    """
    Redirect to the search pattern view of the latest finished simulation of the current user.
    If there is no such simulation yet, redirect to the simulation list instead.
    """

    def get_redirect_url(self, *args, **kwargs):
        """
        Determine the latest finished simulation which has a GeoJSON result

        :return: The url of the search pattern view, or of the simulation list as fallback
        :rtype: str
        """
        simulation = (
            LeewaySimulation.objects.filter(
                user=self.request.user,
                simulation_finished__isnull=False,
                geojson__isnull=False,
            )
            .exclude(geojson="")
            .order_by("-simulation_finished")
            .first()
        )
        if simulation is None:
            messages.info(self.request, "You do not have a finished simulation yet.")
            return reverse("simulation_list")
        return reverse("simulation_search_pattern", kwargs={"pk": simulation.pk})


class LeewaySimulationDeleteView(LoginRequiredMixin, DeleteView):
    """
    View for rendering the simulation details
    """

    model = LeewaySimulation
    success_url = reverse_lazy("simulation_list")

    def get_queryset(self):
        """
        Only return simulations of the current user to prevent deleting other users' simulations
        """
        return super().get_queryset().filter(user=self.request.user)


class RegistrationView(CreateView):
    """
    Public registration form for new users arriving via an invitation token link.

    The token is embedded in the URL. If it does not exist or has already been
    used, a 404 is raised. On successful registration the token is consumed and
    the new user is logged in automatically.
    """

    form_class = RegistrationForm
    template_name = "registration/register.html"

    def _get_unused_token(self):
        """
        Return the unused :class:`~.models.InvitationToken` for the URL kwarg, or raise 404.
        """
        token = InvitationToken.objects.filter(token=self.kwargs["token"], used_by__isnull=True).first()
        if token is None:
            raise Http404
        return token

    def get(self, request, *args, **kwargs):
        """
        Render the registration form, or 404 if the token is invalid/used.
        """
        self._get_unused_token()
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        """
        Save the new user, consume the token, and log the user in.
        """
        invitation = self._get_unused_token()
        user = form.save()
        invitation.used_by = user
        invitation.save()
        auth.login(self.request, user)
        return super().form_valid(form)

    def get_success_url(self):
        """
        Redirect to the simulation form after successful registration.
        """
        return reverse_lazy("simulation_form")


class WebhookListView(LoginRequiredMixin, ListView):
    """
    List the current user's webhooks and provide an inline form for adding new ones.
    """

    model = Webhook
    context_object_name = "webhooks"

    def get_queryset(self):
        """
        Only return webhooks belonging to the current user.
        """
        return super().get_queryset().filter(user=self.request.user)

    def get_context_data(self, **kwargs):
        """
        Inject a blank :class:`~.forms.WebhookForm` for the inline add form.
        """
        context = super().get_context_data(**kwargs)
        context["form"] = WebhookForm()
        return context


class WebhookCreateView(LoginRequiredMixin, CreateView):
    """
    Handle the webhook creation form POST and assign the webhook to the current user.
    """

    model = Webhook
    form_class = WebhookForm
    success_url = reverse_lazy("webhook_list")

    def form_valid(self, form):
        """
        Set the current user before saving.
        """
        form.instance.user = self.request.user
        return super().form_valid(form)

    def form_invalid(self, form):
        """
        On invalid input re-render the list page with errors.
        """
        webhooks = Webhook.objects.filter(user=self.request.user)
        return self.render_to_response(self.get_context_data(form=form, webhooks=webhooks))

    def get_template_names(self):
        return ["leeway/webhook_list.html"]


class WebhookDeleteView(LoginRequiredMixin, DeleteView):
    """
    Confirm and delete a webhook owned by the current user.
    """

    model = Webhook
    success_url = reverse_lazy("webhook_list")

    def get_queryset(self):
        """
        Scope deletions to the current user's webhooks.
        """
        return super().get_queryset().filter(user=self.request.user)


class WebhookTestView(LoginRequiredMixin, View):
    """
    Queue a test webhook delivery for the given webhook using the all-zeroes UUID.
    """

    TEST_UUID = "00000000-0000-0000-0000-000000000000"

    def post(self, request, pk):
        """
        Dispatch a test delivery task and redirect back to the webhook list.
        """
        webhook = Webhook.objects.filter(pk=pk, user=request.user).first()
        if webhook is None:
            raise Http404
        deliver_webhook.apply_async([webhook.pk, self.TEST_UUID])
        messages.success(request, f"Test delivery queued for {webhook.url}.")
        return redirect("webhook_list")


class AccessTokenListView(LoginRequiredMixin, ListView):
    """
    List the current user's API access tokens and provide a button for generating new ones.

    Only tokens without expiration date are listed. Short-lived tokens obtained
    via the API login endpoint are not shown.
    """

    #: The model of this :class:`~django.views.generic.list.ListView`
    model = AuthToken
    #: The name of the token list in the template context
    context_object_name = "access_tokens"
    #: The template to render (see :class:`~django.views.generic.base.TemplateResponseMixin`)
    template_name = "leeway/access_token_list.html"

    def get_queryset(self):
        """
        Only return non-expiring tokens belonging to the current user.
        """
        return super().get_queryset().filter(user=self.request.user, expiry__isnull=True).order_by("-created")


class AccessTokenCreateView(AccessTokenListView):
    """
    Generate a new API access token without expiration date for the current user.

    The token is only stored as a hash, so it is rendered exactly once in the
    response to this request and cannot be retrieved again afterwards.
    """

    #: Tokens can only be generated via POST
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        """
        Create the token and re-render the token list including the new plain text token.
        """
        _, token = AuthToken.objects.create(user=request.user, expiry=None)
        # pylint: disable=attribute-defined-outside-init
        self.object_list = self.get_queryset()
        response = self.render_to_response(self.get_context_data(new_token=token))
        response["Cache-Control"] = "no-store"
        return response


class AccessTokenRevokeView(LoginRequiredMixin, View):
    """
    Revoke one of the current user's API access tokens.
    """

    def post(self, request):
        """
        Delete the token identified by the submitted digest and redirect back to the token list.
        """
        deleted, _ = AuthToken.objects.filter(
            user=request.user, expiry__isnull=True, digest=request.POST.get("digest", "")
        ).delete()
        if not deleted:
            raise Http404
        messages.success(request, "Access token revoked.")
        return redirect("access_token_list")


class SimulationFileView(LoginRequiredMixin, View):
    """
    Serve simulation output files (PNG, NetCDF) with login and ownership protection.

    The filename stem must match the UUID of an existing simulation owned by the
    requesting user. Any other request is rejected with 403 or 404.
    """

    ALLOWED_EXTENSIONS = {".png", ".nc", ".geojson"}

    def get(self, request, path):
        """
        Serve the requested simulation file if the user owns it.
        """
        if "\x00" in path:
            raise Http404

        if Path(path).name != path:
            raise Http404

        if Path(path).suffix not in self.ALLOWED_EXTENSIONS:
            raise Http404

        base_dir = Path(settings.SIMULATION_OUTPUT).resolve()
        file_path = (base_dir / path).resolve()

        try:
            file_path.relative_to(base_dir)
        except ValueError as exc:
            raise Http404 from exc

        if not file_path.is_file():
            raise Http404

        uuid_str = file_path.stem
        try:
            simulation = LeewaySimulation.objects.get(uuid=uuid_str)
        except (LeewaySimulation.DoesNotExist, ValueError) as exc:
            raise Http404 from exc

        if simulation.user != request.user:
            return HttpResponseForbidden("You do not have permission to access this file.")

        content_type, _ = mimetypes.guess_type(str(file_path))
        return FileResponse(
            file_path.open("rb"),
            content_type=content_type or "application/octet-stream",
        )
