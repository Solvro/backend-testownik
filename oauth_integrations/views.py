import logging

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.http import Http404, QueryDict
from django.urls import reverse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import (
    AccessToken,
    RefreshToken,
    get_application_model,
)
from oauth2_provider.oauth2_validators import is_valid_resource_uri
from oauth2_provider.scopes import get_scopes_backend
from oauth2_provider.views.mixins import OAuthLibMixin
from rest_framework import mixins, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from oauth_integrations.serializers import AuthorizationDecisionSerializer, AuthorizedAppSerializer
from users.models import AccountType

logger = logging.getLogger(__name__)

GUEST_NOT_ALLOWED_CODE = "guest_not_allowed"
GUEST_NOT_ALLOWED_MESSAGE = "Guest accounts cannot connect apps. Sign in with USOS or email first."


def _oauth_error_redirect_url(oauth_error):
    redirect_uri = oauth_error.redirect_uri or ""
    separator = "&" if "?" in redirect_uri else "?"
    return redirect_uri + separator + oauth_error.urlencoded


def _friendly_oauth_error_message(error):
    oauth_error = error.oauthlib_error
    error_code = getattr(oauth_error, "error", "") or "invalid_request"
    description = getattr(oauth_error, "description", "") or ""

    if "client_id" in description:
        return "The app could not be verified. Check that its client metadata document URL is correct."
    if "redirect_uri" in description:
        return "The redirect URI is not allowed for this app. Check the app's client metadata document."
    if "code_challenge" in description or "PKCE" in description:
        return "The app did not send a valid PKCE challenge. Ask the app to retry the connection."
    if error_code == "unsupported_response_type":
        return "This authorization request uses an unsupported response type."
    if error_code == "invalid_scope":
        return "The app requested an invalid or unsupported scope."
    return "The authorization request is invalid. Ask the app to start the connection again."


def _log_oauth_toolkit_error(message, error, *, client_id="", redirect_uri=""):
    oauth_error = error.oauthlib_error
    error_code = getattr(oauth_error, "error", "") or "unknown"
    if error_code == "access_denied":
        message = "OAuth authorization denied by user"
        log = logger.info
    else:
        log = logger.warning
    log(
        "%s: error=%s description=%s client_id=%s redirect_uri=%s",
        message,
        error_code,
        getattr(oauth_error, "description", "") or "",
        client_id,
        redirect_uri,
    )


def _application_client_metadata(application):
    try:
        return application.cimd_metadata
    except ObjectDoesNotExist:
        return None


def _application_client_uri(application):
    cimd_metadata = _application_client_metadata(application)
    if cimd_metadata is not None:
        return cimd_metadata.client_uri
    return getattr(application, "client_uri", "")


def _application_logo_uri(application):
    cimd_metadata = _application_client_metadata(application)
    if cimd_metadata is not None:
        return cimd_metadata.logo_uri

    logo = getattr(application, "logo_uri", "")
    if logo:
        return logo

    if hasattr(application, "testownik_metadata") and application.testownik_metadata.logo_uri:
        return application.testownik_metadata.logo_uri

    return ""


class AuthorizationRequestAPIView(OAuthLibMixin, APIView):
    """JSON OAuth consent API consumed by the frontend authorize page."""

    permission_classes = [IsAuthenticated]

    def _get_application(self, client_id):
        return get_application_model().objects.filter(client_id=client_id).first()

    def _guest_response(self, request):
        """A guest account is throwaway, so no app may be granted access to it."""
        if request.user.account_type != AccountType.GUEST:
            return None
        logger.info("Guest user tried to authorize an OAuth client: user_id=%s", request.user.pk)
        raise PermissionDenied(detail=GUEST_NOT_ALLOWED_MESSAGE, code=GUEST_NOT_ALLOWED_CODE)

    def _request_with_authorization_params(self, request, params):
        raw_request = request._request
        original_get = raw_request.GET
        original_query_string = raw_request.META.get("QUERY_STRING", "")
        original_user = raw_request.user

        query = QueryDict("", mutable=True)
        for key, value in params.items():
            if isinstance(value, list):
                query.setlist(key, [str(item) for item in value])
            elif value is not None:
                query[key] = str(value)
        query_string = query.urlencode()
        raw_request.GET = query
        raw_request.META["QUERY_STRING"] = query_string
        raw_request.user = request.user
        return raw_request, original_get, original_query_string, original_user

    def _restore_request(self, raw_request, original_get, original_query_string, original_user):
        raw_request.GET = original_get
        raw_request.META["QUERY_STRING"] = original_query_string
        raw_request.user = original_user

    def _validate_params(self, request, params):
        client_id = params.get("client_id", "")

        raw_request, original_get, original_query_string, original_user = self._request_with_authorization_params(
            request, params
        )
        try:
            scopes, credentials = self.validate_authorization_request(raw_request)
        except OAuthToolkitError as error:
            _log_oauth_toolkit_error(
                "OAuth authorization request validation failed",
                error,
                client_id=client_id,
                redirect_uri=params.get("redirect_uri", ""),
            )
            oauth_error = error.oauthlib_error
            if getattr(oauth_error, "redirect_uri", None):
                return None, None, Response({"redirect_url": _oauth_error_redirect_url(oauth_error)})
            raise ValidationError(_friendly_oauth_error_message(error))
        except Exception:
            logger.exception("Unexpected OAuth authorization request validation failure: client_id=%s", client_id)
            raise
        finally:
            self._restore_request(raw_request, original_get, original_query_string, original_user)

        resources = params.getlist("resource") if isinstance(params, QueryDict) else params.get("resource", [])
        if isinstance(resources, str):
            resources = [resources]
        if not all(is_valid_resource_uri(resource) for resource in resources):
            raise ValidationError("Invalid resource indicator.")
        if resources:
            credentials["resource"] = resources

        return scopes, credentials, None

    @extend_schema(
        responses={
            200: OpenApiTypes.OBJECT,
            400: OpenApiResponse(description="Invalid authorization parameters"),
            403: OpenApiResponse(description=GUEST_NOT_ALLOWED_MESSAGE),
        }
    )
    def get(self, request):
        guest_response = self._guest_response(request)
        if guest_response is not None:
            return guest_response

        scopes, credentials, error_response = self._validate_params(request, request.query_params)
        if error_response is not None:
            return error_response

        application = self._get_application(credentials["client_id"])
        if application is None:
            raise ValidationError("Invalid OAuth client.")

        all_scopes = get_scopes_backend().get_all_scopes()
        return Response(
            {
                "client_id": application.client_id,
                "client_name": application.name,
                "client_uri": _application_client_uri(application),
                "logo_uri": _application_logo_uri(application),
                "redirect_uri": credentials["redirect_uri"],
                "scopes": [{"value": scope, "description": all_scopes[scope]} for scope in scopes],
            }
        )

    @extend_schema(
        request=AuthorizationDecisionSerializer,
        responses={
            200: {"type": "object", "properties": {"redirect_url": {"type": "string"}}},
            400: OpenApiResponse(description="Invalid authorization decision"),
            403: OpenApiResponse(description=GUEST_NOT_ALLOWED_MESSAGE),
        },
    )
    def post(self, request):
        guest_response = self._guest_response(request)
        if guest_response is not None:
            return guest_response

        serializer = AuthorizationDecisionSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning("Invalid OAuth authorization decision payload: errors=%s", serializer.errors)
            raise ValidationError(serializer.errors)

        authorization_params = serializer.validated_data["authorization_params"]
        scopes, credentials, error_response = self._validate_params(request, authorization_params)
        if error_response is not None:
            return error_response

        requested_scopes = set(scopes)
        approved_scopes = serializer.validated_data["scopes"]
        if not set(approved_scopes).issubset(requested_scopes):
            logger.warning(
                "OAuth authorization decision included unrequested scopes: client_id=%s approved=%s requested=%s",
                authorization_params.get("client_id", ""),
                approved_scopes,
                scopes,
            )
            raise ValidationError("Approved scopes must be a subset of the requested scopes.")

        allow = serializer.validated_data["allow"]
        scope_string = " ".join(approved_scopes)

        raw_request, original_get, original_query_string, original_user = self._request_with_authorization_params(
            request, authorization_params
        )
        try:
            redirect_url, _headers, _body, _status = self.create_authorization_response(
                request=raw_request,
                scopes=scope_string,
                credentials=credentials,
                allow=allow,
            )
        except OAuthToolkitError as error:
            _log_oauth_toolkit_error(
                "OAuth authorization response creation failed",
                error,
                client_id=authorization_params.get("client_id", ""),
                redirect_uri=credentials.get("redirect_uri", ""),
            )
            oauth_error = error.oauthlib_error
            if getattr(oauth_error, "redirect_uri", None):
                return Response({"redirect_url": _oauth_error_redirect_url(oauth_error)})
            raise ValidationError(_friendly_oauth_error_message(error))
        except Exception:
            logger.exception(
                "Unexpected OAuth authorization response creation failure: client_id=%s",
                authorization_params.get("client_id", ""),
            )
            raise
        finally:
            self._restore_request(raw_request, original_get, original_query_string, original_user)

        return Response({"redirect_url": redirect_url})


class AuthorizationServerMetadataView(APIView):
    """RFC 8414 — OAuth 2.0 Authorization Server Metadata."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        issuer = settings.OAUTH_ISSUER_URL.rstrip("/")
        return Response(
            {
                "issuer": issuer,
                "authorization_endpoint": f"{settings.FRONTEND_URL}/oauth/authorize",
                "token_endpoint": request.build_absolute_uri(reverse("oauth2_provider:token")),
                "revocation_endpoint": request.build_absolute_uri(reverse("oauth2_provider:revoke-token")),
                "introspection_endpoint": request.build_absolute_uri(reverse("oauth2_provider:introspect")),
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "client_id_metadata_document_supported": True,
                "scopes_supported": list(settings.OAUTH2_PROVIDER["SCOPES"].keys()),
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_basic",
                    "client_secret_post",
                ],
            }
        )


class ProtectedResourceMetadataView(APIView):
    """RFC 9728 — OAuth 2.0 Protected Resource Metadata."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        issuer = settings.OAUTH_ISSUER_URL.rstrip("/")
        return Response(
            {
                "resource": request.build_absolute_uri(reverse("mcp_server_streamable_http_endpoint")),
                "authorization_servers": [issuer],
                "scopes_supported": list(settings.OAUTH2_PROVIDER["SCOPES"].keys()),
            }
        )


class AuthorizedAppsViewSet(mixins.ListModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet):
    """Manage OAuth apps authorized by the current user."""

    permission_classes = [IsAuthenticated]
    serializer_class = AuthorizedAppSerializer
    lookup_url_kwarg = "client_id"

    def check_permissions(self, request):
        super().check_permissions(request)
        if isinstance(request.auth, AccessToken) and (
            request.auth.application is None or request.auth.application.client_id != "testownik-mobile"
        ):
            raise PermissionDenied("Managing connected apps requires the Testownik app.")

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AccessToken.objects.none()
        tokens = AccessToken.objects.filter(user=self.request.user).select_related("application").order_by("-created")
        seen = set()
        apps = []
        for token in tokens:
            app = token.application
            if app is None or app.client_id in seen:
                continue
            seen.add(app.client_id)
            apps.append(
                {
                    "client_id": app.client_id,
                    "oauth_application_id": app.client_id,
                    "client_name": app.name,
                    "client_uri": _application_client_uri(app),
                    "logo_uri": _application_logo_uri(app),
                    "created": token.created,
                    "scopes": token.scope,
                }
            )
        return apps

    def destroy(self, request, *args, **kwargs):
        client_id = kwargs.get(self.lookup_url_kwarg)
        if not client_id:
            raise ValidationError("client_id is required")
        try:
            return super().destroy(request, *args, **kwargs)
        except Http404:
            raise NotFound("No tokens found for this app")

    def get_object(self):
        client_id = self.kwargs.get(self.lookup_url_kwarg)
        application = self._get_application_for_revoke(client_id)
        if application is None or not self._has_user_tokens(application):
            raise Http404
        self.check_object_permissions(self.request, application)
        return application

    def perform_destroy(self, application):
        refresh_deleted, _ = RefreshToken.objects.filter(
            user=self.request.user,
            application=application,
        ).delete()
        access_deleted, _ = AccessToken.objects.filter(
            user=self.request.user,
            application=application,
        ).delete()
        if refresh_deleted == 0 and access_deleted == 0:
            raise Http404

    def _get_application_for_revoke(self, client_id):
        return get_application_model().objects.filter(client_id=client_id).first()

    def _has_user_tokens(self, application):
        return (
            AccessToken.objects.filter(user=self.request.user, application=application).exists()
            or RefreshToken.objects.filter(user=self.request.user, application=application).exists()
        )
