from datetime import timedelta

from django.db.models import Prefetch
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, PolymorphicProxySerializer, extend_schema, extend_schema_view
from rest_framework import generics, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ParseError, PermissionDenied, ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from quizzes.permissions import IsInternalApiRequest
from users.models import User

from .models import (
    AIAccountLimit,
    AIChatConversation,
    AIModel,
    AIQuizGenerationJob,
    AIQuizGenerationSource,
    AIUsageEvent,
    AIUsageSettings,
    AIUserLimitOverride,
)
from .permissions import CanManageAILimits, HasAIStatsPermission
from .quiz_generator.errors import QuizGenerationError, QuizGenerationInProgress, QuizGenerationQuotaExceeded
from .quiz_generator.service import expire_stale_jobs, start_quiz_generation
from .selectors import get_admin_stats, get_admin_users
from .serializers import (
    AdminPermissionsSerializer,
    AdminStatsQuerySerializer,
    AdminStatsSerializer,
    AdminUserSerializer,
    AdminUsersQuerySerializer,
    AIAccountLimitSerializer,
    AIChatConversationListSerializer,
    AIChatConversationSerializer,
    AILimitsResetSerializer,
    AIModelSerializer,
    AIUsageEventSerializer,
    AIUsageSettingsSerializer,
    AIUsageSummarySerializer,
    AIUserLimitOverrideResponseSerializer,
    AIUserLimitOverrideSerializer,
    AvailableAIModelsSerializer,
    GenerateQuizFromPDFSerializer,
    InternalQuotaCheckSerializer,
    InternalUsageReportSerializer,
    MyUsageQuerySerializer,
    QuizGenerationErrorSerializer,
    QuizGenerationInProgressSerializer,
    QuizGenerationJobSerializer,
    QuizGenerationJobSummarySerializer,
    QuotaDecisionSerializer,
    ThrottledSerializer,
    UsageReportResultSerializer,
)
from .services import (
    AIUsageAccessDenied,
    available_models_for_user,
    check_quota,
    get_usage_summary,
    record_usage,
    reset_all_limits,
    soft_delete_model,
)

INTERNAL_API_KEY_HEADER = OpenApiParameter(
    name="Api-Key",
    type=OpenApiTypes.STR,
    location=OpenApiParameter.HEADER,
    required=True,
    description="Internal service API key.",
)

AI_ACCESS_DENIED_MESSAGES = {
    "account_disabled": "This account is disabled.",
    "ai_disabled": "AI features are disabled for this account.",
}


class AIUsagePagination(LimitOffsetPagination):
    default_limit = 50
    max_limit = 100


class InternalQuotaCheckView(generics.GenericAPIView):
    permission_classes = (IsInternalApiRequest,)
    serializer_class = InternalQuotaCheckSerializer

    @extend_schema(
        auth=[],
        parameters=[INTERNAL_API_KEY_HEADER],
        request=InternalQuotaCheckSerializer,
        responses={
            status.HTTP_200_OK: QuotaDecisionSerializer,
            status.HTTP_409_CONFLICT: QuotaDecisionSerializer,
            status.HTTP_429_TOO_MANY_REQUESTS: QuotaDecisionSerializer,
        },
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = generics.get_object_or_404(User, pk=serializer.validated_data["user_id"])
        try:
            result = check_quota(
                user,
                estimated_input_tokens=serializer.validated_data.get("estimated_input_tokens"),
                scope=serializer.validated_data.get("scope"),
                requested_model=serializer.validated_data.get("requested_model"),
                available_providers=serializer.validated_data.get("available_providers"),
            )
        except AIUsageAccessDenied as error:
            raise PermissionDenied(
                detail=AI_ACCESS_DENIED_MESSAGES.get(error.code, "AI access denied."),
                code=error.code,
            ) from error
        response_status = (
            status.HTTP_409_CONFLICT
            if result["exceeded_window"] == "model_unavailable"
            else status.HTTP_200_OK
            if result["allowed"]
            else status.HTTP_429_TOO_MANY_REQUESTS
        )
        return Response(QuotaDecisionSerializer(result).data, status=response_status)


class InternalUsageReportView(generics.GenericAPIView):
    permission_classes = (IsInternalApiRequest,)
    serializer_class = InternalUsageReportSerializer

    @extend_schema(
        auth=[],
        parameters=[INTERNAL_API_KEY_HEADER],
        request=InternalUsageReportSerializer,
        responses={
            status.HTTP_200_OK: UsageReportResultSerializer,
            status.HTTP_201_CREATED: UsageReportResultSerializer,
        },
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data.copy()
        user = generics.get_object_or_404(User, pk=data.pop("user_id"))
        try:
            event, created = record_usage(user=user, **data)
        except ValueError as error:
            raise ValidationError("Unable to process the usage report.") from error
        result = UsageReportResultSerializer({"id": event.id, "credits": event.credits, "created": created})
        return Response(
            result.data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MyUsageView(generics.GenericAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = AIUsageSummarySerializer

    @extend_schema(parameters=[MyUsageQuerySerializer], responses=AIUsageSummarySerializer)
    def get(self, request):
        query = MyUsageQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        summary = get_usage_summary(request.user, query.validated_data["days"])
        return Response(self.get_serializer(summary).data)


class AvailableModelsView(generics.GenericAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = AvailableAIModelsSerializer

    @extend_schema(responses=AvailableAIModelsSerializer)
    def get(self, request):
        models = list(available_models_for_user(request.user))
        available_ids = {model.model for model in models}
        settings = AIUsageSettings.objects.select_related("default_model", "fallback_model").get(pk=1)
        configured_default = settings.default_model_id
        default_model = (
            configured_default
            if configured_default in available_ids
            else next(
                (model.model for model in models),
                None,
            )
        )
        fallback_model = (
            settings.fallback_model
            if settings.fallback_model and settings.fallback_model.active and settings.fallback_model.deleted_at is None
            else None
        )
        return Response(
            self.get_serializer(
                {
                    "default_model": default_model,
                    "fallback_model": fallback_model,
                    "models": models,
                }
            ).data
        )


class AdminPermissionsView(generics.GenericAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = AdminPermissionsSerializer

    @extend_schema(responses=AdminPermissionsSerializer)
    def get(self, request):
        user = request.user
        permissions = {
            "view_stats": user.is_superuser or user.has_perm("ai.view_ai_usage_stats"),
            "manage_limits": user.is_superuser or user.has_perm("ai.manage_ai_limits"),
        }
        return Response(self.get_serializer(permissions).data)


class ChatListView(generics.ListAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = AIChatConversationListSerializer
    pagination_class = AIUsagePagination
    queryset = AIChatConversation.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return AIChatConversation.objects.filter(user=self.request.user).select_related("quiz")


class ChatDetailView(generics.RetrieveDestroyAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = AIChatConversationSerializer
    lookup_url_kwarg = "conversation_id"
    queryset = AIChatConversation.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return AIChatConversation.objects.filter(user=self.request.user).prefetch_related("messages__model")


class BulkConfigurationView(generics.GenericAPIView):
    permission_classes = (CanManageAILimits,)
    filter_backends = ()

    def get(self, request):
        return Response(self.get_serializer(self.get_queryset(), many=True).data)

    def put(self, request):
        serializer = self.get_serializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


@extend_schema_view(
    get=extend_schema(responses=AIAccountLimitSerializer(many=True)),
    put=extend_schema(
        request=AIAccountLimitSerializer(many=True),
        responses=AIAccountLimitSerializer(many=True),
    ),
)
class AdminLimitsView(BulkConfigurationView):
    serializer_class = AIAccountLimitSerializer
    queryset = AIAccountLimit.objects.all()


class AdminLimitsResetView(generics.GenericAPIView):
    permission_classes = (CanManageAILimits,)
    serializer_class = AILimitsResetSerializer

    @extend_schema(request=None, responses=AILimitsResetSerializer)
    def post(self, request):
        return Response(self.get_serializer({"reset_at": reset_all_limits()}).data)


class AdminModelViewSet(viewsets.ModelViewSet):
    permission_classes = (CanManageAILimits,)
    serializer_class = AIModelSerializer
    queryset = AIModel.objects.not_deleted()
    http_method_names = ("get", "post", "put", "patch", "delete", "head", "options")
    lookup_value_regex = r"[^/]+"

    @extend_schema(request=AIModelSerializer(many=True), responses=AIModelSerializer(many=True))
    @action(detail=False, methods=("put",), url_path="bulk")
    def bulk(self, request):
        serializer = self.get_serializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def perform_destroy(self, instance):
        try:
            soft_delete_model(instance)
        except ValueError as error:
            raise ValidationError({"detail": "Unable to delete this model."}) from error


class AdminSettingsView(generics.RetrieveUpdateAPIView):
    permission_classes = (CanManageAILimits,)
    serializer_class = AIUsageSettingsSerializer
    queryset = AIUsageSettings.objects.all()
    http_method_names = ("get", "put", "head", "options")

    def get_object(self):
        return AIUsageSettings.load()


class AdminUserOverrideView(generics.GenericAPIView):
    permission_classes = (CanManageAILimits,)
    serializer_class = AIUserLimitOverrideSerializer
    queryset = AIUserLimitOverride.objects.all()

    def _user(self, user_id):
        return generics.get_object_or_404(User, pk=user_id)

    @extend_schema(responses=AIUserLimitOverrideResponseSerializer)
    def get(self, request, user_id):
        override = AIUserLimitOverride.objects.filter(user=self._user(user_id)).first()
        return Response(self.get_serializer(override).data if override else {})

    def put(self, request, user_id):
        user = self._user(user_id)
        override = AIUserLimitOverride.objects.filter(user=user).first()
        serializer = self.get_serializer(override, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(user=user)
        return Response(serializer.data)

    def delete(self, request, user_id):
        AIUserLimitOverride.objects.filter(user=self._user(user_id)).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminUsersView(generics.GenericAPIView):
    permission_classes = (HasAIStatsPermission,)
    serializer_class = AdminUserSerializer
    queryset = User.objects.none()
    filter_backends = ()

    @extend_schema(parameters=[AdminUsersQuerySerializer], responses=AdminUserSerializer(many=True))
    def get(self, request):
        query = AdminUsersQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        rows = get_admin_users(
            query=query.validated_data["q"],
            overrides_only=query.validated_data["overrides_only"],
        )
        return Response(self.get_serializer(rows, many=True).data)


class AdminUserEventsView(generics.ListAPIView):
    permission_classes = (HasAIStatsPermission,)
    serializer_class = AIUsageEventSerializer
    pagination_class = AIUsagePagination
    queryset = AIUsageEvent.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return AIUsageEvent.objects.filter(user_id=self.kwargs["user_id"]).select_related("user", "quiz", "model")


class AdminStatsView(generics.GenericAPIView):
    permission_classes = (HasAIStatsPermission,)
    serializer_class = AdminStatsSerializer

    @extend_schema(parameters=[AdminStatsQuerySerializer], responses=AdminStatsSerializer)
    def get(self, request):
        query = AdminStatsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(self.get_serializer(get_admin_stats(**query.validated_data)).data)


class QuizGenerationThrottle(UserRateThrottle):
    """Limits requests per server process, and started generations across all of them.

    The cache behind UserRateThrottle is local to a process, so the jobs in the
    database are counted as well.
    """

    scope = "ai_quiz_generation"
    rate = "5/m"

    def allow_request(self, request, view):
        # The database first: super() counts every request it allows, so a retry refused here
        # would otherwise prolong the wait.
        self.db_wait = None
        now = timezone.now()
        window = timedelta(seconds=self.duration)
        started = list(
            AIQuizGenerationJob.objects.filter(user=request.user, created_at__gt=now - window)
            .order_by("-created_at")
            .values_list("created_at", flat=True)[: self.num_requests]
        )
        if len(started) >= self.num_requests:
            self.db_wait = (started[-1] + window - now).total_seconds()
            return False
        return super().allow_request(request, view)

    def wait(self):
        return super().wait() if self.db_wait is None else self.db_wait


def _flat_errors(serializer):
    """Field errors as plain lists; a ListField reports the errors of its items by index."""
    return {
        field: [message for item in errors.values() for message in item] if isinstance(errors, dict) else errors
        for field, errors in serializer.errors.items()
    }


def _own_generation_jobs(user):
    """The user's jobs without their uploads, after failing those whose worker is gone."""
    jobs = AIQuizGenerationJob.objects.filter(user=user)
    expire_stale_jobs(jobs)
    return jobs.prefetch_related(Prefetch("sources", AIQuizGenerationSource.objects.defer("data")))


class GenerateQuizView(generics.GenericAPIView):
    """Queue a quiz generation from a PDF (POST) or list your recent generations (GET)."""

    permission_classes = (IsAuthenticated,)
    serializer_class = GenerateQuizFromPDFSerializer
    parser_classes = (MultiPartParser, FormParser)
    queryset = AIQuizGenerationJob.objects.none()  # For the schema; requests filter by user below.
    recent_jobs = 20

    def get_throttles(self):
        # Polling is cheap; only starting a generation is limited.
        return [QuizGenerationThrottle()] if self.request.method == "POST" else []

    @extend_schema(responses={status.HTTP_200_OK: QuizGenerationJobSummarySerializer(many=True)})
    def get(self, request):
        jobs = _own_generation_jobs(request.user).defer("result")[: self.recent_jobs]
        return Response(QuizGenerationJobSummarySerializer(jobs, many=True).data)

    @extend_schema(
        request={"multipart/form-data": GenerateQuizFromPDFSerializer},
        responses={
            status.HTTP_202_ACCEPTED: QuizGenerationJobSerializer,
            status.HTTP_400_BAD_REQUEST: QuizGenerationErrorSerializer,
            status.HTTP_403_FORBIDDEN: QuizGenerationErrorSerializer,
            status.HTTP_409_CONFLICT: PolymorphicProxySerializer(
                component_name="QuizGenerationConflict",
                serializers=[QuizGenerationInProgressSerializer, QuotaDecisionSerializer],
                resource_type_field_name=None,
            ),
            status.HTTP_429_TOO_MANY_REQUESTS: PolymorphicProxySerializer(
                component_name="QuizGenerationTooManyRequests",
                serializers=[QuotaDecisionSerializer, ThrottledSerializer],
                resource_type_field_name=None,
            ),
            status.HTTP_503_SERVICE_UNAVAILABLE: QuizGenerationErrorSerializer,
        },
    )
    def post(self, request):
        try:
            payload = request.data
        except ParseError:
            return Response(
                {"code": "invalid_request", "detail": "The request body could not be parsed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=payload)
        if not serializer.is_valid():
            # One 400 body for this endpoint: field errors travel under "errors".
            return Response(
                {"code": "invalid_request", "detail": "The request is invalid.", "errors": _flat_errors(serializer)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = serializer.validated_data

        try:
            job = start_quiz_generation(
                user=request.user,
                pdf_files=data["pdf_files"],
                question_count=data["question_count"],
                difficulty=data["difficulty"],
                model=data.get("model") or None,
            )
        except AIUsageAccessDenied as error:
            return Response({"code": error.code}, status=status.HTTP_403_FORBIDDEN)
        except QuizGenerationQuotaExceeded as error:
            response_status = (
                status.HTTP_409_CONFLICT
                if error.decision["exceeded_window"] == "model_unavailable"
                else status.HTTP_429_TOO_MANY_REQUESTS
            )
            return Response(QuotaDecisionSerializer(error.decision).data, status=response_status)
        except QuizGenerationInProgress as error:
            return Response(
                {"code": error.code, "detail": error.message, "job_id": error.job_id}, status=error.status_code
            )
        except QuizGenerationError as error:
            return Response({"code": error.code, "detail": error.message}, status=error.status_code)
        job = _own_generation_jobs(request.user).get(pk=job.pk)  # Inline task backends may have finished it.
        return Response(QuizGenerationJobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class QuizGenerationJobView(generics.RetrieveAPIView):
    """Poll one of your quiz generations for its stage, progress and result."""

    permission_classes = (IsAuthenticated,)
    serializer_class = QuizGenerationJobSerializer
    lookup_url_kwarg = "job_id"

    def get_queryset(self):
        return _own_generation_jobs(self.request.user)
