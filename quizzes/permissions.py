import secrets

from django.conf import settings
from django.db.models import Q
from oauth2_provider.models import get_access_token_model
from rest_framework import permissions

from users.models import AccountType

from .models import Folder, FolderType, Question, Quiz, SharedDriveRole

OAuthAccessToken = get_access_token_model()
DELETED_QUIZ_MESSAGE = "This quiz has been deleted."
DELETED_OWNER_QUIZ_MESSAGE = "This quiz has been deleted. You can restore it."
NO_QUIZ_ACCESS_MESSAGE = "You do not have access to this quiz."


def _is_effectively_authenticated(user) -> bool:
    """
    Returns True if the user is authenticated AND not a guest.
    Guest users are treated as unauthenticated for permission purposes
    (they cannot access shared quizzes, shared groups, etc.).
    """
    return user.is_authenticated and getattr(user, "account_type", None) != AccountType.GUEST


class IsInternalApiRequest(permissions.BasePermission):
    """
    Permission class that validates Api-Key header against INTERNAL_API_KEY.
    Used for server-to-server authentication (e.g., Next.js server-side).
    """

    def has_permission(self, request, view):
        return is_internal_api_request(request)


def is_internal_api_request(request) -> bool:
    api_key = request.headers.get("Api-Key")
    if not api_key or not settings.INTERNAL_API_KEY:
        return False
    return secrets.compare_digest(
        api_key.encode("utf-8", errors="surrogatepass"),
        settings.INTERNAL_API_KEY.encode("utf-8", errors="surrogatepass"),
    )


class IsSharedQuizCreatorOrReadOnly(permissions.BasePermission):
    """
    Custom permission to only allow creator of a shared quiz to edit it.
    Also enforces account-type restrictions:
    - Guests cannot view or share quizzes
    - Only Email, Student, and Lecturer accounts can view shared quizzes
    - Only Email, Student, and Lecturer accounts can share quizzes
    """

    CAN_VIEW_SHARED = {AccountType.EMAIL, AccountType.STUDENT, AccountType.LECTURER}
    CAN_SHARE = {AccountType.EMAIL, AccountType.STUDENT, AccountType.LECTURER}

    def has_permission(self, request, view):
        if not request.user.is_authenticated:
            return False

        account_type = getattr(request.user, "account_type", None)

        if request.method in permissions.SAFE_METHODS:
            return account_type in self.CAN_VIEW_SHARED

        if account_type not in self.CAN_SHARE:
            return False

        if request.method == "POST":
            quiz_id = request.data.get("quiz_id")
            if not quiz_id:
                return False
            try:
                quiz = Quiz.objects.get(id=quiz_id)
                return quiz.can_edit(request.user)
            except (Quiz.DoesNotExist, ValueError, TypeError):
                return False

        return True

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True

        return obj.quiz.can_edit(request.user)


class IsQuizCreator(permissions.BasePermission):
    """
    Custom permission for critical actions like Move.
    For personal folders: only the folder owner.
    For shared drives: requires at least CONTRIBUTOR role.
    """

    def has_object_permission(self, request, view, obj):
        if obj.folder.owner == request.user:
            return True
        return obj.folder.has_shared_drive_permission(request.user, SharedDriveRole.CONTRIBUTOR)


def not_guest_owned_q(prefix: str = "") -> Q:
    """Exclude guest-owned quizzes: they are private to the guest whatever their visibility."""
    return ~Q(**{f"{prefix}folder__owner__account_type": AccountType.GUEST})


def is_guest_owned(quiz: Quiz) -> bool:
    """Per-object version of :func:`not_guest_owned_q`. Shared drive folders have no owner."""
    owner = quiz.folder.owner
    return owner is not None and owner.account_type == AccountType.GUEST


def accessible_quizzes_q(user) -> Q:
    """
    Q object matching rows whose related ``quiz`` is readable by ``user``.

    Mirrors :func:`user_has_quiz_read_access` for queryset filtering, so list
    endpoints (comments, ratings, ...) stay in sync with the per-object
    permission check. Assumes ``user`` is authenticated — callers that accept
    anonymous users must handle ``allow_anonymous`` / guests themselves.
    """
    shared_quiz_ids = Quiz.objects.filter(
        Q(sharedquiz__user=user) | Q(sharedquiz__study_group__in=user.study_groups.all()),
        ~Q(folder__folder_type=FolderType.TRASH),
        visibility__gte=1,
    ).values_list("id", flat=True)
    readable_filter = (
        Q(quiz__folder__owner=user)
        | (not_guest_owned_q("quiz__") & (Q(quiz_id__in=shared_quiz_ids) | Q(quiz__visibility__gte=2)))
        # Quizzes directly in a shared drive root
        | Q(quiz__folder__shared_drive_users__user=user)
        # Quizzes in subfolders of a shared drive (any depth via shared_drive FK)
        | Q(quiz__folder__shared_drive__shared_drive_users__user=user)
    )
    return ~Q(quiz__folder__folder_type=FolderType.TRASH) & readable_filter


def quiz_is_deleted(quiz: Quiz) -> bool:
    return quiz.folder.folder_type == FolderType.TRASH


def user_has_quiz_read_access(user, quiz) -> bool:
    """
    Standalone version of IsQuizReadable's check for non-view code paths
    (e.g. perform_create). Kept here as the single source of truth so the
    viewset doesn't duplicate the permission logic.
    """
    if quiz_is_deleted(quiz):
        return False

    if quiz.folder.owner == user:
        return True
    # Guest quizzes are private to the guest whatever their visibility.
    if is_guest_owned(quiz):
        return False
    if quiz.visibility >= 2 and (user.is_authenticated or quiz.allow_anonymous):
        return True
    if _is_effectively_authenticated(user) and quiz.sharedquiz_set.filter(user=user).exists():
        return True
    if (
        _is_effectively_authenticated(user)
        and quiz.sharedquiz_set.filter(study_group__in=user.study_groups.all()).exists()
    ):
        return True
    return _is_effectively_authenticated(user) and quiz.folder.has_shared_drive_permission(user, SharedDriveRole.VIEWER)


class IsQuizReadable(permissions.BasePermission):
    """
    Custom permission for read access to a quiz.
    Allowed if:
    - User is the folder owner
    - Quiz is public or unlisted (visibility >= 2) and user is authenticated (or quiz allows anonymous)
    - Quiz is shared with the user explicitly (requires non-guest account)
    - Quiz is shared with a group the user belongs to (requires non-guest account)

    Guest users are treated as unauthenticated for shared quiz access.
    """

    message = NO_QUIZ_ACCESS_MESSAGE

    def has_object_permission(self, request, view, obj: Quiz):
        if quiz_is_deleted(obj):
            if getattr(view, "action", None) == "destroy" and obj.folder.owner == request.user:
                return True
            if obj.folder.owner == request.user:
                self.message = DELETED_OWNER_QUIZ_MESSAGE
                return False
            self.message = DELETED_QUIZ_MESSAGE
            return False

        self.message = NO_QUIZ_ACCESS_MESSAGE
        return user_has_quiz_read_access(request.user, obj)


class HasOAuthQuizScopeForMethods(permissions.BasePermission):
    """
    Enforce quiz scopes only for requests authenticated with a DOT access token.

    JWT and session users do not carry OAuth scopes, so they continue through the
    normal first-party permission chain unchanged.
    """

    message = "OAuth token must include the required quiz scope."

    def has_permission(self, request, view):
        token = getattr(request, "auth", None)
        if not isinstance(token, OAuthAccessToken):
            return True

        required_scope = "quizzes:read" if request.method in permissions.SAFE_METHODS else "quizzes:write"
        return token.is_valid([required_scope])


class IsQuestionReadable(permissions.BasePermission):
    """
    Forwards the request to IsQuizReadable for the quiz.
    """

    message = NO_QUIZ_ACCESS_MESSAGE

    def has_object_permission(self, request, view, obj: Question):
        quiz_permission = IsQuizReadable()
        is_allowed = quiz_permission.has_object_permission(request, view, obj.quiz)
        self.message = quiz_permission.message
        return is_allowed


class IsQuizCreatorOrCollaboratorOrReadOnly(permissions.BasePermission):
    """
    Custom permission to allow quiz creator and accepted collaborators to edit the quiz.
    """

    def has_object_permission(self, request, view, obj: Quiz | Question):
        if request.method in permissions.SAFE_METHODS:
            return True

        # Write permissions are only allowed to the creator or accepted collaborators
        if isinstance(obj, Quiz):
            return obj.can_edit(request.user)

        if isinstance(obj, Question):
            return obj.quiz.can_edit(request.user)

        return False


class IsFolderOwner(permissions.BasePermission):
    """
    Custom permission to only allow folder owners to edit.
    """

    def has_object_permission(self, request, view, obj):
        return obj.owner == request.user


class IsCommentAuthorOrReadOnly(permissions.BasePermission):
    """
    Custom permission to only allow comment authors to edit.
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.author == request.user


class IsRatingUserOrReadOnly(permissions.BasePermission):
    """
    Custom permission to only allow rating authors to edit.
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.user == request.user


def require_drive_role(min_role: str):
    """
    Permission class factory for shared drive role checks.

    Returns a permission class that grants access only if the requesting user
    has at least ``min_role`` in the shared drive (``obj`` must be a Folder
    with folder_type=SHARED_DRIVE).

    Usage::

        permission_classes = [IsAuthenticated, require_drive_role(SharedDriveRole.ADMIN)]
    """

    class Permission(permissions.BasePermission):
        def has_object_permission(self, request, view, obj: Folder):
            return obj.has_shared_drive_permission(request.user, min_role)

    Permission.__name__ = f"HasDriveRole_{min_role}"
    Permission.__qualname__ = f"HasDriveRole_{min_role}"
    return Permission
