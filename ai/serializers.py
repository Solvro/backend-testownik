from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from quizzes.models import QuestionType

from .models import (
    AIAccountLimit,
    AIChatConversation,
    AIChatMessage,
    AIModel,
    AIProvider,
    AIQuizGenerationJob,
    AIQuizGenerationSource,
    AIUsageEvent,
    AIUsageScope,
    AIUsageSettings,
    AIUserLimitOverride,
)
from .quiz_generator.pdf_reading import (
    MAX_PDF_FILES,
    MAX_PDF_SIZE_BYTES,
    MAX_PDF_SIZE_MB,
    MAX_TOTAL_PDF_SIZE_BYTES,
    MAX_TOTAL_PDF_SIZE_MB,
)

MAX_GENERATED_QUESTIONS = 50


class CompactDecimalField(serializers.DecimalField):
    def to_representation(self, value):
        if value is None:
            return None
        decimal = Decimal(str(value))
        return format(decimal.normalize(), "f") if decimal else "0"


class BulkUpsertListSerializer(serializers.ListSerializer):
    identity_fields = ()

    def validate(self, attrs):
        seen = set()
        duplicates = set()
        for item in attrs:
            identity = tuple(item[field] for field in self.identity_fields)
            if identity in seen:
                duplicates.add(identity)
            seen.add(identity)
        if duplicates:
            labels = ["/".join(map(str, identity)) for identity in sorted(duplicates)]
            raise serializers.ValidationError(f"Duplicate rows: {', '.join(labels)}.")
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        model = self.child.Meta.model
        rows = []
        for item in validated_data:
            lookup = {field: item[field] for field in self.identity_fields}
            defaults = {key: value for key, value in item.items() if key not in self.identity_fields}
            row, _ = model.objects.update_or_create(**lookup, defaults=defaults)
            rows.append(row)
        return rows


class AIAccountLimitListSerializer(BulkUpsertListSerializer):
    identity_fields = ("account_type", "account_level")


class AIAccountLimitSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIAccountLimit
        fields = ("account_type", "account_level", "credits_session", "credits_weekly", "updated_at")
        read_only_fields = ("updated_at",)
        validators = []
        list_serializer_class = AIAccountLimitListSerializer


class AILimitsResetSerializer(serializers.Serializer):
    reset_at = serializers.DateTimeField()


class AIUserLimitOverrideSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIUserLimitOverride
        fields = ("credits_session", "credits_weekly", "note", "created_at", "updated_at")
        read_only_fields = ("created_at", "updated_at")


class AIUserLimitOverrideResponseSerializer(serializers.Serializer):
    credits_session = serializers.IntegerField(min_value=0, allow_null=True, required=False)
    credits_weekly = serializers.IntegerField(min_value=0, allow_null=True, required=False)
    note = serializers.CharField(allow_blank=True, required=False)
    created_at = serializers.DateTimeField(required=False)
    updated_at = serializers.DateTimeField(required=False)


def update_model_row(model, data):
    """Rename the catalog key and all foreign keys in the caller's transaction."""
    old_id = model.pk
    new_id = data.get("model", old_id)
    if data.get("provider", model.provider) != model.provider:
        raise serializers.ValidationError({"provider": "A model provider cannot be changed after creation."})
    if new_id != old_id and AIModel.objects.filter(pk=new_id).exists():
        raise serializers.ValidationError({"model": "A model with this identifier already exists."})
    for field, value in data.items():
        if field != "original_model":
            setattr(model, field, value)
    model.full_clean()
    if new_id == old_id:
        model.save()
        return model
    # Create the target first so every FK stays valid even on immediate-constraint databases.
    model.save(force_insert=True)
    for relation in AIModel._meta.related_objects:
        field = relation.field.attname
        relation.related_model.objects.filter(**{field: old_id}).update(**{field: new_id})
    AIModel.objects.filter(pk=old_id).delete()
    return model


class AIModelListSerializer(BulkUpsertListSerializer):
    identity_fields = ("model",)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        originals = [item.get("original_model", item["model"]) for item in attrs]
        if len(set(originals)) != len(originals):
            raise serializers.ValidationError("Duplicate original models.")
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        settings = AIUsageSettings.objects.select_for_update().get(pk=1)
        model_ids = [item.get("original_model", item["model"]) for item in validated_data]
        existing_models = {
            model.model: model for model in AIModel.objects.select_for_update().filter(model__in=model_ids)
        }
        unavailable_ids = [
            model_id
            for model_id in model_ids
            if model_id not in existing_models or existing_models[model_id].deleted_at is not None
        ]
        if unavailable_ids:
            raise serializers.ValidationError(
                f"Unknown or deleted models: {', '.join(unavailable_ids)}. Add new models separately."
            )
        protected_models = {settings.default_model_id, settings.fallback_model_id}
        # Validate all identities before writing, including collisions with deleted/reserved codes.
        for item, original in zip(validated_data, model_ids, strict=True):
            if original in protected_models and item.get("active", existing_models[original].active) is False:
                raise serializers.ValidationError("Change the default or fallback model before deactivating it.")
            if item["model"] != original and AIModel.objects.filter(pk=item["model"]).exists():
                raise serializers.ValidationError({"model": "A model with this identifier already exists."})
        return [
            update_model_row(existing_models[original], item)
            for item, original in zip(validated_data, model_ids, strict=True)
        ]


class AIModelSerializer(serializers.ModelSerializer):
    original_model = serializers.CharField(max_length=100, required=False, write_only=True)

    class Meta:
        model = AIModel
        fields = (
            "model",
            "original_model",
            "label",
            "provider",
            "minimum_account_level",
            "input_weight",
            "output_weight",
            "cache_read_weight",
            "cache_write_weight",
            "order",
            "active",
            "updated_at",
        )
        read_only_fields = ("updated_at",)
        extra_kwargs = {"model": {"validators": []}}
        list_serializer_class = AIModelListSerializer

    def validate_model(self, value):
        if (
            self.instance is None
            and not isinstance(self.parent, AIModelListSerializer)
            and AIModel.objects.filter(model=value).exists()
        ):
            raise serializers.ValidationError("A model with this identifier already exists.")
        return value

    def validate(self, attrs):
        original = attrs.get("original_model")
        if (
            original is not None
            and not isinstance(self.parent, AIModelListSerializer)
            and (self.instance is None or original != self.instance.pk)
        ):
            raise serializers.ValidationError({"original_model": "Original model does not match this record."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        AIUsageSettings.objects.select_for_update().get(pk=1)
        last_order = AIModel.objects.aggregate(value=Max("order"))["value"]
        validated_data.setdefault("order", 0 if last_order is None else last_order + 1)
        validated_data.setdefault("cache_write_weight", validated_data["input_weight"])
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        settings = AIUsageSettings.objects.select_for_update().get(pk=1)
        model = AIModel.objects.select_for_update().get(pk=instance.pk)
        if validated_data.get("active", model.active) is False and model.model in {
            settings.default_model_id,
            settings.fallback_model_id,
        }:
            raise serializers.ValidationError(
                {"active": "Change the default or fallback model before deactivating it."}
            )
        return update_model_row(model, validated_data)


class AIUsageSettingsSerializer(serializers.ModelSerializer):
    default_model = serializers.SlugRelatedField(
        slug_field="model",
        queryset=AIModel.objects.filter(active=True, deleted_at__isnull=True),
    )
    fallback_model = serializers.SlugRelatedField(
        slug_field="model",
        queryset=AIModel.objects.filter(active=True, deleted_at__isnull=True),
        allow_null=True,
    )

    class Meta:
        model = AIUsageSettings
        fields = (
            "limits_enabled",
            "grace_buffer_credits",
            "staff_bypass_limits",
            "default_model",
            "fallback_model",
            "fallback_throttle_seconds",
            "fallback_max_output_tokens",
            "updated_at",
        )
        read_only_fields = ("updated_at",)
        extra_kwargs = {"fallback_max_output_tokens": {"min_value": 16}}

    @transaction.atomic
    def update(self, instance, validated_data):
        settings = AIUsageSettings.objects.select_for_update().get(pk=instance.pk)
        model_ids = {
            model.model
            for model in (
                validated_data.get("default_model", settings.default_model),
                validated_data.get("fallback_model", settings.fallback_model),
            )
            if model is not None
        }
        active_model_ids = set(
            AIModel.objects.select_for_update()
            .filter(model__in=model_ids, active=True, deleted_at__isnull=True)
            .values_list("model", flat=True)
        )
        if active_model_ids != model_ids:
            raise serializers.ValidationError("Select active default and fallback models.")
        return super().update(settings, validated_data)


class AvailableAIModelSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIModel
        fields = ("model", "label", "provider")


class AvailableAIModelsSerializer(serializers.Serializer):
    default_model = serializers.CharField(allow_null=True)
    fallback_model = AvailableAIModelSerializer(allow_null=True)
    models = AvailableAIModelSerializer(many=True)


class AIUsageEventSerializer(serializers.ModelSerializer):
    provider = serializers.CharField(source="model.provider", read_only=True)

    class Meta:
        model = AIUsageEvent
        fields = (
            "id",
            "user",
            "scope",
            "model",
            "provider",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "credits",
            "conversation",
            "quiz",
            "request_id",
            "aborted",
            "finish_reason",
            "error",
            "latency_ms",
            "metadata",
            "quota_exempt",
            "created_at",
        )


class AIChatConversationListSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIChatConversation
        fields = ("id", "quiz", "scope", "title", "created_at", "updated_at")


class AIChatMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIChatMessage
        fields = ("message_id", "role", "content", "model", "order", "created_at")


class AIChatConversationSerializer(serializers.ModelSerializer):
    messages = AIChatMessageSerializer(many=True, read_only=True)

    class Meta:
        model = AIChatConversation
        fields = ("id", "quiz", "scope", "title", "created_at", "updated_at", "messages")


class InternalQuotaCheckSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    scope = serializers.ChoiceField(choices=AIUsageScope.choices, required=False)
    estimated_input_tokens = serializers.IntegerField(required=False, min_value=0)
    requested_model = serializers.CharField(max_length=100, required=False)
    available_providers = serializers.ListField(
        child=serializers.CharField(max_length=50),
        required=False,
        max_length=20,
    )


class InternalUsageReportSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    scope = serializers.ChoiceField(choices=AIUsageScope.choices)
    model = serializers.CharField(max_length=100)
    input_tokens = serializers.IntegerField(min_value=0, default=0)
    output_tokens = serializers.IntegerField(min_value=0, default=0)
    cache_read_tokens = serializers.IntegerField(min_value=0, default=0)
    cache_write_tokens = serializers.IntegerField(min_value=0, default=0)
    request_id = serializers.CharField(max_length=100)
    conversation_id = serializers.UUIDField(required=False, allow_null=True)
    quiz_id = serializers.UUIDField(required=False, allow_null=True)
    aborted = serializers.BooleanField(default=False)
    finish_reason = serializers.CharField(max_length=100, required=False, allow_blank=True)
    error = serializers.CharField(required=False, allow_blank=True)
    latency_ms = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    fallback_grant_id = serializers.UUIDField(required=False, allow_null=True)
    metadata = serializers.DictField(required=False)
    messages = serializers.ListField(child=serializers.DictField(), required=False, max_length=500)


class MyUsageQuerySerializer(serializers.Serializer):
    days = serializers.IntegerField(default=30, min_value=7, max_value=30)


class AdminStatsQuerySerializer(serializers.Serializer):
    days = serializers.IntegerField(default=30, min_value=1, max_value=365)


class AdminUsersQuerySerializer(serializers.Serializer):
    q = serializers.CharField(default="", allow_blank=True, trim_whitespace=True, max_length=200)
    overrides_only = serializers.BooleanField(default=False)


class AIUsageWindowSerializer(serializers.Serializer):
    used = CompactDecimalField(max_digits=20, decimal_places=6)
    limit = CompactDecimalField(max_digits=20, decimal_places=6, allow_null=True)
    remaining = CompactDecimalField(max_digits=20, decimal_places=6, allow_null=True)
    resets_at = serializers.DateTimeField(allow_null=True)


class AIUsageBreakdownSerializer(serializers.Serializer):
    model = serializers.CharField(required=False)
    scope = serializers.CharField(required=False)
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    events = serializers.IntegerField(min_value=0)


class AIModelUsageBreakdownSerializer(serializers.Serializer):
    model = serializers.CharField()
    label = serializers.CharField()
    provider = serializers.ChoiceField(choices=AIProvider.choices)
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    events = serializers.IntegerField(min_value=0)


class AIUsageDailySerializer(serializers.Serializer):
    date = serializers.DateField()
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    events = serializers.IntegerField(min_value=0)


class AIUsageSummarySerializer(serializers.Serializer):
    session = AIUsageWindowSerializer()
    weekly = AIUsageWindowSerializer()
    limits_enabled = serializers.BooleanField()
    exhausted = serializers.BooleanField()
    blocked_until = serializers.DateTimeField(allow_null=True)
    fallback_resets_at = serializers.DateTimeField(allow_null=True)
    active_models = serializers.ListField(child=serializers.CharField())
    fallback_model = serializers.CharField(allow_null=True)
    daily = AIUsageDailySerializer(many=True)
    by_model = AIUsageBreakdownSerializer(many=True)
    by_scope = AIUsageBreakdownSerializer(many=True)


class QuotaUsageSerializer(serializers.Serializer):
    session = AIUsageWindowSerializer()
    weekly = AIUsageWindowSerializer()


class QuotaDecisionSerializer(serializers.Serializer):
    allowed = serializers.BooleanField()
    would_block = serializers.BooleanField()
    limits_enabled = serializers.BooleanField()
    exceeded_window = serializers.ChoiceField(
        choices=("session", "weekly", "input", "fallback_throttle", "model_unavailable"),
        allow_null=True,
    )
    resets_at = serializers.DateTimeField(allow_null=True)
    usage = QuotaUsageSerializer()
    suggested_max_output_tokens = serializers.IntegerField(min_value=1)
    quota_tier = serializers.ChoiceField(choices=("normal", "fallback"))
    fallback_model = serializers.CharField(allow_null=True)
    fallback_grant_id = serializers.UUIDField(allow_null=True)
    fallback_resets_at = serializers.DateTimeField(allow_null=True)
    resolved_model = serializers.CharField(allow_null=True)
    resolved_provider = serializers.CharField(allow_null=True)
    active_models = serializers.ListField(child=serializers.CharField())


class UsageReportResultSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    credits = CompactDecimalField(max_digits=18, decimal_places=6)
    created = serializers.BooleanField()


class AdminPermissionsSerializer(serializers.Serializer):
    view_stats = serializers.BooleanField()
    manage_limits = serializers.BooleanField()


class AdminUserSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    account_type = serializers.CharField(allow_null=True)
    account_level = serializers.CharField(allow_null=True)
    has_override = serializers.BooleanField()
    usage = AIUsageSummarySerializer()


class AdminStatsTotalsSerializer(serializers.Serializer):
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    input_tokens = serializers.IntegerField(min_value=0)
    output_tokens = serializers.IntegerField(min_value=0)
    cache_read_tokens = serializers.IntegerField(min_value=0)
    cache_write_tokens = serializers.IntegerField(min_value=0)
    events = serializers.IntegerField(min_value=0)
    aborted = serializers.IntegerField(min_value=0)
    errors = serializers.IntegerField(min_value=0)


class AdminStatsDailySerializer(serializers.Serializer):
    day = serializers.DateField()
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    events = serializers.IntegerField(min_value=0)


class AdminStatsTopUserSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    user__email = serializers.EmailField(allow_null=True)
    credits = CompactDecimalField(max_digits=20, decimal_places=6)
    events = serializers.IntegerField(min_value=0)


class AdminStatsSerializer(serializers.Serializer):
    totals = AdminStatsTotalsSerializer()
    by_model = AIModelUsageBreakdownSerializer(many=True)
    by_scope = AIUsageBreakdownSerializer(many=True)
    top_users = AdminStatsTopUserSerializer(many=True)
    daily = AdminStatsDailySerializer(many=True)
    limits_enabled = serializers.BooleanField()


class GenerateQuizFromPDFSerializer(serializers.Serializer):
    pdf_files = serializers.ListField(
        child=serializers.FileField(allow_empty_file=False),
        min_length=1,
        max_length=MAX_PDF_FILES,
        help_text=f"1–{MAX_PDF_FILES} PDFs, each at most {MAX_PDF_SIZE_MB} MB and {MAX_TOTAL_PDF_SIZE_MB} MB together. "
        "Repeat the field to send several files.",
    )
    question_count = serializers.IntegerField(
        min_value=1,
        max_value=MAX_GENERATED_QUESTIONS,
        default=10,
        help_text="The quiz may have fewer questions, e.g. when the PDFs hold too little text.",
    )
    difficulty = serializers.ChoiceField(choices=("easy", "medium", "hard"), default="medium")
    model = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        help_text="Silver and gold accounts only: an OpenAI or Anthropic model id from /api/ai/models/. "
        "Defaults to the saved model preference; other accounts always use the default model.",
    )

    def validate_pdf_files(self, files):
        for upload in files:
            if upload.size > MAX_PDF_SIZE_BYTES:
                raise serializers.ValidationError(f"{upload.name} is larger than {MAX_PDF_SIZE_MB} MB.")
        if sum(upload.size for upload in files) > MAX_TOTAL_PDF_SIZE_BYTES:
            raise serializers.ValidationError(f"The PDFs must be at most {MAX_TOTAL_PDF_SIZE_MB} MB together.")
        return files


class GeneratedAnswerSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    order = serializers.IntegerField()
    text = serializers.CharField()
    is_correct = serializers.BooleanField()


class GeneratedQuestionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    order = serializers.IntegerField()
    text = serializers.CharField()
    explanation = serializers.CharField(allow_blank=True)
    type = serializers.ChoiceField(choices=QuestionType.choices)
    is_ai_generated = serializers.BooleanField()
    answers = GeneratedAnswerSerializer(many=True)


class GeneratedQuizSerializer(serializers.Serializer):
    title = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    is_ai_generated = serializers.BooleanField()
    questions = GeneratedQuestionSerializer(many=True)


class QuizGenerationErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField(required=False)
    errors = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        help_text="Field errors, present when code is invalid_request.",
    )


class ThrottledSerializer(serializers.Serializer):
    detail = serializers.CharField()


class QuizGenerationJobErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    quota = QuotaDecisionSerializer(allow_null=True, help_text="The quota decision when code is quota_exceeded.")


class QuizGenerationSourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIQuizGenerationSource
        fields = ("name", "size")
        read_only_fields = fields


class QuizGenerationJobSerializer(serializers.ModelSerializer):
    model = serializers.CharField(source="model_id", allow_null=True)
    files = QuizGenerationSourceSerializer(source="sources", many=True, read_only=True)
    error = serializers.SerializerMethodField()
    result = GeneratedQuizSerializer(allow_null=True, help_text="The generated quiz once status is succeeded.")

    class Meta:
        model = AIQuizGenerationJob
        fields = (
            "id",
            "status",
            "stage",
            "progress",
            "files_done",
            "files_total",
            "calls_done",
            "calls_total",
            "question_count",
            "difficulty",
            "model",
            "files",
            "created_at",
            "started_at",
            "finished_at",
            "error",
            "result",
        )
        read_only_fields = fields

    @extend_schema_field(QuizGenerationJobErrorSerializer(allow_null=True))
    def get_error(self, job):
        if job.status != AIQuizGenerationJob.Status.FAILED:
            return None
        return {"code": job.error_code, "message": job.error_message, "quota": job.error_details}


class QuizGenerationJobSummarySerializer(QuizGenerationJobSerializer):
    class Meta(QuizGenerationJobSerializer.Meta):
        fields = tuple(field for field in QuizGenerationJobSerializer.Meta.fields if field != "result")
        read_only_fields = fields


class QuizGenerationInProgressSerializer(QuizGenerationErrorSerializer):
    job_id = serializers.UUIDField(allow_null=True, help_text="Null when that job has finished in the meantime.")
