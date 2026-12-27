import logging

from django.db import transaction
from django.db.models import Q
from django.http import QueryDict
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema
from rest_framework import mixins, permissions, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from quizzes.models import Quiz, QuizSession, SharedQuiz
from quizzes.permissions import IsInternalApiRequest
from uploads.models import UploadedImage
from uploads.utils import process_uploaded_image
from users.account_levels import annotate_effective_account_level, get_effective_account_level
from users.auth_cookies import set_jwt_cookies
from users.models import AccountLevel, AccountType, StudyGroup, User, UserSettings
from users.serializers import (
    DeleteAccountSerializer,
    PublicUserSerializer,
    StudyGroupSerializer,
    UserSerializer,
    UserSettingsSerializer,
    UserTokenObtainPairSerializer,
)

logger = logging.getLogger(__name__)


class SettingsViewSet(
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = UserSettingsSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        """
        Get or create settings for the current user.
        """
        user_settings, _ = UserSettings.objects.get_or_create(user=self.request.user)
        return user_settings

    @extend_schema(
        summary="Get user settings",
        description="Retrieve the current authenticated user's settings.",
        responses={
            200: UserSettingsSerializer,
        },
        examples=[
            OpenApiExample(
                "Sample Settings",
                value={
                    "sync_progress": True,
                    "initial_reoccurrences": 1,
                    "wrong_answer_reoccurrences": 1,
                    "ai_disabled": False,
                    "default_ai_model": None,
                    "notify_quiz_shared": False,
                    "notify_bug_reported": False,
                    "notify_marketing": False,
                },
            )
        ],
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @extend_schema(
        summary="Update user settings (full update)",
        description="Update all fields of the current authenticated user's settings.",
        request=UserSettingsSerializer,
        responses={
            200: UserSettingsSerializer,
            400: OpenApiResponse(description="Validation error"),
        },
        examples=[
            OpenApiExample(
                "Successful Update",
                value={
                    "sync_progress": True,
                    "initial_reoccurrences": 2,
                    "wrong_answer_reoccurrences": 1,
                    "ai_disabled": False,
                    "default_ai_model": "gpt-5.6-luna",
                    "notify_quiz_shared": False,
                    "notify_bug_reported": True,
                    "notify_marketing": True,
                },
            )
        ],
    )
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @extend_schema(
        summary="Update user settings (partial update)",
        description="Update specific fields of the current authenticated user's settings.",
        request=UserSettingsSerializer,
        responses={
            200: UserSettingsSerializer,
            400: OpenApiResponse(description="Validation error"),
        },
        examples=[
            OpenApiExample(
                "Partial Update",
                value={
                    "sync_progress": False,
                },
            )
        ],
    )
    def partial_update(self, request, *args, **kwargs):
        """PATCH /api/settings/"""
        return super().partial_update(request, *args, **kwargs)


class CurrentUserView(GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = UserSerializer

    @extend_schema(
        summary="Get current user profile",
        description="Returns basic information about the currently authenticated user.",
    )
    def get(self, request):
        serializer = self.get_serializer(request.user)
        return Response(serializer.data)

    @extend_schema(
        summary="Update current user profile",
        description=(
            "Update profile visibility. Email accounts may also update "
            "first_name, last_name, and sex. Guest accounts cannot update their profile."
        ),
    )
    def patch(self, request):
        if request.user.account_type == AccountType.GUEST:
            raise PermissionDenied("Guest users cannot update their profile.")

        allowed_fields_patch = {"hide_profile"}
        data = request.data

        if request.user.account_type == AccountType.EMAIL:
            allowed_fields_patch |= {"first_name", "last_name", "sex"}

        disallowed = set(data) - allowed_fields_patch
        if disallowed:
            raise ValidationError(f"Field '{next(iter(disallowed))}' is not allowed to be updated")

        serializer = self.get_serializer(request.user, data=data, partial=True)

        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)


class UserPhotoView(APIView):
    permission_classes = [IsAuthenticated]

    def _require_gold(self, user: User):
        if user.account_type == AccountType.GUEST:
            raise PermissionDenied("Guest users cannot update their profile.")
        if get_effective_account_level(user) != AccountLevel.GOLD:
            raise PermissionDenied("This feature requires a Gold account level.")

    @extend_schema(
        summary="Upload custom profile photo",
        description="Uploads a custom profile photo, compresses it to AVIF, and sets it for the user.",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "photo": {
                        "type": "string",
                        "format": "binary",
                    }
                },
                "required": ["photo"],
            }
        },
        responses={200: UserSerializer, 403: OpenApiResponse(description="Profile photo changes are not allowed")},
    )
    def post(self, request):
        self._require_gold(request.user)

        if "photo" not in request.FILES:
            raise ValidationError("No photo provided")

        try:
            processed_file, width, height, content_type = process_uploaded_image(request.FILES["photo"])
        except Exception:
            # Truncated images pass verify() and only fail while decoding (OSError etc.).
            logger.warning("Photo upload failed for user %s", request.user.id, exc_info=True)
            raise ValidationError("Invalid image file. Accepted formats: JPEG, PNG, GIF, WEBP, AVIF (max 10MB).")

        img = UploadedImage.objects.create(
            image=processed_file,
            original_filename=request.FILES["photo"].name,
            content_type=content_type,
            file_size=processed_file.size,
            width=width,
            height=height,
            uploaded_by=request.user,
        )

        # The old custom_photo_image (if any) is now orphaned — intentionally not deleted here.
        # Orphan cleanup is deferred to the `cleanup_orphans` management command.
        request.user.custom_photo_image = img
        request.user.overriden_photo_url = None
        request.user.save(update_fields=["custom_photo_image", "overriden_photo_url"])

        return Response(UserSerializer(request.user, context={"request": request}).data)

    @extend_schema(
        summary="Delete custom profile photo",
        description="Removes the custom profile photo, reverting to the USOS/DiceBear photo.",
        responses={200: UserSerializer, 403: OpenApiResponse(description="Profile photo changes are not allowed")},
    )
    def delete(self, request):
        if request.user.account_type == AccountType.GUEST:
            raise PermissionDenied("Guest users cannot update their profile.")
        # The old UploadedImage row + file is now orphaned — intentionally not deleted here.
        # Orphan cleanup is deferred to the `cleanup_orphans` management command.
        request.user.custom_photo_image = None
        request.user.overriden_photo_url = None
        request.user.save(update_fields=["custom_photo_image", "overriden_photo_url"])
        return Response(UserSerializer(request.user, context={"request": request}).data)


class UserViewSet(mixins.RetrieveModelMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    queryset = User.objects.select_related("photo_image", "custom_photo_image").all()
    serializer_class = PublicUserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if self.request.user.account_type == AccountType.GUEST:
            raise PermissionDenied("Guests cannot search for users.")
        search = self.request.query_params.get("search", "").strip()
        if search and len(search) >= 3:
            search_terms = search.split(" ")
            filters = Q()
            if len(search_terms) == 1:
                filters |= Q(first_name__icontains=search_terms[0], hide_profile=False)
                filters |= Q(last_name__icontains=search_terms[0], hide_profile=False)
                filters |= Q(student_number=search_terms[0])
            elif len(search_terms) == 2:
                filters |= Q(
                    first_name__icontains=search_terms[0],
                    last_name__icontains=search_terms[1],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[1],
                    last_name__icontains=search_terms[0],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[0],
                    student_number__icontains=search_terms[1],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[1],
                    student_number__icontains=search_terms[0],
                    hide_profile=False,
                )
            elif len(search_terms) == 3:
                filters |= Q(
                    first_name__icontains=search_terms[0],
                    last_name__icontains=search_terms[1],
                    student_number__icontains=search_terms[2],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[0],
                    last_name__icontains=search_terms[2],
                    student_number__icontains=search_terms[1],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[1],
                    last_name__icontains=search_terms[0],
                    student_number__icontains=search_terms[2],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[1],
                    last_name__icontains=search_terms[2],
                    student_number__icontains=search_terms[0],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[2],
                    last_name__icontains=search_terms[0],
                    student_number__icontains=search_terms[1],
                    hide_profile=False,
                )
                filters |= Q(
                    first_name__icontains=search_terms[2],
                    last_name__icontains=search_terms[1],
                    student_number__icontains=search_terms[0],
                    hide_profile=False,
                )
            else:
                return self.queryset.none()
            return annotate_effective_account_level(self.queryset.filter(filters))
        else:
            return self.queryset.none()


class StudyGroupViewSet(viewsets.ModelViewSet):
    queryset = StudyGroup.objects.all()
    serializer_class = StudyGroupSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = StudyGroup.objects.filter(members=self.request.user)
        return queryset


class GuestCreateView(APIView):
    """Create a guest account with no credentials. Returns JWT tokens for immediate use."""

    permission_classes = [IsInternalApiRequest]

    @extend_schema(
        summary="Create guest account",
        description="Creates a new guest account automatically without requiring any data. "
        "Returns JWT tokens in cookies for immediate use.",
        request=None,
        responses={
            201: {
                "type": "object",
                "properties": {
                    "message": {"type": "string"},
                },
            },
            403: OpenApiResponse(description="Forbidden - internal API access only"),
        },
    )
    def post(self, request):
        user = User.objects.create_guest_user()
        refresh = UserTokenObtainPairSerializer.get_token(user)

        response = Response({"message": "Guest account created"}, status=201)
        set_jwt_cookies(response, str(refresh.access_token), str(refresh))
        return response


class DeleteAccountView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Delete user account",
        description="Deletes the user account. Optionally transfer quizzes to another user.",
        request=DeleteAccountSerializer,
        responses={
            200: OpenApiTypes.OBJECT,
            404: OpenApiResponse(description="Transfer target user not found"),
        },
        examples=[
            OpenApiExample("Delete without transferring quizzes", value={}),
            OpenApiExample(
                "Delete and transfer quizzes to another user",
                value={"transfer_to_user_id": "123e4567-e89b-12d3-a456-426614174000"},
            ),
            OpenApiExample(
                "Success response",
                response_only=True,
                value={"message": "Account deleted successfully"},
            ),
        ],
    )
    def post(self, request):
        # Optional HTML fields normally treat an empty string as omitted. Here omission
        # means deleting without a transfer, so a blank target must fail validation.
        data = request.data.dict() if isinstance(request.data, QueryDict) else request.data
        serializer = DeleteAccountSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        transfer_to_user_id = serializer.validated_data.get("transfer_to_user_id")
        transfer_to_user = None

        if transfer_to_user_id:
            if transfer_to_user_id == request.user.pk:
                raise ValidationError({"transfer_to_user_id": "Choose a different user to receive the quizzes."})
            try:
                transfer_to_user = User.objects.get(id=transfer_to_user_id)
            except User.DoesNotExist:
                raise NotFound("User to transfer quizzes to not found")
            if transfer_to_user.root_folder is None:
                raise ValidationError("Transfer target user has no root folder")

        with transaction.atomic():
            if transfer_to_user is not None:
                Quiz.objects.filter(creator=request.user).update(
                    creator=transfer_to_user,
                    folder=transfer_to_user.root_folder,
                )

            QuizSession.objects.filter(user=request.user).delete()
            SharedQuiz.objects.filter(user=request.user).delete()
            request.user.delete()

        return Response({"message": "Account deleted successfully"})
