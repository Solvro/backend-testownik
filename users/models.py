import secrets
import uuid
from datetime import date, timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import BooleanField, F, Q
from django.utils.timezone import now
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from usos_api.models import Sex, StaffStatus, StudentStatus


class AccountType(models.TextChoices):
    GUEST = "guest", "Guest"
    EMAIL = "email", "Email"
    STUDENT = "student", "Confirmed Student"
    LECTURER = "lecturer", "Lecturer"


class AccountLevel(models.TextChoices):
    BASIC = "basic", "Basic"
    SILVER = "silver", "Silver"
    GOLD = "gold", "Gold"


class AccountLevelGrantSource(models.TextChoices):
    ADMIN = "admin", "Admin"
    REWARD = "reward", "Reward"
    GIVEAWAY = "giveaway", "Giveaway"


ACCOUNT_LEVEL_CACHE_ATTRS = (
    "_account_level_state_cache",
    "_active_account_level_grants",
    "_effective_account_level",
)


SEX_TO_GENDER = {
    Sex.MALE: "male",
    Sex.FEMALE: "female",
}


class CustomUserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_guest_user(self):
        """Create a guest user with no email, name, or password."""
        user = self.model(account_type=AccountType.GUEST)
        user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        return self.create_user(email, password, **extra_fields)


def _absolute_media_url(url: str) -> str:
    # Local file storage returns "/media/..."; S3 already returns absolute URLs.
    if not urlparse(url).netloc:
        return f"{settings.BACKEND_URL}{url}"
    return url


class User(AbstractBaseUser, PermissionsMixin):
    objects = CustomUserManager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, null=True, blank=True)
    account_type = models.CharField(
        max_length=10,
        choices=AccountType.choices,
        default=AccountType.EMAIL,
        help_text="Determines the user's account type and associated permissions",
    )
    student_number = models.CharField(max_length=6, blank=True)
    usos_id = models.IntegerField(null=True, blank=True)
    first_name = models.CharField(max_length=30, blank=True)
    last_name = models.CharField(
        max_length=51, blank=True
    )  # 51 is the maximum length of a last name in polish: "Czartoryski Rostworowski-Mycielski Anderson Scimone"
    sex = models.CharField(max_length=1, choices=[(x.value, x.name) for x in Sex], null=True, blank=True)
    student_status = models.IntegerField(choices=[(x.value, x.name) for x in StudentStatus], null=True, blank=True)
    staff_status = models.IntegerField(choices=[(x.value, x.name) for x in StaffStatus], null=True, blank=True)
    photo_image = models.ForeignKey(
        "uploads.UploadedImage",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_photos",
    )
    custom_photo_image = models.ForeignKey(
        "uploads.UploadedImage",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_custom_photos",
    )
    # Provider (USOS/DiceBear) photo source, refreshed on every login. `photo` falls back
    # to it until the image worker stores a copy in `photo_image`, so a fresh login token
    # already carries a working avatar.
    photo_url = models.URLField(null=True, blank=True)
    # DEPRECATED transitional field. Source for the `backfill_user_photos` command,
    # which migrates it into `custom_photo_image`. Drop in a contract migration once
    # the backfill is verified complete. Until then, photo and has_custom_photo
    # intentionally read it as a fallback; uploads and resets clear it.
    overriden_photo_url = models.URLField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    access_token = models.CharField(max_length=100, null=True, blank=True)
    access_token_secret = models.CharField(max_length=100, null=True, blank=True)

    is_superuser = BooleanField(default=False)
    is_staff = BooleanField(default=False)

    root_folder = models.OneToOneField(
        "quizzes.Folder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="root_owner",
    )

    hide_profile = BooleanField(
        default=False,
        help_text="Hide profile from other users in search and leaderboards,"
        " user will still be able to be added by student_number",
    )

    is_banned = BooleanField(default=False, help_text="Whether the user is banned from the platform")
    ban_reason = models.TextField(null=True, blank=True, help_text="Reason for the ban")

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["first_name", "last_name"]

    def __str__(self):
        return (
            f"{self.first_name} {self.last_name} ({self.student_number})"
            if self.student_number
            else (
                f"{self.first_name} {self.last_name}"
                if self.first_name and self.last_name
                else self.email or str(self.id)
            )
        )

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_active(self) -> bool:
        """User is active if not banned. Used by Django's authentication backends."""
        return not self.is_banned

    @property
    def is_active_student_and_not_staff(self) -> bool:
        return (
            self.student_status is StudentStatus.ACTIVE_STUDENT.value
            and self.staff_status is StaffStatus.NOT_STAFF.value
        )

    @property
    def is_student_and_not_staff(self) -> bool:
        return (
            self.student_status >= StudentStatus.INACTIVE_STUDENT.value
            and self.staff_status is StaffStatus.NOT_STAFF.value
        )

    def owns_quiz_via_folder(self, quiz) -> bool:
        """
        Return True if the user owns the given quiz via its folder.

        This checks `quiz.folder.owner == self` and does not look at `quiz.creator`.
        """
        folder = getattr(quiz, "folder", None)
        owner = getattr(folder, "owner", None)
        return owner == self

    def is_creator(self, quiz) -> bool:
        """Deprecated: use owns_quiz_via_folder() instead."""
        return self.owns_quiz_via_folder(quiz)

    @property
    def photo(self) -> str | None:
        # Preserve existing custom photos until the out-of-band backfill succeeds.
        if not self.custom_photo_image_id and self.overriden_photo_url:
            return self.overriden_photo_url
        img = self.custom_photo_image or self.photo_image
        if not img:
            return self.photo_url or None
        return _absolute_media_url(img.image.url)

    @property
    def default_photo(self) -> str | None:
        """Provider photo shown after a reset; ignores the custom photo."""
        if self.photo_image and self.photo_image.image:
            return _absolute_media_url(self.photo_image.image.url)
        return self.photo_url or None

    @property
    def gender(self) -> str | None:
        if not self.sex:
            return None
        try:
            return SEX_TO_GENDER.get(self.get_sex())
        except ValueError:
            return None

    def get_sex(self):
        return Sex(self.sex)

    def get_student_status(self):
        return StudentStatus(self.student_status)

    def get_staff_status(self):
        return StaffStatus(self.staff_status)

    def get_short_name(self):
        return self.first_name

    def get_full_name(self):
        return self.full_name

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "account_level_grants" in fields:
            for attr in ACCOUNT_LEVEL_CACHE_ATTRS:
                if hasattr(self, attr):
                    delattr(self, attr)


class UserSettings(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="settings", primary_key=True)
    sync_progress = models.BooleanField(default=True)

    # quiz settings
    initial_reoccurrences = models.IntegerField(default=1, validators=[MinValueValidator(1)])
    wrong_answer_reoccurrences = models.IntegerField(default=1)
    max_question_reoccurrences = models.PositiveIntegerField(
        default=None,
        help_text="Maksymalna liczba powtórzeń tego samego pytania w jednej sesji",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )

    # ai settings
    ai_disabled = models.BooleanField(default=False)
    default_ai_model = models.ForeignKey(
        "ai.AIModel",
        on_delete=models.SET_NULL,
        related_name="preferred_by_user_settings",
        null=True,
        blank=True,
        default=None,
    )

    # user notification preferences
    notify_quiz_shared = models.BooleanField(default=True)
    notify_bug_reported = models.BooleanField(default=True)
    notify_marketing = models.BooleanField(default=False)

    def __str__(self):
        return f"Settings for {self.user}"


class Term(models.Model):
    id = models.CharField(max_length=100, primary_key=True)
    name = models.CharField(max_length=100, null=True, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    finish_date = models.DateField(null=True, blank=True)

    def __str__(self):
        return f"Term {self.name}"

    @property
    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def is_current(self) -> bool | None:
        return self.start_date <= date.today() <= self.finish_date if self.start_date and self.finish_date else None


class Faculty(models.Model):
    id = models.CharField(max_length=100, primary_key=True)
    name = models.CharField(max_length=255)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "faculties"

    def __str__(self):
        return self.name or self.id


class StudyProgramme(models.Model):
    id = models.CharField(max_length=100, primary_key=True)
    name = models.CharField(max_length=255)
    faculty = models.ForeignKey(
        Faculty,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="programmes",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name or self.id


class StudentProgramme(models.Model):
    """A programme the user actively studies, refreshed from USOS on every login and never exposed by the API."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="student_programmes")
    programme = models.ForeignKey(StudyProgramme, on_delete=models.CASCADE, related_name="student_programmes")
    semester = models.PositiveSmallIntegerField(null=True, blank=True)
    is_primary = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_primary", "programme_id"]
        constraints = [
            models.UniqueConstraint(fields=["user", "programme"], name="unique_student_programme"),
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(is_primary=True),
                name="unique_primary_student_programme",
            ),
        ]

    def __str__(self):
        return f"{self.user_id}: {self.programme_id}"


class CourseClassType(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    name_pl = models.CharField(max_length=255, blank=True)
    name_en = models.CharField(max_length=255, blank=True)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name_pl or self.name_en or self.id


class StudyGroup(models.Model):
    id = models.CharField(max_length=100, primary_key=True)
    name = models.CharField(max_length=255)
    members = models.ManyToManyField(User, related_name="study_groups")
    term = models.ForeignKey(
        Term,
        on_delete=models.CASCADE,
        related_name="study_groups",
        null=True,
        blank=True,
    )

    def __str__(self):
        return self.name


class EmailLoginToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    otp_code = models.CharField(max_length=6)
    token = models.UUIDField(default=uuid.uuid4, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    retry_count = models.IntegerField(default=0)  # Track retries

    MAX_RETRIES = 3  # Limit retries per token

    def __str__(self):
        return f"Login for {self.user}"

    @staticmethod
    def generate_otp():
        return f"{secrets.randbelow(900000) + 100000}"

    @staticmethod
    def create_for_user(user):
        otp = EmailLoginToken.generate_otp()
        token = uuid.uuid4()
        expiration_time = now() + timedelta(minutes=10)  # 10 min expiry

        return EmailLoginToken.objects.create(
            user=user,
            otp_code=otp,
            token=token,
            expires_at=expiration_time,
        )

    def is_expired(self) -> bool:
        return now() > self.expires_at

    @property
    def is_locked(self) -> bool:
        return self.retry_count >= self.MAX_RETRIES

    def add_retry(self):
        self.retry_count += 1
        self.save()


class AccountLevelGrant(models.Model):
    """
    A Silver/Gold level granted to a user.

    A grant is active while `revoked_at IS NULL` and `starts_at <= now < expires_at`;
    `expires_at = NULL` means it never expires (an indefinite/permanent grant).
    The effective level of a user is the highest of all active grants, or `basic` if none are active.
    Grants never replace each other and are kept for audit history when expired or revoked.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="account_level_grants")
    level = models.CharField(
        max_length=10,
        choices=AccountLevel.choices,
        help_text="Granted level. Only silver and gold are allowed.",
    )
    source = models.CharField(max_length=20, choices=AccountLevelGrantSource.choices)
    source_ref = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Reference to the source of the grant.",
    )
    reason = models.CharField(max_length=500, blank=True)
    starts_at = models.DateTimeField(default=now)
    expires_at = models.DateTimeField(null=True, blank=True, help_text="Empty means the grant never expires.")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_account_level_grants"
    )
    revoked_at = models.DateTimeField(null=True, blank=True, help_text="When the grant was revoked early.")
    revoked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="revoked_account_level_grants"
    )
    revoked_reason = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["user", "revoked_at", "expires_at"], name="account_grant_user_active_idx")]
        constraints = [
            models.CheckConstraint(
                condition=Q(level__in=[AccountLevel.SILVER, AccountLevel.GOLD]),
                name="account_grant_level_not_basic",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__isnull=True) | Q(expires_at__gt=F("starts_at")),
                name="account_grant_expires_after_start",
            ),
            models.UniqueConstraint(
                fields=["source", "source_ref"],
                condition=Q(source_ref__isnull=False) & ~Q(source_ref=""),
                name="account_grant_unique_source_ref",
            ),
        ]
        permissions = [("manage_account_levels", "Can manage account levels")]

    def __str__(self):
        status = (
            f"revoked {self.revoked_at.isoformat()}"
            if self.revoked_at
            else (f"until {self.expires_at.isoformat()}" if self.expires_at else "indefinite")
        )
        return f"{self.level} for {self.user_id} ({status})"
