from datetime import timedelta

from django.db import models, transaction
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from quizzes.models import (
    Answer,
    AnswerRecord,
    Comment,
    Folder,
    FolderType,
    Question,
    QuestionChangeSuggestion,
    Quiz,
    QuizRating,
    QuizSession,
    QuizVersion,
    SharedQuiz,
)
from quizzes.services.history import decode_snapshot, question_snapshot
from quizzes.services.question_validation import validate_question
from uploads.models import UploadedImage
from users.models import StudyGroup, User, UserSettings
from users.serializers import (
    PublicUserSerializer,
    StudyGroupSerializer,
    UserSettingsSerializer,
)


def quiz_with_content(pk):
    """A quiz with its questions, answers and their images loaded, for
    serializing without a query per image."""
    return Quiz.objects.prefetch_related(
        models.Prefetch("questions", queryset=Question.objects.select_related("image_upload")),
        models.Prefetch("questions__answers", queryset=Answer.objects.select_related("image_upload")),
    ).get(pk=pk)


def claim_ids(model, rows):
    """Keeps the client-generated "id" of rows about to be created, unless it
    is repeated or another row already uses it, in which case it is dropped
    and the row gets a new ID.

    Clients create IDs for new questions and answers, so a second save, or a
    retried one whose response was lost, updates the same rows instead of
    deleting and recreating them. Call this after deleting replaced rows.
    """
    wanted = {row["id"] for row in rows if row.get("id") is not None}
    taken = set(model.objects.filter(id__in=wanted).values_list("id", flat=True)) if wanted else set()
    seen = set()
    for row in rows:
        row_id = row.pop("id", None)
        if row_id is not None and row_id not in taken and row_id not in seen:
            seen.add(row_id)
            row["id"] = row_id


class UploadedImageField(serializers.PrimaryKeyRelatedField):
    """An uploaded image by ID. A view which already loaded the images in
    bulk passes them as `context["uploads"]`, keyed by ID string, so nested
    rows do not each query for theirs."""

    def __init__(self, **kwargs):
        kwargs.setdefault("queryset", UploadedImage.objects.all())
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        uploads = self.context.get("uploads")
        if uploads is None:
            return super().to_internal_value(data)
        upload = uploads.get(str(data))
        if upload is None:
            self.fail("does_not_exist", pk_value=data)
        return upload


class AnswerSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)

    image_url = serializers.URLField(required=False, allow_blank=True, allow_null=True)
    image = serializers.SerializerMethodField()
    image_upload = UploadedImageField()
    image_width = serializers.IntegerField(source="image_upload.width", read_only=True, allow_null=True)
    image_height = serializers.IntegerField(source="image_upload.height", read_only=True, allow_null=True)

    class Meta:
        model = Answer
        fields = [
            "id",
            "order",
            "text",
            "image_url",
            "image",
            "image_upload",
            "image_width",
            "image_height",
            "is_correct",  # frontend knows if the answer is correct!
        ]

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, obj):
        if obj.image_upload and obj.image_upload.image:
            request = self.context.get("request")
            url = obj.image_upload.image.url
            if request is not None:
                return request.build_absolute_uri(url)
            return url
        return obj.image_url


class QuestionSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)
    order = serializers.IntegerField(required=False)
    answers = AnswerSerializer(many=True)
    quiz = serializers.PrimaryKeyRelatedField(queryset=Quiz.objects.all(), required=False)

    image_url = serializers.URLField(required=False, allow_blank=True, allow_null=True)
    image = serializers.SerializerMethodField()
    image_upload = UploadedImageField()
    image_width = serializers.IntegerField(source="image_upload.width", read_only=True, allow_null=True)
    image_height = serializers.IntegerField(source="image_upload.height", read_only=True, allow_null=True)

    class Meta:
        model = Question

        fields = [
            "id",
            "order",
            "text",
            "image_url",
            "image",
            "image_upload",
            "image_width",
            "image_height",
            "explanation",
            "type",
            "open_matching",
            "answers",
            "quiz",
            "is_ai_generated",
            "is_markdown_enabled",
        ]

    def validate(self, data):
        user = self.context["request"].user
        new_quiz = data.get("quiz")

        if not self.instance and not new_quiz and self.root == self:
            raise serializers.ValidationError({"quiz": "This field is required."})

        if new_quiz and not new_quiz.can_edit(user):
            raise serializers.ValidationError({"quiz": "You do not have permission to add a question to this quiz."})

        if new_quiz and new_quiz.folder.folder_type == FolderType.TRASH:
            raise serializers.ValidationError({"quiz": "Cannot add questions to a deleted quiz."})

        return data

    @transaction.atomic
    def create(self, validated_data):
        answers_data = validated_data.pop("answers")
        if "order" not in validated_data:
            quiz = validated_data["quiz"]
            max_order = quiz.questions.aggregate(models.Max("order"))["order__max"]
            validated_data["order"] = (max_order or 0) + 1
        claim_ids(Question, [validated_data])
        question = Question.objects.create(**validated_data)

        claim_ids(Answer, answers_data)
        for answer_data in answers_data:
            Answer.objects.create(question=question, **answer_data)

        return question

    @transaction.atomic
    def update(self, instance, validated_data):
        answers_data = validated_data.pop("answers", None)

        instance.order = validated_data.get("order", instance.order)
        instance.text = validated_data.get("text", instance.text)

        instance.image_url = validated_data.get("image_url", instance.image_url)
        if "image_upload" in validated_data:
            # Reading the current image as a default would query for it.
            instance.image_upload = validated_data["image_upload"]

        instance.explanation = validated_data.get("explanation", instance.explanation)
        instance.type = validated_data.get("type", instance.type)
        instance.open_matching = validated_data.get("open_matching", instance.open_matching)
        instance.save()

        if answers_data is not None:
            existing_ids = set(instance.answers.values_list("id", flat=True))
            incoming_ids = set(item["id"] for item in answers_data if "id" in item)

            ids_to_delete = existing_ids - incoming_ids
            Answer.objects.filter(id__in=ids_to_delete).delete()
            claim_ids(Answer, [item for item in answers_data if item.get("id") not in existing_ids])

            for answer_data in answers_data:
                answer_id = answer_data.get("id", None)

                if answer_id and answer_id in existing_ids:
                    answer = Answer.objects.get(id=answer_id, question=instance)
                    answer.order = answer_data.get("order", answer.order)
                    answer.text = answer_data.get("text", answer.text)

                    if "image_url" in answer_data:
                        answer.image_url = answer_data["image_url"]
                    if "image_upload" in answer_data:
                        answer.image_upload = answer_data["image_upload"]

                    answer.is_correct = answer_data.get("is_correct", answer.is_correct)
                    answer.save()
                else:
                    Answer.objects.create(question=instance, **answer_data)

        return instance

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, obj):
        if obj.image_upload and obj.image_upload.image:
            request = self.context.get("request")
            url = obj.image_upload.image.url
            if request is not None:
                return request.build_absolute_uri(url)
            return url
        return obj.image_url


class BulkCreateQuestionsSerializer(serializers.Serializer):
    quiz = serializers.PrimaryKeyRelatedField(queryset=Quiz.objects.all())
    questions = QuestionSerializer(many=True)

    def validate(self, data):
        user = self.context["request"].user
        quiz = data["quiz"]
        if not quiz.can_edit(user):
            raise serializers.ValidationError({"quiz": "You do not have permission to add questions to this quiz."})
        if quiz.folder.folder_type == FolderType.TRASH:
            raise serializers.ValidationError({"quiz": "Cannot add questions to a deleted quiz."})
        if not data["questions"]:
            raise serializers.ValidationError({"questions": "At least one question is required."})
        return data

    @transaction.atomic
    def create(self, validated_data):
        quiz = validated_data["quiz"]
        questions_data = validated_data["questions"]
        max_order = quiz.questions.aggregate(models.Max("order"))["order__max"] or 0

        questions_to_create = []
        questions_answers_data = []

        claim_ids(Question, questions_data)
        claim_ids(Answer, [a_data for q_data in questions_data for a_data in q_data.get("answers", [])])
        for q_data in questions_data:
            answers_data = q_data.pop("answers", [])
            q_data.pop("quiz", None)
            max_order += 1
            q_data.setdefault("order", max_order)
            questions_to_create.append(Question(quiz=quiz, **q_data))
            questions_answers_data.append(answers_data)

        created_questions = Question.objects.bulk_create(questions_to_create)

        all_answers = []
        for question, answers_data in zip(created_questions, questions_answers_data):
            for a_data in answers_data:
                all_answers.append(Answer(question=question, **a_data))

        if all_answers:
            Answer.objects.bulk_create(all_answers)

        return created_questions


@extend_schema_field(serializers.FloatField())
class DurationInSecondsField(serializers.Field):
    """Field for handling DurationField as total seconds."""

    def to_representation(self, value):
        if isinstance(value, timedelta):
            return value.total_seconds()
        return value

    def to_internal_value(self, data):
        try:
            return timedelta(seconds=float(data))
        except (ValueError, TypeError):
            self.fail("invalid")


class AnswerRecordSerializer(serializers.ModelSerializer):
    """Serializer for AnswerRecord."""

    class Meta:
        model = AnswerRecord
        fields = ["id", "question", "selected_answers", "was_correct", "answered_at"]
        read_only_fields = ["id", "answered_at", "was_correct"]


class QuizSessionSerializer(serializers.ModelSerializer):
    """Serializer for QuizSession (new progress tracking)."""

    study_time = DurationInSecondsField(required=False)
    answers = AnswerRecordSerializer(many=True, read_only=True)

    class Meta:
        model = QuizSession
        fields = [
            "id",
            "quiz",
            "user",
            "current_question",
            "study_time",
            "is_active",
            "started_at",
            "updated_at",
            "ended_at",
            "answers",
        ]
        read_only_fields = ["id", "quiz", "user", "started_at", "updated_at", "ended_at"]


class QuizSerializer(serializers.ModelSerializer):
    creator = PublicUserSerializer(read_only=True)
    can_edit = serializers.SerializerMethodField()
    questions = QuestionSerializer(many=True)

    user_settings = UserSettingsSerializer(read_only=True, required=False, allow_null=True)
    current_session = QuizSessionSerializer(read_only=True, required=False, allow_null=True)

    has_external_images = serializers.SerializerMethodField()

    class Meta:
        model = Quiz
        fields = [
            "id",
            "title",
            "description",
            "creator",
            "visibility",
            "is_anonymous",
            "allow_anonymous",
            "is_ai_generated",
            "version",
            "archived_at",
            "deleted_at",
            "questions",
            "can_edit",
            "folder",
            "user_settings",
            "current_session",
            "has_external_images",
        ]
        read_only_fields = ["creator", "version", "archived_at", "deleted_at", "can_edit", "folder"]

    def get_can_edit(self, obj) -> bool:
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            return obj.can_edit(request.user)
        return False

    @extend_schema_field(serializers.BooleanField())
    def get_has_external_images(self, obj) -> bool:
        """Check if any question or answer uses an external image URL (not uploaded).

        Walks the prefetched questions/answers in Python to avoid extra SQL.
        """
        for question in obj.questions.all():
            if question.image_url and question.image_upload_id is None:
                return True
            for answer in question.answers.all():
                if answer.image_url and answer.image_upload_id is None:
                    return True
        return False

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else self.context.get("user")

        if not user or (instance.is_anonymous and user != instance.creator):
            data["creator"] = None

        if user and user.is_authenticated:
            includes = [item.strip() for item in request.query_params.get("include", "").split(",")] if request else []

            if "user_settings" in includes and hasattr(user, "settings"):
                user_settings, _ = UserSettings.objects.get_or_create(user=user)
                data["user_settings"] = UserSettingsSerializer(user_settings).data
            else:
                data.pop("user_settings", None)

            if "current_session" in includes:
                session, _ = QuizSession.get_or_create_active(instance, user)
                data["current_session"] = QuizSessionSerializer(session).data
            else:
                data.pop("current_session", None)

            if user.owns_quiz_via_folder(instance):
                data["folder"] = FolderSerializer(instance.folder).data
            else:
                data.pop("folder", None)
        else:
            data.pop("user_settings", None)
            data.pop("current_session", None)
            data.pop("folder", None)

        return data

    @transaction.atomic
    def create(self, validated_data):
        """Create quiz with nested questions and answers in single transaction."""
        questions_data = validated_data.pop("questions", [])
        quiz = Quiz.objects.create(**validated_data)
        self._create_questions(quiz, questions_data)
        return quiz

    @transaction.atomic
    def update(self, instance, validated_data):
        """Update quiz fields and nested questions/answers in single transaction."""
        questions_data = validated_data.pop("questions", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if questions_data is not None:
            self._sync_questions(instance, questions_data)

        return quiz_with_content(instance.pk)

    def _create_questions(self, quiz, questions_data):
        """Bulk create questions and their answers."""
        if not questions_data:
            return

        questions_to_create = []
        questions_answers_data = []

        claim_ids(Question, questions_data)
        claim_ids(Answer, [a_data for q_data in questions_data for a_data in q_data.get("answers", [])])
        for q_data in questions_data:
            answers_data = q_data.pop("answers", [])
            # Clients echo back the question's own `quiz`; it is this quiz.
            q_data.pop("quiz", None)
            questions_to_create.append(Question(quiz=quiz, **q_data))
            questions_answers_data.append(answers_data)

        created_questions = Question.objects.bulk_create(questions_to_create)

        all_answers = []
        for question, answers_data in zip(created_questions, questions_answers_data):
            for a_data in answers_data:
                all_answers.append(Answer(question=question, **a_data))

        if all_answers:
            Answer.objects.bulk_create(all_answers)

    def _bulk_create_answers(self, question, answers_data):
        """Bulk create answers for a single question."""
        if not answers_data:
            return
        for a in answers_data:
            a.pop("id", None)
        answers = [Answer(question=question, **a) for a in answers_data]
        Answer.objects.bulk_create(answers)

    def _has_changes(self, obj, data, fields):
        """Check if any field values differ between object and data."""
        return any(field in data and getattr(obj, field) != data[field] for field in fields)

    def _sync_questions(self, quiz, questions_data):
        """
        Synchronize questions with incoming data.

        - Existing questions (by ID) are updated
        - Missing questions are deleted
        - New questions are created, keeping a client-generated ID when it is free
        """
        # With the images joined, comparing them below needs no query per row.
        existing_questions = {
            q.id: q
            for q in quiz.questions.select_related("image_upload").prefetch_related(
                models.Prefetch("answers", queryset=Answer.objects.select_related("image_upload"))
            )
        }
        existing_ids = set(existing_questions.keys())
        incoming_ids = set()

        questions_to_update = []
        questions_to_create = []
        answers_to_sync = []

        question_fields = [
            "order",
            "text",
            "image_url",
            "image_upload",
            "explanation",
            "type",
            "open_matching",
            "is_markdown_enabled",
            "is_ai_generated",
        ]

        for q_data in questions_data:
            answers_data = q_data.pop("answers", [])
            question_id = q_data.get("id")

            if question_id and question_id in existing_ids:
                q_data.pop("id")
                question = existing_questions[question_id]
                incoming_ids.add(question_id)
                answers_to_sync.append((question, answers_data))

                if self._has_changes(question, q_data, question_fields):
                    for attr, value in q_data.items():
                        setattr(question, attr, value)
                    questions_to_update.append(question)
            else:
                questions_to_create.append((q_data, answers_data))

        removed_ids = existing_ids - incoming_ids
        if removed_ids:
            for q_id in removed_ids:
                q = existing_questions[q_id]
                affected = QuizSession.objects.filter(current_question=q, is_active=True)
                if affected.exists():
                    new_q = quiz.questions.exclude(id__in=removed_ids).order_by("?").first()
                    affected.update(current_question=new_q)
            Question.objects.filter(id__in=removed_ids).delete()

        if questions_to_update:
            Question.objects.bulk_update(questions_to_update, question_fields)

        self._batch_sync_answers(answers_to_sync)

        if questions_to_create:
            self._create_questions(
                quiz, [dict(**q_data, answers=answers_data) for q_data, answers_data in questions_to_create]
            )

    def _batch_sync_answers(self, answers_to_sync):
        """
        Batch sync answers for multiple questions in minimal DB queries.

        Collects all answer updates, creates, and deletes across all questions
        and executes them in 3 total queries (1 delete, 1 update, 1 create).
        """
        if not answers_to_sync:
            return

        all_answers_to_update = []
        answers_to_create = []
        all_answer_ids_to_delete = set()

        answer_fields = ["order", "text", "image_url", "image_upload", "is_correct"]

        for question, answers_data in answers_to_sync:
            existing_answers = {a.id: a for a in question.answers.all()}
            existing_ids = set(existing_answers.keys())
            incoming_ids = set()

            for a_data in answers_data:
                answer_id = a_data.get("id")

                if answer_id and answer_id in existing_ids:
                    a_data.pop("id")
                    answer = existing_answers[answer_id]
                    incoming_ids.add(answer_id)

                    if self._has_changes(answer, a_data, answer_fields):
                        for attr, value in a_data.items():
                            setattr(answer, attr, value)
                        all_answers_to_update.append(answer)
                else:
                    answers_to_create.append((question, a_data))

            all_answer_ids_to_delete.update(existing_ids - incoming_ids)

        if all_answer_ids_to_delete:
            Answer.objects.filter(id__in=all_answer_ids_to_delete).delete()

        if all_answers_to_update:
            Answer.objects.bulk_update(all_answers_to_update, answer_fields)

        if answers_to_create:
            # After the deletes, so an answer moved between questions keeps its ID.
            claim_ids(Answer, [a_data for _, a_data in answers_to_create])
            Answer.objects.bulk_create([Answer(question=question, **a_data) for question, a_data in answers_to_create])


class QuizMetaDataSerializer(serializers.ModelSerializer):
    creator = PublicUserSerializer(read_only=True)
    can_edit = serializers.SerializerMethodField()
    last_used_at = serializers.SerializerMethodField()
    quiz_rating = serializers.SerializerMethodField()
    average_rating = serializers.SerializerMethodField()
    review_count = serializers.SerializerMethodField()

    class Meta:
        model = Quiz
        fields = [
            "id",
            "title",
            "description",
            "creator",
            "visibility",
            "is_anonymous",
            "allow_anonymous",
            "is_ai_generated",
            "created_at",
            "updated_at",
            "archived_at",
            "deleted_at",
            "last_used_at",
            "version",
            "can_edit",
            "folder",
            "quiz_rating",
            "average_rating",
            "review_count",
        ]
        read_only_fields = [
            "creator",
            "is_ai_generated",
            "created_at",
            "updated_at",
            "archived_at",
            "deleted_at",
            "last_used_at",
            "version",
            "can_edit",
            "folder",
            "quiz_rating",
            "average_rating",
            "review_count",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else self.context.get("user")
        if not user or (instance.is_anonymous and user != instance.creator):
            data["creator"] = None

        if user and user.is_authenticated and user.owns_quiz_via_folder(instance):
            data["folder"] = FolderSerializer(instance.folder).data
        else:
            data.pop("folder", None)
        return data

    def _is_authenticated(self):
        request = self.context.get("request")
        return request and request.user.is_authenticated

    def get_last_used_at(self, obj: Quiz):
        if self._is_authenticated():
            return obj.get_last_used_at(self.context.get("request").user)

        return None

    def get_can_edit(self, obj: Quiz) -> bool:
        if self._is_authenticated():
            return obj.can_edit(self.context.get("request").user)
        return False

    def get_quiz_rating(self, obj: Quiz):
        if not self._is_authenticated():
            return None
        # Prefer prefetched rating (set via Prefetch(to_attr="_user_rating"))
        # to avoid N+1 when listing quizzes.
        cached = getattr(obj, "_user_rating", None)
        if cached is not None:
            return cached[0].score if cached else None
        user = self.context.get("request").user
        rating = obj.ratings.filter(user=user).first()
        return rating.score if rating else None

    def get_average_rating(self, obj: Quiz):
        annotated = getattr(obj, "avg_rating", None)
        return annotated if annotated is not None else obj.get_average_rating()

    def get_review_count(self, obj: Quiz):
        annotated = getattr(obj, "review_count", None)
        return annotated if annotated is not None else obj.get_review_count()


class QuizMetaDataWithQuestionSerializer(QuizMetaDataSerializer):
    """Extended metadata serializer that optionally includes a preview question."""

    preview_question = QuestionSerializer(read_only=True, allow_null=True)
    question_count = serializers.IntegerField(read_only=True)

    class Meta(QuizMetaDataSerializer.Meta):
        fields = QuizMetaDataSerializer.Meta.fields + ["preview_question", "question_count"]


class SharedQuizSerializer(serializers.ModelSerializer):
    quiz = QuizMetaDataSerializer(read_only=True)
    user = PublicUserSerializer(read_only=True)
    group = StudyGroupSerializer(source="study_group", read_only=True)
    quiz_id = serializers.PrimaryKeyRelatedField(queryset=Quiz.objects.all(), source="quiz", write_only=True)
    user_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), source="user", write_only=True, required=False
    )
    study_group_id = serializers.PrimaryKeyRelatedField(
        queryset=StudyGroup.objects.all(),
        source="study_group",
        write_only=True,
        required=False,
    )
    allow_edit = serializers.BooleanField(required=False, default=False)

    class Meta:
        model = SharedQuiz
        fields = [
            "id",
            "quiz",
            "quiz_id",
            "user",
            "user_id",
            "group",
            "study_group_id",
            "allow_edit",
        ]
        optional_fields = ["user_id", "study_group_id", "allow_edit"]

    def validate(self, attrs):
        user = attrs.get("user")
        study_group = attrs.get("study_group")

        # Never allow both user and study_group to be provided simultaneously
        if user and study_group:
            raise serializers.ValidationError("Only one of 'user_id' or 'study_group_id' can be provided, not both.")

        # For create operations (no instance) or when both fields are missing,
        # require at least one field to be provided
        if (not user and not study_group) and (
            not self.instance or (not self.instance.user and not self.instance.study_group)
        ):
            raise serializers.ValidationError("You must provide either 'user_id' or 'study_group_id'.")

        return attrs


class FolderSerializer(serializers.ModelSerializer):
    quizzes = serializers.PrimaryKeyRelatedField(many=True, read_only=True)
    subfolders = serializers.PrimaryKeyRelatedField(many=True, read_only=True)

    class Meta:
        model = Folder
        fields = ["id", "name", "created_at", "parent", "quizzes", "subfolders", "folder_type"]
        read_only_fields = ["id", "created_at", "quizzes", "subfolders", "folder_type"]

    def validate(self, attrs):
        instance = self.instance

        if instance and instance.folder_type in Folder.PROTECTED_FOLDER_TYPES:
            folder_type = instance.get_folder_type_display().lower()
            if "name" in attrs and attrs["name"] != instance.name:
                raise serializers.ValidationError({"name": f"Cannot rename {folder_type} folder."})

            if "parent" in attrs:
                raise serializers.ValidationError({"parent": f"Cannot move {folder_type} folder."})

        return attrs

    def validate_parent(self, value):
        if value is None:
            return value

        user = self.context["request"].user
        if value.owner != user:
            raise serializers.ValidationError("You can only create folders inside your own folders.")

        if value.folder_type in Folder.PROTECTED_FOLDER_TYPES:
            raise serializers.ValidationError(
                f"Cannot create subfolders in {value.get_folder_type_display().lower()} folder."
            )

        return value


class MoveFolderSerializer(serializers.Serializer):
    parent_id = serializers.UUIDField(allow_null=True)

    def validate_parent_id(self, value):
        user = self.context["request"].user
        folder_to_move = self.context["view"].get_object()

        if folder_to_move.is_root:
            raise serializers.ValidationError("The root folder cannot be moved.")

        if (
            Folder.objects.filter(owner=user, parent_id=value, name=folder_to_move.name)
            .exclude(id=folder_to_move.id)
            .exists()
        ):
            raise serializers.ValidationError(
                f"A folder with the name '{folder_to_move.name}' already exists in this destination."
            )

        if value:
            try:
                target_parent = Folder.objects.get(id=value, owner=user)
            except Folder.DoesNotExist:
                raise serializers.ValidationError(
                    "The destination folder does not exist or you do not have access to it."
                )

            if str(value) == str(folder_to_move.id):
                raise serializers.ValidationError("You cannot move a folder into itself.")

            if target_parent.folder_type in Folder.PROTECTED_FOLDER_TYPES:
                raise serializers.ValidationError(
                    f"Cannot move folders into {target_parent.get_folder_type_display().lower()} folder."
                )

            current = target_parent
            while current:
                if current.id == folder_to_move.id:
                    raise serializers.ValidationError("You cannot move a folder into its own subfolder.")
                current = current.parent

        return value


class QuizSearchResultSerializer(serializers.ModelSerializer):
    """Serializer for search results."""

    creator = serializers.CharField(source="creator.full_name", read_only=True)

    class Meta:
        model = Quiz
        fields = [
            "id",
            "title",
            "description",
            "creator",
            "is_anonymous",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None) if request else self.context.get("user")
        if instance.is_anonymous and user and user != instance.creator:
            data["creator"] = None
        return data


class MoveQuizSerializer(serializers.Serializer):
    folder_id = serializers.UUIDField(allow_null=True)

    def validate_folder_id(self, value):
        user = self.context["request"].user

        if not value:
            return user.root_folder_id

        if not Folder.objects.filter(id=value, owner=user).exists():
            raise serializers.ValidationError("The folder does not exist or you do not have access to it.")

        return value


class LibraryItemSerializer(serializers.Serializer):
    def to_representation(self, instance):
        user = self.context["request"].user

        if isinstance(instance, Folder):
            return {
                "id": instance.id,
                "name": instance.name,
                "type": "folder",
                "owner": PublicUserSerializer(instance.owner).data,
                "can_edit": instance.has_edit_permission(user),
                "created_at": instance.created_at,
            }

        if isinstance(instance, Quiz):
            if instance.is_anonymous and user != instance.creator:
                owner = None
            else:
                owner = PublicUserSerializer(instance.folder.owner).data
            return {
                "id": instance.id,
                "name": instance.title,
                "description": instance.description,
                "type": "quiz",
                "owner": owner,
                "can_edit": instance.can_edit(user),
                "created_at": instance.created_at,
                "archived_at": instance.archived_at,
                "deleted_at": instance.deleted_at,
            }

        return super().to_representation(instance)


class RecordAnswerSerializer(serializers.Serializer):
    question_id = serializers.UUIDField()
    selected_answers = serializers.ListField(allow_empty=True)


class QuestionStatsSerializer(serializers.Serializer):
    """Serializer for per-question statistics within a quiz stats response."""

    question_id = serializers.UUIDField()
    attempts = serializers.IntegerField()
    correct_attempts = serializers.IntegerField()
    last_answered_at = serializers.DateTimeField(allow_null=True)


class QuizStatsSerializer(serializers.Serializer):
    """Serializer for aggregated quiz statistics for the current user."""

    quiz_id = serializers.UUIDField()
    total_answers = serializers.IntegerField()
    correct_answers = serializers.IntegerField()
    wrong_answers = serializers.IntegerField()
    accuracy = serializers.FloatField()
    first_answer_accuracy = serializers.FloatField()
    study_time_seconds = serializers.IntegerField(allow_null=True)
    total_study_time_seconds = serializers.IntegerField()
    average_study_time_seconds = serializers.IntegerField()
    sessions_count = serializers.IntegerField()
    unique_users_count = serializers.IntegerField(allow_null=True, required=False)
    last_activity_at = serializers.DateTimeField(allow_null=True)
    per_question = QuestionStatsSerializer(many=True, required=False)


class QuizRatingSerializer(serializers.ModelSerializer):
    user = PublicUserSerializer(default=serializers.CurrentUserDefault(), read_only=True)

    class Meta:
        model = QuizRating
        fields = ["id", "user", "quiz", "score", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_quiz(self, value):
        if self.instance and self.instance.quiz_id != value.id:
            raise serializers.ValidationError("Cannot change the quiz of an existing rating")
        return value


class SuggestedAnswerSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)

    class Meta:
        model = Answer
        fields = ["id", "order", "text", "is_correct"]
        extra_kwargs = {
            "text": {"required": True, "trim_whitespace": False},
            "is_correct": {"required": True},
        }


class SuggestedContentSerializer(serializers.ModelSerializer):
    """The parts of a question which a suggestion can change."""

    answers = SuggestedAnswerSerializer(many=True, required=False)

    class Meta:
        model = Question
        fields = ["text", "explanation", "type", "open_matching", "answers"]
        # Compared with the stored question, so kept exactly as sent.
        extra_kwargs = {"text": {"trim_whitespace": False}, "explanation": {"trim_whitespace": False}}


class RejectUnknownFieldsMixin:
    """Dropping an unknown field would accept a suggestion without making all of its changes."""

    def to_internal_value(self, data):
        unknown = sorted(set(data) - set(self.fields)) if isinstance(data, dict) else []
        if unknown:
            raise serializers.ValidationError({field: "A suggestion cannot set this field." for field in unknown})
        return super().to_internal_value(data)


class ChangedAnswerSerializer(RejectUnknownFieldsMixin, SuggestedAnswerSerializer):
    pass


class SuggestedChangesSerializer(RejectUnknownFieldsMixin, SuggestedContentSerializer):
    """Only the fields to change. `answers` is the full new list: existing
    answers keep their `id` (and image), left out ones are removed."""

    answers = ChangedAnswerSerializer(many=True, required=False)


class QuestionChangeSuggestionSerializer(serializers.ModelSerializer):
    """`base` is the question as its author saw it, with at least the changed
    fields. It may be the whole question from the API; other fields are ignored."""

    base = SuggestedContentSerializer()
    changes = SuggestedChangesSerializer()

    class Meta:
        model = QuestionChangeSuggestion
        # Not `resolved_by`: the owner of an anonymous quiz must stay hidden from its readers.
        fields = ["base", "changes", "status", "resolved_at"]
        read_only_fields = ["status", "resolved_at"]


class AcceptSuggestionSerializer(serializers.Serializer):
    force = serializers.BooleanField(default=False, help_text="Apply even if the question has changed since")


def _comparable(content):
    """Suggestable fields as plain data, in the order and form of a snapshot."""
    result = {field: content[field] for field in SuggestedContentSerializer.Meta.fields if field in content}
    if "answers" in result:
        result["answers"] = sorted(
            (
                {
                    "id": str(answer["id"]) if answer.get("id") else None,
                    **{field: answer[field] for field in ("order", "text", "is_correct")},
                }
                for answer in result["answers"]
            ),
            key=lambda answer: (answer["order"], answer["id"] or ""),
        )
    return result


def prepare_suggestion(question, base, changes):
    """Model data for a suggestion to change `question`, checked against its current content."""
    if question is None:
        raise serializers.ValidationError({"suggestion": "A suggestion must be attached to a question."})
    snapshot = question_snapshot(question)
    current, base, changes = _comparable(snapshot), _comparable(base), _comparable(changes)
    missing = sorted(changes.keys() - base.keys())
    if missing:
        raise serializers.ValidationError({"suggestion": {"base": f"Missing changed fields: {', '.join(missing)}."}})
    if any(current[field] != value for field, value in base.items()):
        raise serializers.ValidationError(
            {"suggestion": {"base": "The question has changed since it was loaded. Reload it and try again."}}
        )
    changes = {field: value for field, value in changes.items() if value != current[field]}
    if not changes:
        raise serializers.ValidationError({"suggestion": {"changes": "The suggestion does not change anything."}})
    for answer in changes.get("answers", []):
        if answer["id"] is None:
            del answer["id"]
    validate_suggested_changes(question, changes)
    return {"base": snapshot, "changes": changes}


def validate_suggested_changes(question, changes):
    # Like MCP edits, so the text of an older question which breaks the rules can still be fixed.
    if "type" in changes or "answers" in changes:
        validate_question(changes, question)


class CommentSerializer(serializers.ModelSerializer):
    author = PublicUserSerializer(default=serializers.CurrentUserDefault(), read_only=True)
    is_reply = serializers.BooleanField(read_only=True)
    suggestion = QuestionChangeSuggestionSerializer(required=False, allow_null=True)

    class Meta:
        model = Comment
        fields = [
            "id",
            "author",
            "content",
            "parent",
            "quiz",
            "question",
            "suggestion",
            "created_at",
            "updated_at",
            "is_deleted",
            "deleted_at",
            "is_reply",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "is_deleted", "deleted_at", "is_reply"]

    def validate_content(self, value):
        if not value.strip():
            raise serializers.ValidationError("Content cannot be empty")
        return value

    def validate_parent(self, value):
        if value is None:
            return value

        quiz_id = self.initial_data.get("quiz") or (self.instance.quiz_id if self.instance else None)
        if quiz_id and str(value.quiz_id) != str(quiz_id):
            raise serializers.ValidationError("Parent comment does not belong to this quiz")
        if value.is_deleted:
            raise serializers.ValidationError("Cannot reply to a deleted comment")
        # Flatten nesting: replies to a reply attach to the top-level parent.
        if value.parent_id is not None:
            return value.parent
        return value

    def validate_quiz(self, value):
        if self.instance and self.instance.quiz_id != value.id:
            raise serializers.ValidationError("Cannot move a comment to a different quiz")
        return value

    def validate(self, data):
        question = data.get("question")
        quiz = data.get("quiz")

        if question and quiz and str(question.quiz_id) != str(quiz.id):
            raise serializers.ValidationError({"question": "This question does not belong to the selected quiz"})

        if self.instance:
            if "suggestion" in data:
                raise serializers.ValidationError({"suggestion": "Cannot change the suggestion of an existing comment"})
            if "question" in data and question != self.instance.question and hasattr(self.instance, "suggestion"):
                raise serializers.ValidationError({"question": "Cannot move a suggestion to a different question"})

        return data

    @transaction.atomic
    def create(self, validated_data):
        suggestion = validated_data.pop("suggestion", None)
        if suggestion is not None:
            # Here rather than in `validate`, as the errors tell about the question
            # content and the view checks access to the quiz after validating.
            suggestion = prepare_suggestion(validated_data.get("question"), **suggestion)
        comment = super().create(validated_data)
        if suggestion is not None:
            QuestionChangeSuggestion.objects.create(comment=comment, **suggestion)
        return comment

    def to_representation(self, instance):
        data = super().to_representation(instance)

        if instance.is_deleted:
            # Hide the original text but keep author attribution so the
            # thread still shows who posted the (now removed) comment.
            data["content"] = ""
            data["suggestion"] = None

        return data


class QuizVersionSerializer(serializers.ModelSerializer):
    """A version of a quiz's content, without the content."""

    author = PublicUserSerializer(read_only=True)

    class Meta:
        model = QuizVersion
        fields = [
            "version",
            "created_at",
            "updated_at",
            "author",
            "source",
            "restored_from",
            "title",
            "question_count",
            "summary",
        ]
        read_only_fields = fields


class QuizVersionDetailSerializer(QuizVersionSerializer):
    """A version with its content. Uploaded images are resolved to `image`
    URLs; images deleted since have none."""

    content = serializers.SerializerMethodField()

    class Meta(QuizVersionSerializer.Meta):
        fields = [*QuizVersionSerializer.Meta.fields, "content"]
        read_only_fields = fields

    @extend_schema_field(serializers.DictField())
    def get_content(self, obj):
        snapshot = decode_snapshot(obj.snapshot)
        items = [*snapshot["questions"], *(a for q in snapshot["questions"] for a in q["answers"])]
        upload_ids = {item["image_upload"] for item in items if item["image_upload"]}
        request = self.context.get("request")
        urls = {}
        for upload in UploadedImage.objects.filter(id__in=upload_ids):
            url = upload.image.url
            urls[str(upload.id)] = request.build_absolute_uri(url) if request is not None else url
        for item in items:
            item["image"] = urls.get(item["image_upload"]) or item["image_url"] or None
        return snapshot
