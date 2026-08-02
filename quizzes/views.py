import logging
import urllib.parse
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Avg, Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.html import escape
from django.utils.module_loading import import_string
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from rest_framework import generics, mixins, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    AuthenticationFailed,
    MethodNotAllowed,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from notifications.models import NotificationType
from notifications.utils import send_notification
from quizzes.models import (
    Answer,
    Comment,
    Folder,
    FolderType,
    Question,
    Quiz,
    QuizRating,
    QuizSession,
    QuizVersionSource,
    SharedDriveMember,
    SharedDriveRole,
    SharedQuiz,
)
from quizzes.permissions import (
    DELETED_OWNER_QUIZ_MESSAGE,
    DELETED_QUIZ_MESSAGE,
    HasOAuthQuizScopeForMethods,
    IsCommentAuthorOrReadOnly,
    IsFolderOwner,
    IsQuestionReadable,
    IsQuizCreator,
    IsQuizCreatorOrCollaboratorOrReadOnly,
    IsQuizReadable,
    IsRatingUserOrReadOnly,
    IsSharedQuizCreatorOrReadOnly,
    accessible_quizzes_q,
    is_internal_api_request,
    not_guest_owned_q,
    quiz_is_deleted,
    require_drive_role,
    user_has_quiz_read_access,
)
from quizzes.serializers import (
    AnswerRecordSerializer,
    AnswerSerializer,
    BulkCreateQuestionsSerializer,
    CommentSerializer,
    FolderSerializer,
    LibraryItemSerializer,
    MoveFolderSerializer,
    MoveQuizSerializer,
    QuestionSerializer,
    QuizMetaDataSerializer,
    QuizMetaDataWithQuestionSerializer,
    QuizRatingSerializer,
    QuizSearchResultSerializer,
    QuizSerializer,
    QuizSessionSerializer,
    QuizStatsSerializer,
    QuizVersionDetailSerializer,
    QuizVersionSerializer,
    RecordAnswerSerializer,
    SharedDriveFolderCreateSerializer,
    SharedDriveMemberCreateSerializer,
    SharedDriveMemberRoleSerializer,
    SharedDriveMemberSerializer,
    SharedDriveSerializer,
    SharedDriveUpdateSerializer,
    SharedQuizSerializer,
    quiz_with_content,
)
from quizzes.services.history import (
    decode_snapshot,
    ensure_baseline,
    question_source,
    record_created,
    restore_payload,
    snapshot_upload_objects,
    track_quiz_change,
)
from quizzes.services.metadata import get_preview_question
from quizzes.services.notifications import (
    notify_quiz_shared_to_groups,
    notify_quiz_shared_to_users,
)
from quizzes.services.operations import (
    UNSET,
    QuizOperationError,
    get_random_recent_question,
    grouped_search_quizzes,
    record_quiz_answer,
    reset_readable_session,
)
from quizzes.services.stats import (
    get_quiz_hardest_questions,
    get_quiz_hourly_stats,
    get_quiz_sessions_stats,
    get_quiz_stats,
    get_quiz_timeline_stats,
)
from quizzes.throttling import CopyQuizThrottle, QuizStatsThrottle
from quizzes.utils import parse_include_values, parse_positive_int_query_param
from users.account_levels import active_grants_prefetch
from users.models import AccountType

logger = logging.getLogger(__name__)

ALLOWED_STATS_SCOPES = {"me", "all"}


def resolve_default_authentication_classes():
    configured_classes = settings.REST_FRAMEWORK.get("DEFAULT_AUTHENTICATION_CLASSES", [])
    return [
        import_string(auth_class) if isinstance(auth_class, str) else auth_class for auth_class in configured_classes
    ]


def resolve_stats_scope_user(request, quiz):
    scope = request.query_params.get("scope", "me")
    if scope not in ALLOWED_STATS_SCOPES:
        raise ValidationError({"scope": "Invalid value. Allowed values are: me, all."})

    if scope == "all":
        if not quiz.can_edit(request.user):
            raise PermissionDenied("You do not have permission to view global statistics for this quiz.")
        return None

    return request.user


def resolve_session_stats_user(request):
    scope = request.query_params.get("scope", "me")
    if scope != "me":
        raise ValidationError({"scope": "Invalid value. Sessions statistics only support scope=me."})

    return request.user


class RandomQuestionView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Get random question from recent quizzes",
        responses={
            200: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "text": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "quiz_id": {"type": "string", "format": "uuid"},
                        "quiz_title": {"type": "string"},
                    },
                },
                description="Randomly selected question from user's recent quizzes",
            ),
            401: OpenApiResponse(description="Unauthorized"),
            404: OpenApiResponse(description="No quizzes found"),
        },
        examples=[
            OpenApiExample(
                "Random question response",
                value={
                    "id": "q1",
                    "text": "What is the capital of France?",
                    "options": ["Paris", "London", "Berlin", "Madrid"],
                    "quiz_id": "123e4567-e89b-12d3-a456-426614174000",
                    "quiz_title": "Geography Quiz",
                },
                status_codes=["200"],
            )
        ],
    )
    def get(self, request):
        try:
            random_question = get_random_recent_question(request.user)
        except QuizOperationError as exc:
            return Response({"error": exc.message}, status=exc.status_code)

        return Response(
            {
                "id": str(random_question.id),
                "text": random_question.text,
                "answers": AnswerSerializer(random_question.answers.all(), many=True).data,
                "quiz_id": random_question.quiz.id,
                "quiz_title": random_question.quiz.title,
            }
        )


class LastUsedQuizzesView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = QuizMetaDataSerializer
    pagination_class = LimitOffsetPagination

    @extend_schema(
        summary="Get recently used quizzes",
        responses={
            200: QuizMetaDataSerializer(many=True),
            401: OpenApiResponse(description="Unauthorized"),
        },
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        user_ratings = Prefetch("ratings", queryset=QuizRating.objects.filter(user=user), to_attr="_user_rating")
        return (
            Quiz.objects.filter(sessions__user=user, sessions__is_active=True)
            .filter(Q(folder__owner=user) | not_guest_owned_q())
            .exclude(folder__folder_type=FolderType.TRASH)
            .select_related(
                "creator",
                "creator__photo_image",
                "creator__custom_photo_image",
                "folder",
                "folder__owner",
                "folder__owner__photo_image",
                "folder__owner__custom_photo_image",
            )
            .annotate(
                questions_count=Count("questions", distinct=True),
                avg_rating=Avg("ratings__score"),
                review_count=Count("ratings", distinct=True),
            )
            .prefetch_related(user_ratings, active_grants_prefetch("creator"))
            .order_by("-sessions__updated_at")
            .distinct()
        )


class SearchQuizzesView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Search quizzes",
        responses={
            200: {
                "type": "object",
                "properties": {
                    "user_quizzes": {"type": "array", "items": {"type": "object"}},
                    "shared_quizzes": {"type": "array", "items": {"type": "object"}},
                    "group_quizzes": {"type": "array", "items": {"type": "object"}},
                    "public_quizzes": {"type": "array", "items": {"type": "object"}},
                },
            },
            401: OpenApiResponse(description="Unauthorized"),
            400: OpenApiResponse(description="Missing query parameter"),
        },
        parameters=[
            OpenApiParameter(
                name="query",
                required=True,
                type=str,
                location=OpenApiParameter.QUERY,
                description="Search term for quiz titles",
            )
        ],
    )
    def get(self, request):
        query = urllib.parse.unquote(request.query_params.get("query", ""))
        if not query:
            return Response({"error": "Query parameter is required"}, status=400)

        grouped_quizzes = grouped_search_quizzes(
            request.user,
            query,
            include_public=request.user.account_type == AccountType.STUDENT,
        )
        result = {
            "user_quizzes": QuizSearchResultSerializer(
                grouped_quizzes["user_quizzes"], many=True, context={"request": request}
            ).data,
            "shared_quizzes": QuizSearchResultSerializer(
                grouped_quizzes["shared_quizzes"], many=True, context={"request": request}
            ).data,
            "group_quizzes": QuizSearchResultSerializer(
                grouped_quizzes["group_quizzes"], many=True, context={"request": request}
            ).data,
            "public_quizzes": QuizSearchResultSerializer(
                grouped_quizzes["public_quizzes"], many=True, context={"request": request}
            ).data,
        }

        return Response(result)


# This viewset will only return user's quizzes when listing,
#   but will allow to view all quizzes when retrieving a single quiz.
# This is by design, if the user wants to view shared quizzes,
#   they should use the SharedQuizViewSet and for public quizzes they should use the api_search_quizzes view.
# It will also allow to create, update and delete quizzes only if the user is the creator of the quiz.
@extend_schema_view(
    retrieve=extend_schema(
        parameters=[
            OpenApiParameter(
                name="include",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Comma-separated list of extra data to include. "
                "Available options: 'user_settings', 'current_session'.",
                many=True,
                style="simple",
                enum=["user_settings", "current_session"],
            )
        ]
    )
)
class QuizViewSet(viewsets.ModelViewSet):
    queryset = Quiz.objects.all()
    serializer_class = QuizSerializer
    authentication_classes = [
        OAuth2Authentication,
        *resolve_default_authentication_classes(),
    ]
    permission_classes = [
        permissions.IsAuthenticatedOrReadOnly,
        HasOAuthQuizScopeForMethods,
        IsQuizCreatorOrCollaboratorOrReadOnly,
        IsQuizReadable,
    ]

    def get_queryset(self):
        user = self.request.user

        if self.action == "list":
            if not user.is_authenticated:
                raise NotAuthenticated()

            return (
                Quiz.objects.filter(creator=user, folder__folder_type=FolderType.REGULAR)
                .select_related(
                    "creator",
                    "creator__photo_image",
                    "creator__custom_photo_image",
                    "folder",
                    "folder__owner",
                    "folder__owner__photo_image",
                    "folder__owner__custom_photo_image",
                )
                .annotate(
                    questions_count=Count("questions", distinct=True),
                    avg_rating=Avg("ratings__score"),
                    review_count=Count("ratings", distinct=True),
                )
                .prefetch_related(
                    Prefetch("ratings", queryset=QuizRating.objects.filter(user=user), to_attr="_user_rating"),
                    active_grants_prefetch("creator"),
                )
            )

        queryset = Quiz.objects.all()

        if self.action in ("retrieve", "copy", "metadata", "progress", "record_answer"):
            queryset = queryset.select_related(
                "creator",
                "creator__photo_image",
                "creator__custom_photo_image",
                "folder",
                "folder__owner",
                "folder__owner__photo_image",
                "folder__owner__custom_photo_image",
            ).prefetch_related(
                Prefetch("questions", queryset=Question.objects.select_related("image_upload")),
                Prefetch(
                    "questions__answers",
                    queryset=Answer.objects.select_related("image_upload"),
                ),
                "sharedquiz_set__user",
                active_grants_prefetch("creator"),
                active_grants_prefetch("sharedquiz_set__user"),
            )

        return queryset

    @extend_schema(
        summary="Get quiz metadata",
        description=(
            "Returns quiz metadata with optional preview question. "
            "Requests with a valid Api-Key use internal server-side access rules. "
            "Requests without Api-Key use normal quiz read permissions."
        ),
        parameters=[
            OpenApiParameter(
                name="Api-Key",
                required=False,
                type=str,
                location=OpenApiParameter.HEADER,
                description="Optional internal Api-Key header for server-to-server access",
            ),
            OpenApiParameter(
                name="include",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Comma-separated list of extra data to include. Available options: 'preview_question'.",
                many=True,
                style="simple",
                enum=["preview_question"],
            ),
        ],
        responses={
            200: QuizMetaDataWithQuestionSerializer,
            403: OpenApiResponse(description="Forbidden - no access to quiz metadata"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        permission_classes=[permissions.AllowAny],
        serializer_class=QuizMetaDataWithQuestionSerializer,
    )
    def metadata(self, request, pk=None):
        """
        Get quiz metadata for Next.js server-side rendering.

        Access Rules:
        - Private (0): Only creator
        - Shared (1): Everyone but without preview question and always anonymous
        - Unlisted/Public (≥2): Everyone

        Preview Question Rules:
        - Included only if ?include=preview_question AND visibility ≥ 2
        - Selected based on: no images (q/a), ≥3 answers
        """

        try:
            quiz = (
                Quiz.objects.select_related("folder", "folder__owner")
                .prefetch_related("questions__answers")
                .annotate(questions_count=Count("questions", distinct=True))
                .get(pk=pk)
            )
        except Quiz.DoesNotExist:
            raise NotFound("Quiz not found")

        api_key = request.headers.get("Api-Key")
        has_internal_access = is_internal_api_request(request)
        if api_key and not has_internal_access:
            raise AuthenticationFailed("Invalid Api-Key.")

        user = request.user

        if quiz_is_deleted(quiz):
            message = (
                DELETED_OWNER_QUIZ_MESSAGE
                if user.is_authenticated and quiz.folder.owner == user
                else DELETED_QUIZ_MESSAGE
            )
            raise PermissionDenied(message)

        if has_internal_access:
            is_owner = user.is_authenticated and user.owns_quiz_via_folder(quiz)
            if not is_owner and (quiz.visibility < 1 or quiz.folder.owner.account_type == AccountType.GUEST):
                raise PermissionDenied("You do not have permission to access this quiz metadata.")
        elif not user_has_quiz_read_access(user, quiz):
            raise PermissionDenied("You do not have permission to access this quiz metadata.")

        data = QuizMetaDataSerializer(quiz, context={"request": request}).data

        include_values = parse_include_values(request)
        include_preview = "preview_question" in include_values

        preview_question = None
        question_count = len(quiz.questions.all())

        if include_preview and quiz.visibility >= 2:
            preview_question = get_preview_question(quiz)

        if preview_question:
            data["preview_question"] = QuestionSerializer(preview_question).data
        else:
            data["preview_question"] = None

        if quiz.visibility == 1:
            data["is_anonymous"] = True
            data["creator"] = None

        data["question_count"] = question_count

        return Response(data)

    def perform_create(self, serializer):
        folder_id = self.request.data.get("folder_id")
        if folder_id:
            try:
                folder = Folder.objects.get(pk=folder_id)
            except (Folder.DoesNotExist, ValueError, DjangoValidationError):
                raise ValidationError({"folder_id": "Folder does not exist."})
            if folder.get_shared_drive_root() is not None:
                if not folder.has_shared_drive_permission(self.request.user, SharedDriveRole.CONTRIBUTOR):
                    raise PermissionDenied("Adding a quiz to a shared drive requires contributor role or higher.")
            elif folder.owner != self.request.user:
                raise PermissionDenied("You do not have permission to add a quiz to this folder.")
            if folder.folder_type in Folder.PROTECTED_FOLDER_TYPES:
                raise ValidationError({"folder_id": "Cannot create a quiz directly in archive or trash."})
            quiz = serializer.save(creator=self.request.user, folder=folder)
        else:
            quiz = serializer.save(creator=self.request.user, folder=self.request.user.root_folder)
        source = QuizVersionSource.AI if quiz.is_ai_generated else QuizVersionSource.CREATE
        record_created(quiz, user=self.request.user, source=source)

    def perform_update(self, serializer):
        with track_quiz_change(serializer.instance, user=self.request.user, source=QuizVersionSource.EDITOR) as locked:
            # The serializer's instance may predate another save; number from the DB.
            serializer.instance.version = locked.version
            serializer.save(version=locked.version + 1)

    def perform_destroy(self, instance):
        folder = instance.folder

        if folder.get_shared_drive_root() is not None:
            if not folder.has_shared_drive_permission(self.request.user, SharedDriveRole.QUIZ_MANAGER):
                raise PermissionDenied("Deleting a quiz from a shared drive requires quiz_manager role or higher.")
            instance.delete()
            return

        if folder.owner != self.request.user:
            raise PermissionDenied("Only the folder owner can delete this quiz")

        if folder.folder_type != FolderType.TRASH:
            trash_folder, _ = Folder.objects.get_or_create(
                owner=self.request.user,
                folder_type=FolderType.TRASH,
                defaults={"name": Folder.DEFAULT_TRASH_NAME, "parent": self.request.user.root_folder},
            )
            instance.folder = trash_folder
            instance.archived_at = None
            instance.deleted_at = timezone.now()
            instance.save(update_fields=["folder", "archived_at", "deleted_at", "updated_at"])
        else:
            instance.delete()

    def get_serializer_class(self):
        action_serializers = {
            "list": QuizMetaDataSerializer,
            "metadata": QuizMetaDataWithQuestionSerializer,
            "move": MoveQuizSerializer,
        }
        return action_serializers.get(self.action, QuizSerializer)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["user"] = self.request.user
        return context

    def update(self, request, *args, **kwargs):
        quiz = self.get_object()
        if not quiz.can_edit(request.user):
            raise PermissionDenied("You do not have permission to edit this quiz")
        return super().update(request, *args, **kwargs)

    @action(
        detail=True,
        methods=["post"],
        serializer_class=MoveQuizSerializer,
        permission_classes=[permissions.IsAuthenticated, IsQuizCreator],
    )
    def move(self, request, pk=None):
        quiz = self.get_object()

        serializer = self.get_serializer(
            data=request.data,
            context={**self.get_serializer_context(), "quiz": quiz},
        )
        if serializer.is_valid():
            new_folder_id = serializer.validated_data["folder_id"]
            destination = Folder.objects.get(pk=new_folder_id)
            quiz.folder_id = new_folder_id
            if destination.folder_type == FolderType.ARCHIVE:
                quiz.archived_at = timezone.now()
                quiz.deleted_at = None
            elif destination.folder_type == FolderType.TRASH:
                quiz.archived_at = None
                quiz.deleted_at = timezone.now()
            else:
                quiz.archived_at = None
                quiz.deleted_at = None
            quiz.save(update_fields=["folder_id", "archived_at", "deleted_at", "updated_at"])
            return Response({"status": "Quiz moved successfully"})

        return Response(serializer.errors, status=400)

    @action(
        detail=True,
        methods=["post"],
        url_path="move-to-archive",
        permission_classes=[permissions.IsAuthenticated, IsQuizCreator],
    )
    def move_to_archive(self, request, pk=None):
        quiz = self.get_object()

        if quiz.folder.get_shared_drive_root() is not None:
            return Response(
                {"error": "Quizzes in shared drives cannot be archived. Use delete instead."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if quiz.folder.folder_type == FolderType.ARCHIVE:
            return Response({"status": "Quiz already in archive"}, status=status.HTTP_200_OK)

        archive_folder, _ = Folder.objects.get_or_create(
            owner=request.user,
            folder_type=FolderType.ARCHIVE,
            defaults={"name": Folder.DEFAULT_ARCHIVE_NAME, "parent": request.user.root_folder},
        )

        quiz.folder = archive_folder
        quiz.archived_at = timezone.now()
        quiz.deleted_at = None
        quiz.save(update_fields=["folder", "archived_at", "deleted_at", "updated_at"])
        return Response({"status": "Quiz moved successfully"}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["post"],
        url_path="restore",
        permission_classes=[permissions.IsAuthenticated, IsQuizCreator],
    )
    def restore(self, request, pk=None):
        quiz = self.get_object()

        if quiz.folder.folder_type != FolderType.TRASH:
            return Response({"status": "Quiz is not deleted"}, status=status.HTTP_200_OK)

        quiz.folder = request.user.root_folder
        quiz.archived_at = None
        quiz.deleted_at = None
        quiz.save(update_fields=["folder", "archived_at", "deleted_at", "updated_at"])
        return Response({"status": "Quiz restored successfully"}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["get", "delete"],
        url_path="progress",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
    )
    def progress(self, request, pk=None):
        quiz = self.get_object()

        if request.method == "GET":
            session, _ = QuizSession.get_or_create_active(quiz, request.user)
            return Response(QuizSessionSerializer(session).data)

        elif request.method == "DELETE":
            state = reset_readable_session(request.user, quiz.id)
            return Response(QuizSessionSerializer(state.session).data)

        raise MethodNotAllowed(request.method)

    @extend_schema(
        summary="Get quiz statistics",
        description=(
            "Returns aggregated quiz statistics. "
            "By default (`scope=me`) it returns data for the authenticated user across their sessions. "
            "Use `scope=all` to aggregate data across all users, available only to quiz editors. "
            "`study_time_seconds` reflects active session time only for `scope=me`; "
            "for `scope=all` this field is `null` (use total/average fields instead). "
            "Pass `?include=per_question` to include a per-question breakdown."
        ),
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Stats scope. Use 'me' for current user, 'all' for all users (quiz editors only).",
                enum=["me", "all"],
            ),
            OpenApiParameter(
                name="include",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Extra data to include. Accepts CSV (`?include=per_question`) "
                    "or repeated params (`?include=a&include=b`). "
                    "Available options: 'per_question'."
                ),
                many=True,
                explode=False,
                enum=["per_question"],
            ),
        ],
        responses={
            200: QuizStatsSerializer,
            400: OpenApiResponse(description="Bad request - invalid query parameters"),
            401: OpenApiResponse(description="Unauthorized - authentication required"),
            403: OpenApiResponse(description="Forbidden - no read access to this quiz"),
            404: OpenApiResponse(description="Quiz not found"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stats",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[QuizStatsThrottle],
    )
    def stats(self, request, pk=None):
        """Return aggregated statistics for the current user and this quiz."""
        quiz = self.get_object()

        include_values = parse_include_values(request)
        include_per_question = "per_question" in include_values

        user = resolve_stats_scope_user(request, quiz)

        data = get_quiz_stats(quiz, user, include_per_question=include_per_question)
        serializer = QuizStatsSerializer(instance=data)
        return Response(serializer.data)

    @extend_schema(
        summary="Get quiz timeline statistics",
        description=(
            "Per-day breakdown over the last `days` days (default 30, max 365). "
            "Each entry contains `sessions_count`, `total_answers`, `correct_answers`, "
            "and `total_study_time_seconds` for that calendar day. "
            "Use `scope=all` to aggregate across all users (quiz editors only)."
        ),
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Stats scope. Use 'me' for current user, 'all' for all users (quiz editors only).",
                enum=["me", "all"],
            ),
            OpenApiParameter(
                name="days",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of trailing days to include in the timeline (1-365, default 30).",
            ),
        ],
        responses={
            200: OpenApiResponse(description="Timeline statistics"),
            400: OpenApiResponse(description="Bad request - invalid query parameters"),
            401: OpenApiResponse(description="Unauthorized - authentication required"),
            403: OpenApiResponse(description="Forbidden - no read access to this quiz"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stats/timeline",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[QuizStatsThrottle],
    )
    def stats_timeline(self, request, pk=None):
        """Return timeline statistics (last N days, default 30)."""
        quiz = self.get_object()
        user = resolve_stats_scope_user(request, quiz)
        days = parse_positive_int_query_param(request, "days", default=30, max_value=365)

        data = get_quiz_timeline_stats(quiz, user=user, days=days)
        return Response(data)

    @extend_schema(
        summary="Get per-session statistics",
        description=(
            "Returns one entry per quiz session within the last `days` days "
            "(default 30, max 365), in chronological order. Each entry is a single "
            "data point for line charts of score-over-time and study-time-over-time. "
            "This endpoint only returns sessions for the authenticated user."
        ),
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Stats scope. Only 'me' is supported for this endpoint.",
                enum=["me"],
            ),
            OpenApiParameter(
                name="days",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of trailing days to include (1-365, default 30).",
            ),
        ],
        responses={
            200: OpenApiResponse(description="Per-session statistics"),
            400: OpenApiResponse(description="Bad request - invalid query parameters"),
            401: OpenApiResponse(description="Unauthorized - authentication required"),
            403: OpenApiResponse(description="Forbidden - no read access to this quiz"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stats/sessions",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[QuizStatsThrottle],
    )
    def stats_sessions(self, request, pk=None):
        """Return per-session data points for score / study-time line charts."""
        quiz = self.get_object()
        user = resolve_session_stats_user(request)
        days = parse_positive_int_query_param(request, "days", default=30, max_value=365)

        data = get_quiz_sessions_stats(quiz, user=user, days=days)
        return Response(data)

    @extend_schema(
        summary="Get hardest questions",
        description=(
            "Top N questions by wrong-answer count (default 10, max 100). "
            "Each entry includes `question_id`, `question_text`, `wrong_answers`, and `total_answers`. "
            "Use `scope=all` to aggregate across all users (quiz editors only)."
        ),
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Stats scope. Use 'me' for current user, 'all' for all users (quiz editors only).",
                enum=["me", "all"],
            ),
            OpenApiParameter(
                name="limit",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of hardest questions to return (1-100, default 10).",
            ),
        ],
        responses={
            200: OpenApiResponse(description="Hardest questions statistics"),
            400: OpenApiResponse(description="Bad request - invalid query parameters"),
            401: OpenApiResponse(description="Unauthorized - authentication required"),
            403: OpenApiResponse(description="Forbidden - no read access to this quiz"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stats/hardest-questions",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[QuizStatsThrottle],
    )
    def stats_hardest_questions(self, request, pk=None):
        """Return top N hardest questions (default 10)."""
        quiz = self.get_object()
        user = resolve_stats_scope_user(request, quiz)
        limit = parse_positive_int_query_param(request, "limit", default=10, max_value=100)

        data = get_quiz_hardest_questions(quiz, user=user, limit=limit)
        return Response(data)

    @extend_schema(
        summary="Get hourly activity statistics",
        description=(
            "Number of sessions started per hour-of-day (0-23) in the database timezone. "
            "Always returns 24 entries; missing hours are filled with 0. "
            "Use `scope=all` to aggregate across all users (quiz editors only)."
        ),
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Stats scope. Use 'me' for current user, 'all' for all users (quiz editors only).",
                enum=["me", "all"],
            )
        ],
        responses={
            200: OpenApiResponse(description="Hourly statistics"),
            400: OpenApiResponse(description="Bad request - invalid query parameters"),
            401: OpenApiResponse(description="Unauthorized - authentication required"),
            403: OpenApiResponse(description="Forbidden - no read access to this quiz"),
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="stats/hourly",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[QuizStatsThrottle],
    )
    def stats_hourly(self, request, pk=None):
        """Return radar chart data (activity grouped by hour)."""
        quiz = self.get_object()
        user = resolve_stats_scope_user(request, quiz)

        data = get_quiz_hourly_stats(quiz, user=user)
        return Response(data)

    @action(
        detail=True,
        methods=["post"],
        url_path="answer",
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
    )
    def record_answer(self, request, pk=None):
        """Record an answer for the current session."""
        quiz = self.get_object()

        serializer = RecordAnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        question_id = serializer.validated_data["question_id"]
        if not question_id:
            return Response({"error": "question_id is required"}, status=400)

        selected_answers = serializer.validated_data["selected_answers"]
        next_question_id = request.data.get("next_question", UNSET)
        try:
            result = record_quiz_answer(
                request.user,
                quiz.id,
                question_id,
                selected_answers,
                study_time=request.data.get("study_time") if "study_time" in request.data else None,
                next_question_id=next_question_id,
            )
        except QuizOperationError as exc:
            return Response({"error": exc.message}, status=exc.status_code)

        return Response(AnswerRecordSerializer(result.record).data, status=201)

    @extend_schema(
        summary="Copy quiz to user's library",
        description=(
            "Creates a copy of the quiz. Note that `visibility`, `allow_anonymous`, "
            "and `is_anonymous` fields are NOT copied from the original quiz and "
            "will be reset to their default values."
        ),
        responses={
            201: OpenApiResponse(description="Created copy of quiz"),
            403: OpenApiResponse(description="Forbidden"),
            404: OpenApiResponse(description="Not Found"),
            429: OpenApiResponse(description="Too Many Requests"),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        permission_classes=[permissions.IsAuthenticated, IsQuizReadable],
        throttle_classes=[CopyQuizThrottle],
    )
    @transaction.atomic
    def copy(self, request, pk=None):
        original_quiz = self.get_object()

        suffix = " - kopia"
        max_length = 255
        new_title = original_quiz.title
        if len(new_title) + len(suffix) > max_length:
            new_title = new_title[: max_length - len(suffix)]
        new_title += suffix

        new_quiz = Quiz.objects.create(
            title=new_title,
            description=original_quiz.description,
            creator=request.user,
            folder=request.user.root_folder,
        )

        original_questions = list(original_quiz.questions.all())
        new_questions = []
        for q in original_questions:
            new_questions.append(
                Question(
                    id=uuid.uuid4(),
                    quiz=new_quiz,
                    order=q.order,
                    text=q.text,
                    image_url=q.image_url,
                    image_upload_id=q.image_upload_id,
                    explanation=q.explanation,
                    type=q.type,
                    open_matching=q.open_matching,
                )
            )

        Question.objects.bulk_create(new_questions)

        new_answers = []
        for original_q, new_q in zip(original_questions, new_questions):
            for answer in original_q.answers.all():
                new_answers.append(
                    Answer(
                        question_id=new_q.id,
                        order=answer.order,
                        text=answer.text,
                        image_url=answer.image_url,
                        image_upload_id=answer.image_upload_id,
                        is_correct=answer.is_correct,
                    )
                )

        Answer.objects.bulk_create(new_answers)
        record_created(new_quiz, user=request.user, source=QuizVersionSource.COPY)

        new_quiz = Quiz.objects.prefetch_related("questions__answers").get(pk=new_quiz.pk)

        return Response(
            QuizSerializer(new_quiz, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    def _editable_quiz_for_history(self):
        quiz = self.get_object()
        if not quiz.can_edit(self.request.user):
            raise PermissionDenied("Only editors can see the version history of this quiz")
        return quiz

    @extend_schema(responses={200: QuizVersionSerializer(many=True)})
    @action(
        detail=True,
        methods=["get"],
        url_path="versions",
        permission_classes=[permissions.IsAuthenticated, HasOAuthQuizScopeForMethods],
    )
    def versions(self, request, pk=None):
        """Versions of the quiz content, newest first. Editors only."""
        quiz = self._editable_quiz_for_history()
        if not quiz.versions.exists():
            # A quiz untouched since history began gets its current content as
            # the first version, so the history is never empty.
            with transaction.atomic():
                ensure_baseline(Quiz.objects.select_for_update().get(pk=quiz.pk))
        versions = (
            quiz.versions.select_related("author", "author__photo_image", "author__custom_photo_image")
            .prefetch_related(active_grants_prefetch("author"))
            .defer("snapshot")
        )
        return Response(QuizVersionSerializer(versions, many=True, context={"request": request}).data)

    @extend_schema(responses={200: QuizVersionDetailSerializer})
    @action(
        detail=True,
        methods=["get"],
        url_path=r"versions/(?P<version>[0-9]+)",
        permission_classes=[permissions.IsAuthenticated, HasOAuthQuizScopeForMethods],
    )
    def version_detail(self, request, pk=None, version=None):
        """One version with its full content."""
        quiz = self._editable_quiz_for_history()
        quiz_version = get_object_or_404(quiz.versions.select_related("author"), version=int(version))
        return Response(QuizVersionDetailSerializer(quiz_version, context={"request": request}).data)

    @extend_schema(request=None, responses={200: QuizSerializer})
    @action(
        detail=True,
        methods=["post"],
        url_path=r"versions/(?P<version>[0-9]+)/restore",
        permission_classes=[permissions.IsAuthenticated, HasOAuthQuizScopeForMethods],
    )
    def restore_version(self, request, pk=None, version=None):
        """Brings back the content of a version as a new version. Questions
        and answers removed since keep their original IDs when still free."""
        quiz = self._editable_quiz_for_history()
        if quiz_is_deleted(quiz):
            raise PermissionDenied(DELETED_QUIZ_MESSAGE)
        quiz_version = get_object_or_404(quiz.versions, version=int(version))
        snapshot = decode_snapshot(quiz_version.snapshot)
        uploads = snapshot_upload_objects(snapshot)
        payload = restore_payload(snapshot, uploads)
        with track_quiz_change(
            quiz, user=request.user, source=QuizVersionSource.RESTORE, restored_from=quiz_version.version
        ) as locked:
            # Against the locked quiz, so a stale instance cannot write back old fields.
            serializer = QuizSerializer(
                locked,
                data=payload,
                partial=True,
                # The images were loaded once above; the rows reuse them.
                context={**self.get_serializer_context(), "uploads": uploads},
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()
        quiz = quiz_with_content(quiz.pk)
        return Response(QuizSerializer(quiz, context=self.get_serializer_context()).data)


class SharedQuizViewSet(viewsets.ModelViewSet):
    queryset = SharedQuiz.objects.all()
    serializer_class = SharedQuizSerializer
    permission_classes = [permissions.IsAuthenticated, IsSharedQuizCreatorOrReadOnly]

    def get_queryset(self):
        _filter = (
            Q(user=self.request.user, quiz__visibility__gte=1)
            | Q(
                study_group__in=self.request.user.study_groups.all(),
                quiz__visibility__gte=1,
            )
            | Q(quiz__creator=self.request.user)
            | Q(quiz__folder__owner=self.request.user)
        )
        _filter &= ~Q(quiz__folder__folder_type=FolderType.TRASH)
        if self.request.query_params.get("quiz"):
            _filter &= Q(quiz_id=self.request.query_params.get("quiz"))
        return (
            SharedQuiz.objects.filter(_filter)
            .select_related("user", "user__photo_image", "user__custom_photo_image", "study_group")
            .prefetch_related(
                active_grants_prefetch("user"),
                Prefetch(
                    "quiz",
                    queryset=Quiz.objects.annotate(questions_count=Count("questions", distinct=True))
                    .select_related(
                        "creator",
                        "creator__photo_image",
                        "creator__custom_photo_image",
                        "folder",
                        "folder__owner",
                        "folder__owner__photo_image",
                        "folder__owner__custom_photo_image",
                    )
                    .prefetch_related(active_grants_prefetch("creator")),
                ),
            )
        )

    def perform_create(self, serializer):
        shared_quiz = serializer.save()

        def send_notification():
            if shared_quiz.user:
                notify_quiz_shared_to_users(shared_quiz.quiz, shared_quiz.user)
            elif shared_quiz.study_group:
                notify_quiz_shared_to_groups(shared_quiz.quiz, shared_quiz.study_group)

        transaction.on_commit(send_notification)

    def perform_destroy(self, instance):
        instance.delete()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context.update({"user": self.request.user})
        return context


class ReportQuestionIssueView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Report a quiz question issue",
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "quiz_id": {"type": "string", "format": "uuid"},
                    "question_id": {"type": "string"},
                    "issue": {"type": "string"},
                },
                "required": ["quiz_id", "question_id", "issue"],
            }
        },
        responses={
            201: OpenApiResponse(description="Issue reported successfully"),
            400: OpenApiResponse(description="Missing or invalid data"),
            401: OpenApiResponse(description="Unauthorized"),
            404: OpenApiResponse(description="Quiz not found"),
            500: OpenApiResponse(description="Email sending failed"),
        },
    )
    def post(self, request):
        data = request.data
        if not data.get("quiz_id") or not data.get("question_id") or not data.get("issue"):
            return Response({"error": "Missing data"}, status=400)

        quiz = Quiz.objects.get(id=data.get("quiz_id"))
        if not quiz:
            return Response({"error": "Quiz not found"}, status=404)

        if request.user == quiz.creator:
            return Response(
                {"error": "You cannot report issues with your own questions"},
                status=400,
            )

        try:
            question = Question.objects.get(id=data.get("question_id"), quiz=quiz)
        except Question.DoesNotExist:
            return Response({"error": "Question not found"}, status=404)

        subject = "Zgłoszenie błędu w pytaniu"
        query_params = urllib.parse.urlencode({"scroll_to": f"question-{question.id}"})
        cta_url = f"{settings.FRONTEND_URL}/edit-quiz/{quiz.id}/?{query_params}"

        content = (
            f"{escape(request.user.full_name)} zgłosił błąd w pytaniu "
            f'"{escape(question.text)}" quizu {escape(quiz.title)}.\n\n'
            f"{escape(data.get('issue'))}"
        )

        reply_to = [request.user.email]

        try:
            send_notification(
                user=quiz.creator,
                title="Zgłoszenie błędu w pytaniu",
                content=content,
                notification_type=NotificationType.EMAIL,
                subject=subject,
                cta_url=cta_url,
                cta_text="Przejdź do edycji",
                reply_to=reply_to,
                fail_silently=False,
            )
        except Exception as e:
            logger.exception("Email sending failed: %s", str(e))
            return Response({"error": "Email sending failed"}, status=500)

        return Response({"status": "ok"}, status=201)


class QuestionViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = QuestionSerializer
    queryset = Question.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsQuizCreatorOrCollaboratorOrReadOnly, IsQuestionReadable]

    def perform_create(self, serializer):
        quiz = serializer.validated_data["quiz"]
        source = question_source([serializer.validated_data])
        with track_quiz_change(quiz, user=self.request.user, source=source):
            serializer.save()

    def perform_update(self, serializer):
        with track_quiz_change(serializer.instance.quiz, user=self.request.user, source=QuizVersionSource.QUESTION):
            serializer.save()

    @extend_schema(
        request=BulkCreateQuestionsSerializer,
        responses={201: QuestionSerializer(many=True)},
    )
    @action(detail=False, methods=["post"], url_path="bulk-create")
    def bulk_create(self, request):
        serializer = BulkCreateQuestionsSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        source = question_source(serializer.validated_data["questions"])
        with track_quiz_change(serializer.validated_data["quiz"], user=request.user, source=source):
            questions = serializer.save()
        return Response(
            QuestionSerializer(questions, many=True, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={
            200: OpenApiResponse(
                description="Question deleted successfully",
                response={
                    "type": "object",
                    "properties": {
                        "current_question": {
                            "type": "integer",
                            "format": "uuid",
                            "nullable": True,
                            "description": "ID of the new current question",
                            "example": "123e4567-e89b-12d3-a456-426614174000",
                        },
                    },
                },
            )
        }
    )
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        affected_sessions = QuizSession.objects.filter(current_question=instance, is_active=True)
        new_question = None

        if affected_sessions.exists():
            new_question = instance.quiz.questions.exclude(id=instance.id).order_by("?").first()
            affected_sessions.update(current_question=new_question)

        with track_quiz_change(instance.quiz, user=request.user, source=QuizVersionSource.QUESTION):
            instance.delete()

        return Response({"current_question": new_question.id if new_question else None}, status=status.HTTP_200_OK)


class SharedDriveViewSet(viewsets.ModelViewSet):
    def get_permissions(self):
        if self.action in {"partial_update", "update", "destroy", "member_detail"}:
            return [IsAuthenticated(), require_drive_role(SharedDriveRole.ADMIN)()]
        return [IsAuthenticated(), require_drive_role(SharedDriveRole.VIEWER)()]

    def get_queryset(self):
        return Folder.objects.filter(
            folder_type=FolderType.SHARED_DRIVE,
            shared_drive_users__user=self.request.user,
        ).distinct()

    def get_serializer_class(self):
        if self.action in ("partial_update", "update"):
            return SharedDriveUpdateSerializer
        return SharedDriveSerializer

    def perform_create(self, serializer):
        drive = serializer.save(folder_type=FolderType.SHARED_DRIVE, owner=None)
        SharedDriveMember.objects.create(drive=drive, user=self.request.user, role=SharedDriveRole.ADMIN)

    @transaction.atomic
    def perform_destroy(self, instance):
        instance = Folder.objects.select_for_update().get(pk=instance.pk)
        folder_ids = list(
            Folder.objects.select_for_update()
            .filter(Q(id=instance.id) | Q(shared_drive=instance))
            .values_list("id", flat=True)
        )
        Quiz.objects.filter(folder_id__in=folder_ids).delete()
        instance.delete()

    @action(detail=True, methods=["get", "post"], url_path="members")
    def members(self, request, pk=None):
        drive = self.get_object()

        if request.method == "GET":
            members = drive.shared_drive_users.select_related("user").all()
            return Response(SharedDriveMemberSerializer(members, many=True).data)

        if not drive.has_shared_drive_permission(request.user, SharedDriveRole.ADMIN):
            raise PermissionDenied("Only admins can add members.")

        serializer = SharedDriveMemberCreateSerializer(data=request.data, context={"drive": drive, "request": request})
        serializer.is_valid(raise_exception=True)
        member = serializer.save()
        return Response(SharedDriveMemberSerializer(member).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["patch", "delete"], url_path=r"members/(?P<member_id>[^/.]+)")
    @transaction.atomic
    def member_detail(self, request, pk=None, member_id=None):
        drive = self.get_object()
        drive = Folder.objects.select_for_update().get(pk=drive.pk)

        try:
            member = drive.shared_drive_users.select_for_update().get(id=member_id)
        except SharedDriveMember.DoesNotExist:
            raise NotFound("Member not found.")

        if request.method == "DELETE":
            if member.role == SharedDriveRole.ADMIN:
                remaining_admins = drive.shared_drive_users.filter(role=SharedDriveRole.ADMIN).count()
                if remaining_admins <= 1:
                    raise PermissionDenied(
                        "Cannot remove the last admin. "
                        "Assign the admin role to another member first, or delete the drive."
                    )
            member.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        serializer = SharedDriveMemberRoleSerializer(member, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        new_role = serializer.validated_data.get("role")
        if member.role == SharedDriveRole.ADMIN and new_role and new_role != SharedDriveRole.ADMIN:
            remaining_admins = drive.shared_drive_users.filter(role=SharedDriveRole.ADMIN).count()
            if remaining_admins <= 1:
                raise PermissionDenied("Cannot demote the last admin. Assign the admin role to another member first.")
        serializer.save()
        return Response(SharedDriveMemberSerializer(member).data)

    @action(detail=True, methods=["post"], url_path="leave")
    @transaction.atomic
    def leave(self, request, pk=None):
        drive = self.get_object()
        drive = Folder.objects.select_for_update().get(pk=drive.pk)

        try:
            member = drive.shared_drive_users.select_for_update().get(user=request.user)
        except SharedDriveMember.DoesNotExist:
            raise NotFound("You are not a member of this drive.")

        if member.role == SharedDriveRole.ADMIN:
            remaining_admins = drive.shared_drive_users.filter(role=SharedDriveRole.ADMIN).count()
            if remaining_admins <= 1:
                raise PermissionDenied(
                    "Cannot leave as the last admin. "
                    "Transfer the admin role to another member first, or delete the drive."
                )

        member.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="folders")
    def create_folder(self, request, pk=None):
        drive = self.get_object()

        if not drive.has_shared_drive_permission(request.user, SharedDriveRole.CONTRIBUTOR):
            raise PermissionDenied("Creating folders in a shared drive requires contributor role or higher.")

        serializer = SharedDriveFolderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        parent_id = serializer.validated_data.get("parent_id")
        if parent_id:
            try:
                parent = Folder.objects.get(pk=parent_id)
            except Folder.DoesNotExist:
                raise ValidationError({"parent_id": "Folder does not exist."})
            if parent.get_shared_drive_root() != drive:
                raise ValidationError({"parent_id": "Parent folder must be within this shared drive."})
        else:
            parent = drive

        folder = Folder.objects.create(
            name=serializer.validated_data["name"],
            parent=parent,
            owner=None,
            shared_drive=drive,
            folder_type=FolderType.REGULAR,
        )
        return Response(FolderSerializer(folder).data, status=status.HTTP_201_CREATED)


def _cascade_shared_drive(folder: Folder, shared_drive: Folder | None) -> None:
    """
    Bulk-update shared_drive FK on all descendants of folder.

    Uses BFS level-by-level: one SELECT per depth level to collect all
    descendant IDs, then a single UPDATE — O(depth) queries instead of
    O(total folders) from the naive recursive approach.
    """
    all_ids = []
    current_level = list(Folder.objects.filter(parent=folder).values_list("id", flat=True))
    while current_level:
        all_ids.extend(current_level)
        current_level = list(Folder.objects.filter(parent_id__in=current_level).values_list("id", flat=True))
    if all_ids:
        Folder.objects.filter(id__in=all_ids).update(shared_drive=shared_drive)


class FolderViewSet(viewsets.ModelViewSet):
    serializer_class = FolderSerializer
    queryset = Folder.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsFolderOwner]

    def get_queryset(self):
        return Folder.objects.filter(owner=self.request.user).order_by("-created_at")

    def perform_create(self, serializer):
        parent = serializer.validated_data.get("parent") or self.request.user.root_folder
        serializer.save(owner=self.request.user, parent=parent, shared_drive=parent.get_shared_drive_root())

    def perform_destroy(self, instance):
        if hasattr(instance, "root_owner"):
            raise PermissionDenied("Cannot delete root folder.")
        if instance.folder_type in Folder.PROTECTED_FOLDER_TYPES:
            raise PermissionDenied(f"Cannot delete {instance.get_folder_type_display().lower()} folder.")
        instance.delete()

    @action(detail=True, methods=["post"], serializer_class=MoveFolderSerializer)
    def move(self, request, pk=None):
        folder = self.get_object()

        if folder.folder_type in Folder.PROTECTED_FOLDER_TYPES:
            return Response(
                {"error": f"Cannot move {folder.get_folder_type_display().lower()} folder."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            new_parent_id = serializer.validated_data["parent_id"]
            new_parent = Folder.objects.get(pk=new_parent_id) if new_parent_id else None
            new_shared_drive = new_parent.get_shared_drive_root() if new_parent else None

            folder.parent_id = new_parent_id
            folder.shared_drive = new_shared_drive
            folder.save(update_fields=["parent_id", "shared_drive", "updated_at"])

            _cascade_shared_drive(folder, new_shared_drive)

            return Response({"status": "Folder moved successfully"}, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=400)


class QuizRatingViewSet(viewsets.ModelViewSet):
    """
    Manages quiz ratings for the authenticated user.
    A user can only have one rating per quiz (enforced by unique constraint).
    Users can only rate quizzes they have read access to.
    """

    permission_classes = [permissions.IsAuthenticated, IsRatingUserOrReadOnly]
    serializer_class = QuizRatingSerializer
    queryset = QuizRating.objects.all()
    filterset_fields = ["quiz"]
    ordering_fields = ["created_at", "updated_at", "score"]
    ordering = ["-created_at"]

    def get_queryset(self):
        user = self.request.user
        return (
            QuizRating.objects.filter(accessible_quizzes_q(user))
            .select_related("quiz", "user", "user__photo_image", "user__custom_photo_image")
            .prefetch_related(active_grants_prefetch("user"))
            .distinct()
        )

    def list(self, request, *args, **kwargs):
        if "quiz" not in request.query_params:
            raise ValidationError({"quiz": "This query parameter is required when listing ratings."})
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="me")
    def me(self, request):
        queryset = self.filter_queryset(self.get_queryset().filter(user=request.user))
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def perform_create(self, serializer):
        quiz = serializer.validated_data["quiz"]
        if not user_has_quiz_read_access(self.request.user, quiz):
            raise PermissionDenied("You do not have access to this quiz.")
        serializer.save(user=self.request.user)


class CommentViewSet(viewsets.ModelViewSet):
    """
    Manages comments on quizzes.

    Access control:
      - List requires ?quiz= query param; returns comments only for quizzes
        the user can read (owner, shared, or public).
      - Create validates quiz read access.
      - Only the author can modify or delete their own comments.

    DELETE performs a soft delete — the record is kept but content/author are
    hidden in responses for deleted comments to preserve thread structure.
    """

    permission_classes = [permissions.IsAuthenticated, IsCommentAuthorOrReadOnly]
    serializer_class = CommentSerializer
    queryset = Comment.objects.all()
    filterset_fields = ["quiz"]
    ordering_fields = ["created_at", "updated_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        user = self.request.user
        return (
            Comment.objects.filter(accessible_quizzes_q(user))
            .select_related("author", "author__photo_image", "author__custom_photo_image", "parent")
            .prefetch_related(active_grants_prefetch("author"))
            .distinct()
        )

    def list(self, request, *args, **kwargs):
        if "quiz" not in request.query_params:
            raise ValidationError({"quiz": "This query parameter is required when listing comments."})
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="me")
    def me(self, request):
        queryset = self.filter_queryset(self.get_queryset().filter(author=request.user))
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def perform_create(self, serializer):
        quiz = serializer.validated_data["quiz"]
        if not user_has_quiz_read_access(self.request.user, quiz):
            raise PermissionDenied("You do not have access to this quiz.")
        serializer.save(author=self.request.user)

    def perform_destroy(self, instance: Comment):
        if instance.is_deleted:
            raise ValidationError("Comment is already deleted.")

        instance.mark_as_deleted()


class LibraryView(APIView):
    permission_classes = [IsAuthenticated]

    def _access_predicate(self, user):
        return (
            Q(owner=user)
            | Q(shares__user=user)
            | Q(shares__study_group__in=user.study_groups.all())
            | Q(shared_drive_users__user=user)
        )

    def _has_access(self, user, folder_id):
        # Precompute IDs of all folders the user can directly access.
        accessible_folder_ids = set(Folder.objects.filter(self._access_predicate(user)).values_list("id", flat=True))

        folder = Folder.objects.filter(id=folder_id).only("id", "parent_id", "folder_type", "owner_id").first()
        if not folder:
            return False

        if folder.folder_type == FolderType.TRASH and folder.owner_id != user.id:
            return False

        # Direct access to this folder.
        if folder_id in accessible_folder_ids:
            return True

        # Walk up the ancestor chain using lightweight queries and check access in-memory.
        current_parent_id = folder.parent_id
        while current_parent_id:
            if current_parent_id in accessible_folder_ids:
                return True
            parent = Folder.objects.filter(id=current_parent_id).only("id", "parent_id").first()
            if not parent:
                break
            current_parent_id = parent.parent_id
        return False

    def _get_subfolders(self, user, folder_id):
        return (
            Folder.objects.filter(parent_id=folder_id)
            .filter(Q(owner=user) | ~Q(folder_type=FolderType.TRASH))
            .select_related("owner", "owner__photo_image", "owner__custom_photo_image")
            .prefetch_related(active_grants_prefetch("owner"))
            .distinct()
            .order_by("-created_at")
        )

    def _get_quizzes(self, user, folder_id):
        return (
            Quiz.objects.filter(folder_id=folder_id)
            .select_related(
                "creator",
                "folder",
                "folder__owner",
                "folder__owner__photo_image",
                "folder__owner__custom_photo_image",
            )
            .prefetch_related(active_grants_prefetch("folder__owner"))
            .distinct()
            .order_by("-created_at")
        )

    def _build_breadcrumbs(self, user, folder_id):
        try:
            folder = Folder.objects.get(id=folder_id)
        except Folder.DoesNotExist:
            return []

        chain = []
        current = folder
        while current:
            chain.append(current)
            current = current.parent

        chain.reverse()

        accessible_ids = set(
            Folder.objects.filter(
                self._access_predicate(user),
                id__in=[f.id for f in chain],
            ).values_list("id", flat=True)
        )

        for i, f in enumerate(chain):
            if f.id in accessible_ids:
                return [{"id": str(entry.id), "name": entry.name} for entry in chain[i:]]

        return []

    @extend_schema(
        summary="List library contents",
        parameters=[
            OpenApiParameter(
                name="folder_id",
                type=str,
                location=OpenApiParameter.PATH,
                required=False,
                description="UUID of the folder to browse. Defaults to the user's root folder.",
            ),
        ],
        responses={
            200: OpenApiResponse(
                description="Folder contents with breadcrumb path",
                response={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string", "format": "uuid"},
                                    "name": {"type": "string"},
                                },
                            },
                            "description": "Breadcrumb path from the topmost accessible folder to the current folder.",
                        },
                        "items": {
                            "type": "array",
                            "items": {"type": "object"},
                            "description": "List of folders and quizzes in the current folder.",
                        },
                    },
                },
            ),
            403: OpenApiResponse(description="No permission to access this folder"),
        },
    )
    def get(self, request, folder_id=None):
        user = request.user

        if folder_id is None:
            folder_id = user.root_folder_id

        if not self._has_access(user, folder_id):
            return Response(
                {"error": "You do not have permission to access this folder"}, status=status.HTTP_403_FORBIDDEN
            )

        items = list(self._get_subfolders(user, folder_id)) + list(self._get_quizzes(user, folder_id))
        return Response(
            {
                "path": self._build_breadcrumbs(user, folder_id),
                "items": LibraryItemSerializer(items, many=True, context={"request": request}).data,
            }
        )
