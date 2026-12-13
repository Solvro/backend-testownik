from typing import Literal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework.exceptions import ValidationError

from quizzes.models import (
    Question,
    QuestionType,
    Quiz,
    QuizSession,
    QuizVersionSource,
)
from quizzes.serializers import (
    BulkCreateQuestionsSerializer,
    FolderSerializer,
    QuestionSerializer,
    QuizMetaDataSerializer,
    QuizSerializer,
    QuizSessionSerializer,
    QuizStatsSerializer,
)
from quizzes.services.history import record_created, track_quiz_change
from quizzes.services.operations import (
    QuizOperationError,
    folder_quizzes_queryset,
    get_current_session_question,
    get_editable_question,
    get_editable_quiz,
    get_or_choose_session_question,
    get_readable_folder,
    get_readable_quiz,
    get_readable_session,
    move_quiz_to_folder,
    owned_folders_queryset,
    owned_quizzes_queryset,
    record_quiz_answer,
    reset_readable_session,
    searchable_quizzes_queryset,
)
from quizzes.services.question_validation import validate_question, validate_unique_ids
from quizzes.services.stats import get_quiz_stats
from testownik_core.mcp_auth import require_scope as _require_scope
from testownik_core.mcp_tools import AnnotatedMCPToolset, tool_annotations


class _QuestionError(ValueError):
    """Raised when a question payload is invalid. Message is returned to the agent."""


def _serializer_context(request):
    return {"request": request}


def _plain_data(value):
    if isinstance(value, dict):
        return {key: _plain_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain_data(item) for item in value]
    if isinstance(value, tuple):
        return [_plain_data(item) for item in value]
    return str(value) if value.__class__.__name__ == "ErrorDetail" else value


def _validation_error(errors):
    return {"error": _plain_data(errors)}


def _model_validation_error(exc):
    return _validation_error(getattr(exc, "message_dict", getattr(exc, "messages", str(exc))))


def _operation_error(exc):
    return {"error": exc.message}


def _question_data(question, request):
    return dict(QuestionSerializer(question, context=_serializer_context(request)).data)


def _quiz_meta_data(quiz, request):
    data = dict(QuizMetaDataSerializer(quiz, context=_serializer_context(request)).data)
    data["question_count"] = getattr(quiz, "questions_count", quiz.questions.count())
    return data


def _mcp_quiz_meta_data(quiz, request):
    data = _quiz_meta_data(quiz, request)
    data.pop("visibility", None)
    return data


def _quiz_data(quiz, request):
    return dict(QuizSerializer(quiz, context=_serializer_context(request)).data)


def _normalize_answers(answers):
    if not isinstance(answers, list):
        raise _QuestionError("answers must be a list of objects.")
    if any(not isinstance(answer, dict) for answer in answers):
        raise _QuestionError("Each answer must be an object with text and is_correct.")

    normalized = []
    for index, answer in enumerate(answers):
        if "is_correct" not in answer:
            raise _QuestionError(f"answers[{index}] is missing is_correct.")
        normalized_answer = dict(answer)
        normalized_answer.setdefault("order", index + 1)
        normalized_answer["is_correct"] = bool(normalized_answer["is_correct"])
        normalized.append(normalized_answer)

    return normalized


def _validate_type(data, question=None):
    """Checks the final answers against the question type, as the API will once it validates them too."""
    try:
        validate_question(data, question)
    except ValidationError as exc:
        messages = [str(message) for messages in exc.detail.values() for message in messages]
        raise _QuestionError(" ".join(messages)) from exc


def _correct_answer_count(answers):
    return sum(1 for answer in answers if (answer["is_correct"] if isinstance(answer, dict) else answer.is_correct))


def _normalize_question_spec(spec):
    if not isinstance(spec, dict):
        raise _QuestionError("Each question must be an object.")

    answers = _normalize_answers(spec.get("answers") or [])
    data = {
        "text": spec.get("text", ""),
        "type": spec.get("type")
        if spec.get("type") is not None
        else (QuestionType.SINGLE_CHOICE if _correct_answer_count(answers) == 1 else QuestionType.MULTIPLE_CHOICE),
        "explanation": spec.get("explanation", "") or "",
        "is_ai_generated": True,
        "answers": answers,
    }

    for optional_field in ("image_url", "image_upload", "is_markdown_enabled", "open_matching"):
        if optional_field in spec:
            data[optional_field] = spec[optional_field]
    _validate_type(data)
    return data


def _normalize_question_update(question, *, text=None, explanation=None, answers=None, type=None, open_matching=None):
    data = {}
    for field, value in (
        ("text", text),
        ("explanation", explanation),
        ("type", type),
        ("open_matching", open_matching),
    ):
        if value is not None:
            data[field] = value
    if answers is not None:
        data["answers"] = _normalize_answers(answers)
    if "type" in data or "answers" in data:
        _validate_type(data, question)
    return data


def _normalize_question_range(from_index=None, to_index=None):
    if from_index is None and to_index is None:
        return None

    if from_index is not None and type(from_index) is not int:
        raise _QuestionError("from_index must be an integer.")
    if to_index is not None and type(to_index) is not int:
        raise _QuestionError("to_index must be an integer.")
    if from_index is not None and from_index < 1:
        raise _QuestionError("from_index must be greater than or equal to 1.")
    if to_index is not None and to_index < 1:
        raise _QuestionError("to_index must be greater than or equal to 1.")
    if from_index is not None and to_index is not None and from_index > to_index:
        raise _QuestionError("from_index must be less than or equal to to_index.")

    start = from_index - 1 if from_index is not None else None
    stop = to_index if to_index is not None else None
    return slice(start, stop)


def _create_questions(quiz, questions, request):
    serializer = BulkCreateQuestionsSerializer(
        data={"quiz": str(quiz.id), "questions": _normalize_indexed_question_specs(questions)},
        context=_serializer_context(request),
    )
    serializer.is_valid(raise_exception=True)
    return serializer.save()


def _create_single_question(quiz, spec, request):
    return _create_questions(quiz, [spec], request)[0]


def _format_question_error(prefix, exc):
    message = str(exc)
    return f"{prefix}: {message}" if prefix else message


def _normalize_indexed_question_specs(questions):
    if all(isinstance(spec, dict) for spec in questions or []):
        validate_unique_ids(questions or [])
    normalized = []
    for index, spec in enumerate(questions or []):
        try:
            normalized.append(_normalize_question_spec(spec))
        except _QuestionError as exc:
            raise _QuestionError(_format_question_error(f"questions[{index}]", exc)) from exc
    return normalized


class QuizTools(AnnotatedMCPToolset):
    @tool_annotations(title="List my quizzes", read_only=True, destructive=False, idempotent=True)
    def list_my_quizzes(self) -> list[dict]:
        """List all quizzes owned by the current user. Returns quiz id, title,
        description, and question count."""
        _require_scope(self.request, "quizzes:read")
        quizzes = owned_quizzes_queryset(self.request.user)
        return [_mcp_quiz_meta_data(q, self.request) for q in quizzes]

    @tool_annotations(title="Search quizzes", read_only=True, destructive=False, idempotent=True)
    def search_quizzes(self, query: str) -> list[dict]:
        """Search accessible quizzes by title. Returns matching quizzes the
        current user can read."""
        _require_scope(self.request, "quizzes:read")
        accessible = searchable_quizzes_queryset(self.request.user, query)[:25]
        return [_quiz_meta_data(q, self.request) for q in accessible]

    @tool_annotations(title="Get quiz", read_only=True, destructive=False, idempotent=True)
    def get_quiz(self, quiz_id: str) -> dict:
        """Get full quiz details including all questions and answers."""
        _require_scope(self.request, "quizzes:read")
        try:
            quiz = get_readable_quiz(self.request.user, quiz_id, prefetch_questions=True)
        except QuizOperationError as exc:
            return _operation_error(exc)
        return _quiz_data(quiz, self.request)

    @tool_annotations(title="Get quiz questions", read_only=True, destructive=False, idempotent=True)
    def get_quiz_questions(
        self,
        quiz_id: str,
        from_index: int | None = None,
        to_index: int | None = None,
    ) -> dict:
        """List questions in a quiz with their answers.

        Optional `from_index` and `to_index` are 1-based inclusive question
        positions. Omit both to return all questions.
        """
        _require_scope(self.request, "quizzes:read")
        try:
            question_range = _normalize_question_range(from_index, to_index)
        except _QuestionError as exc:
            return {"error": str(exc)}
        try:
            quiz = get_readable_quiz(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        questions = (
            Question.objects.filter(quiz=quiz)
            .select_related("image_upload")
            .prefetch_related("answers__image_upload")
            .order_by("order")
        )
        if question_range is not None:
            questions = questions[question_range]
        return {"questions": [_question_data(q, self.request) for q in questions.iterator(chunk_size=500)]}

    @tool_annotations(title="Create quiz", read_only=False, destructive=False, idempotent=False)
    def create_quiz(
        self,
        title: str,
        description: str = "",
        questions: list[dict] | None = None,
    ) -> dict:
        """Create a new quiz, optionally with its questions in a single call.

        `questions` (optional): a list of question objects. Each object accepts:
          - text (str): the question prompt
          - answers (list): at least one {text, is_correct} object. Each answer
            is marked correct or incorrect with is_correct.
          - type: single_choice, multiple_choice, true_false, or open. If omitted,
            single_choice is used for exactly one correct answer, otherwise multiple_choice.
          - open_matching: exact (default) or similar
          - explanation (str): optional

        The quiz and all its questions are flagged is_ai_generated=true so the UI
        can label them. Prefer passing questions here over many add_question calls.
        If any question is invalid, nothing is created and an error pointing to the
        offending index is returned.
        """
        _require_scope(self.request, "quizzes:write")
        if not (title or "").strip():
            return {"error": "title is required."}
        user = self.request.user
        try:
            normalized_questions = _normalize_indexed_question_specs(questions or [])
            with transaction.atomic():
                quiz = Quiz(
                    title=title,
                    description=description,
                    creator=user,
                    folder=user.root_folder,
                    is_ai_generated=True,
                )
                quiz.full_clean()
                quiz.save()
                if normalized_questions:
                    serializer = BulkCreateQuestionsSerializer(
                        data={"quiz": str(quiz.id), "questions": normalized_questions},
                        context=_serializer_context(self.request),
                    )
                    serializer.is_valid(raise_exception=True)
                    serializer.save()
                record_created(quiz, user=user, source=QuizVersionSource.MCP)
                created = len(normalized_questions)
        except _QuestionError as exc:
            return {"error": str(exc)}
        except DjangoValidationError as exc:
            return _model_validation_error(exc)
        except ValidationError as exc:
            return _validation_error(exc.detail)
        return {
            "id": str(quiz.id),
            "title": quiz.title,
            "questions_created": created,
            "status": "created",
        }

    @tool_annotations(title="Add question", read_only=False, destructive=False, idempotent=False)
    def add_question(
        self,
        quiz_id: str,
        text: str,
        answers: list[dict] | None = None,
        type: Literal["single_choice", "multiple_choice", "true_false", "open"] | None = None,
        open_matching: Literal["exact", "similar"] | None = None,
        explanation: str = "",
    ) -> dict:
        """Add a single question to an existing quiz. Marked is_ai_generated=true.

        Pass `answers` as at least one {text, is_correct} object. Each answer is
        marked correct with is_correct. Optional type is single_choice, multiple_choice,
        true_false, or open; it defaults to single_choice for exactly one correct answer,
        otherwise multiple_choice. true_false requires two ordered labels and one correct
        answer. Open answers must all be correct, without images.

        To add many questions at once, use add_questions instead."""
        _require_scope(self.request, "quizzes:write")
        try:
            quiz = get_editable_quiz(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        spec = {
            "text": text,
            "answers": answers,
            "type": type,
            **({"open_matching": open_matching} if open_matching is not None else {}),
            "explanation": explanation,
        }
        try:
            with track_quiz_change(quiz, user=self.request.user, source=QuizVersionSource.MCP):
                question = _create_single_question(quiz, spec, self.request)
        except _QuestionError as exc:
            return {"error": str(exc)}
        except ValidationError as exc:
            return _validation_error(exc.detail)
        return {"id": str(question.id), "status": "created"}

    @tool_annotations(title="Add questions", read_only=False, destructive=False, idempotent=False)
    def add_questions(self, quiz_id: str, questions: list[dict]) -> dict:
        """Batch-add multiple questions to a quiz in one call. Marked
        is_ai_generated=true.

        `questions`: a list of question objects with the same shape as
        add_question (text, answers, type, open_matching, explanation). This is the
        preferred way to add more than one question — it is atomic, so if
        any question is invalid nothing is saved and the error names the
        offending index."""
        _require_scope(self.request, "quizzes:write")
        try:
            quiz = get_editable_quiz(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)
        if not questions:
            return {"error": "Provide at least one question."}

        try:
            with track_quiz_change(quiz, user=self.request.user, source=QuizVersionSource.MCP):
                created_questions = _create_questions(quiz, questions, self.request)
        except _QuestionError as exc:
            return {"error": str(exc)}
        except ValidationError as exc:
            return _validation_error(exc.detail)
        created_ids = [str(question.id) for question in created_questions]
        return {"status": "created", "created_count": len(created_ids), "question_ids": created_ids}

    @tool_annotations(title="Edit question", read_only=False, destructive=True, idempotent=False)
    def edit_question(
        self,
        question_id: str,
        text: str | None = None,
        explanation: str | None = None,
        answers: list[dict] | None = None,
        type: Literal["single_choice", "multiple_choice", "true_false", "open"] | None = None,
        open_matching: Literal["exact", "similar"] | None = None,
    ) -> dict:
        """Update a question's type, settings, text, explanation, or answers.

        Only provided fields are changed. Passing `answers` replaces all existing
        answers. Each answer must be a {text, is_correct} object.
        The current type is kept unless type is provided (single_choice,
        multiple_choice, true_false, or open)."""
        _require_scope(self.request, "quizzes:write")
        try:
            question = get_editable_question(self.request.user, question_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        try:
            data = _normalize_question_update(
                question,
                text=text,
                explanation=explanation,
                answers=answers,
                type=type,
                open_matching=open_matching,
            )
        except _QuestionError as exc:
            return {"error": str(exc)}
        if not data:
            return {"id": str(question.id), "status": "updated"}

        serializer = QuestionSerializer(
            question,
            data=data,
            partial=True,
            context=_serializer_context(self.request),
        )
        try:
            serializer.is_valid(raise_exception=True)
            with track_quiz_change(question.quiz, user=self.request.user, source=QuizVersionSource.MCP):
                serializer.save()
        except ValidationError as exc:
            return _validation_error(exc.detail)
        return {"id": str(question.id), "status": "updated"}

    @tool_annotations(title="Edit questions", read_only=False, destructive=True, idempotent=False)
    def edit_questions(self, updates: list[dict]) -> dict:
        """Batch-edit questions in one atomic call.

        Each update object must include question_id and may include text,
        explanation, answers, type, or open_matching. Passing `answers`
        replaces all existing answers for that question. Each answer must be a
        {text, is_correct} object. Omitted type keeps the current type.
        """
        _require_scope(self.request, "quizzes:write")
        if not updates:
            return {"error": "Provide at least one question update."}
        if any(not isinstance(update, dict) for update in updates):
            return {"error": "Each update must be an object."}

        serializers = []
        try:
            validate_unique_ids(updates, field="question_id")
            with transaction.atomic():
                for index, update in enumerate(updates):
                    question_id = update.get("question_id")
                    if not question_id:
                        return {"error": f"updates[{index}]: question_id is required."}

                    try:
                        question = get_editable_question(self.request.user, question_id)
                    except QuizOperationError as exc:
                        return {"error": f"updates[{index}]: {exc.message}"}

                    try:
                        data = _normalize_question_update(
                            question,
                            text=update.get("text"),
                            explanation=update.get("explanation"),
                            answers=update.get("answers"),
                            type=update.get("type"),
                            open_matching=update.get("open_matching"),
                        )
                    except _QuestionError as exc:
                        return {"error": f"updates[{index}]: {exc}"}

                    if not data:
                        serializers.append((question, None))
                        continue

                    serializer = QuestionSerializer(
                        question,
                        data=data,
                        partial=True,
                        context=_serializer_context(self.request),
                    )
                    try:
                        serializer.is_valid(raise_exception=True)
                    except ValidationError as exc:
                        return {"error": {f"updates[{index}]": _plain_data(exc.detail)}}
                    serializers.append((question, serializer))

                # One version per quiz for the whole batch.
                by_quiz = {}
                for question, serializer in serializers:
                    by_quiz.setdefault(question.quiz_id, (question.quiz, []))[1].append(serializer)
                for quiz, quiz_serializers in by_quiz.values():
                    with track_quiz_change(quiz, user=self.request.user, source=QuizVersionSource.MCP):
                        for serializer in quiz_serializers:
                            if serializer is not None:
                                serializer.save()
                updated_ids = [str(question.id) for question, _ in serializers]
        except ValidationError as exc:
            return _validation_error(exc.detail)

        return {"status": "updated", "updated_count": len(updated_ids), "question_ids": updated_ids}

    @tool_annotations(title="Delete question", read_only=False, destructive=True, idempotent=True)
    def delete_question(self, question_id: str) -> dict:
        """Remove a question from a quiz."""
        _require_scope(self.request, "quizzes:write")
        try:
            question = get_editable_question(self.request.user, question_id)
        except QuizOperationError as exc:
            return _operation_error(exc)
        with track_quiz_change(question.quiz, user=self.request.user, source=QuizVersionSource.MCP):
            question.delete()
        return {"status": "deleted"}


class StudyTools(AnnotatedMCPToolset):
    @tool_annotations(title="Get quiz session", read_only=True, destructive=False, idempotent=False)
    def get_quiz_session(self, quiz_id: str) -> dict:
        """Get or create an active study session for a quiz. Returns session
        state, progress counts, and the current question."""
        _require_scope(self.request, "study:read")
        try:
            state = get_readable_session(self.request.user, quiz_id, prefetch_quiz=True)
        except QuizOperationError as exc:
            return _operation_error(exc)
        session = state.session
        quiz = state.quiz
        current_q = get_current_session_question(session)
        return {
            "session_id": str(session.id),
            "quiz_id": str(quiz.id),
            "quiz_title": quiz.title,
            "is_new": state.created,
            "correct_count": session.correct_count,
            "wrong_count": session.wrong_count,
            "total_questions": quiz.questions.count(),
            "study_time_seconds": session.study_time.total_seconds(),
            "current_question": _question_data(current_q, self.request) if current_q else None,
        }

    @tool_annotations(title="Reset quiz session", read_only=False, destructive=True, idempotent=False)
    def reset_quiz_session(self, quiz_id: str) -> dict:
        """Archive the current session and start a fresh one."""
        _require_scope(self.request, "study:write")
        try:
            state = reset_readable_session(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)
        return {
            "session_id": str(state.session.id),
            "status": "reset",
            "total_questions": state.quiz.questions.count(),
        }

    @tool_annotations(title="Get next question", read_only=True, destructive=False, idempotent=False)
    def get_next_question(self, quiz_id: str) -> dict:
        """Get the next question to study based on the session's current state."""
        _require_scope(self.request, "study:read")
        try:
            state = get_readable_session(self.request.user, quiz_id, prefetch_quiz=True)
            question = get_or_choose_session_question(state.session, state.quiz)
        except QuizOperationError as exc:
            return _operation_error(exc)
        return _question_data(question, self.request)

    @tool_annotations(title="Submit answer", read_only=False, destructive=False, idempotent=False)
    def submit_answer(
        self,
        quiz_id: str,
        question_id: str,
        selected_answers: list,
    ) -> dict:
        """Submit an answer for a question in the current study session.
        Pass answer UUIDs for choice types (including true_false), one text string
        for open questions, or [] to skip.
        Returns whether the answer was correct and the updated session state."""
        _require_scope(self.request, "study:write")
        try:
            result = record_quiz_answer(
                self.request.user,
                quiz_id,
                question_id,
                selected_answers,
                choose_random_next=True,
            )
        except QuizOperationError as exc:
            return _operation_error(exc)

        correct_answers = [
            {"id": str(answer.id), "text": answer.text} for answer in result.question.answers.all() if answer.is_correct
        ]

        return {
            "was_correct": result.was_correct,
            "correct_answers": correct_answers,
            "correct_count": result.session.correct_count,
            "wrong_count": result.session.wrong_count,
            "next_question_id": str(result.session.current_question_id) if result.session.current_question_id else None,
        }

    @tool_annotations(title="Get quiz progress", read_only=True, destructive=False, idempotent=True)
    def get_quiz_progress(self, quiz_id: str) -> dict:
        """Get the current user's study progress and session history for a quiz.

        Does not create or reset a study session.
        Returns quiz_id, quiz_title, total_questions, has_active_session, active_session or null if none,
        summary counts (correct_count, wrong_count, study_time_seconds), and up to 20 recent sessions.
        Users with no study history receive zeroed counts and empty session lists.
        """
        _require_scope(self.request, "study:read")
        try:
            quiz = get_readable_quiz(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        sessions_qs = (
            QuizSession.objects.filter(quiz=quiz, user=self.request.user)
            .prefetch_related("answers")
            .order_by("-started_at")
        )
        active_session = sessions_qs.filter(is_active=True).first()
        recent_sessions = list(sessions_qs[:25])
        return {
            "quiz_id": str(quiz.id),
            "quiz_title": quiz.title,
            "total_questions": quiz.questions.count(),
            "has_active_session": active_session is not None,
            "active_session": dict(QuizSessionSerializer(active_session).data) if active_session else None,
            "correct_count": active_session.correct_count if active_session else 0,
            "wrong_count": active_session.wrong_count if active_session else 0,
            "study_time_seconds": int(active_session.study_time.total_seconds()) if active_session else 0,
            "sessions": [dict(s) for s in QuizSessionSerializer(recent_sessions, many=True).data],
        }

    @tool_annotations(title="Get quiz statistics", read_only=True, destructive=False, idempotent=True)
    def get_quiz_statistics(self, quiz_id: str, scope="me", include_per_question: bool = False) -> dict:
        """Get aggregated statistics for a readable quiz.

        scope defaults to "me" (current user's sessions only). Passing "all"
        aggregates across all users and is restricted to quiz editors.
        Set include_per_question=True to include per-question breakdown.
        Users with no study history receive zeroed counts without creating a session.
        """
        _require_scope(self.request, "study:read")
        try:
            quiz = get_readable_quiz(self.request.user, quiz_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        if scope not in ("me", "all"):
            return {"error": "Invalid scope. Allowed values are: me, all"}
        if type(include_per_question) is not bool:
            return {"error": "include_per_question must be a boolean"}

        if scope == "all":
            if not quiz.can_edit(self.request.user):
                return {"error": "You do not have permission to view global statistics for this quiz."}
            stats_user = None
        else:
            stats_user = self.request.user

        stats_data = get_quiz_stats(quiz, stats_user, include_per_question=include_per_question)
        return dict(QuizStatsSerializer(instance=stats_data).data)


class FolderTools(AnnotatedMCPToolset):
    _MAX_PAGINATION_LIMIT = 100

    def _validate_pagination(self, limit, offset) -> dict | None:
        if type(limit) is not int or limit < 1 or limit > self._MAX_PAGINATION_LIMIT:
            return {"error": f"limit must be an integer between 1 and {self._MAX_PAGINATION_LIMIT}"}
        if type(offset) is not int or offset < 0:
            return {"error": "offset must be a non-negative integer"}
        return None

    @tool_annotations(title="List user folders", read_only=True, destructive=False, idempotent=True)
    def list_folders(self, limit: int = 50, offset: int = 0) -> dict:
        """List folders owned by the current user with hierarchy metadata
        Returns paginated folders, total, limit and offset
        Returns an empty list if the user has no folders
        """
        _require_scope(self.request, "quizzes:read")

        if (error := self._validate_pagination(limit, offset)) is not None:
            return error

        qs = owned_folders_queryset(self.request.user)
        total_folder_count = qs.count()
        qs = qs[offset : offset + limit]
        serializer = FolderSerializer(instance=qs, many=True, context=_serializer_context(self.request))
        folders = [dict(item) for item in serializer.data]

        return {
            "folders": folders,
            "total": total_folder_count,
            "limit": limit,
            "offset": offset,
        }

    @tool_annotations(title="Get folder quizzes", read_only=True, destructive=False, idempotent=True)
    def get_folder_quizzes(self, folder_id: str, limit: int = 50, offset: int = 0) -> dict:
        """List quizzes inside a folder accessible to the current user
        Returns folder_id, paginated quizzes, total, limit and offset
        Returns an empty list when the folder has no quizzes, or an
        error if the folder does not exist or access is denied.
        """
        _require_scope(self.request, "quizzes:read")

        if (error := self._validate_pagination(limit, offset)) is not None:
            return error

        try:
            folder = get_readable_folder(self.request.user, folder_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        qs = folder_quizzes_queryset(folder)
        total_quiz_count = qs.count()
        qs = qs[offset : offset + limit]
        quizzes = [_quiz_meta_data(quiz, self.request) for quiz in qs]

        return {
            "folder_id": str(folder.id),
            "quizzes": quizzes,
            "total": total_quiz_count,
            "limit": limit,
            "offset": offset,
        }

    @tool_annotations(title="Add quiz to folder", read_only=False, destructive=False, idempotent=True)
    def add_quiz_to_folder(self, quiz_id: str, folder_id: str) -> dict:
        """Move an owned quiz into a target folder you own.
        Moves the quiz instead of copying or creating a duplicate library entry.
        Repeating the call with the same quiz_id and folder_id is idempotent.
        Returns quiz_id, folder_id, and status, or an error if not found or denied.
        """
        _require_scope(self.request, "quizzes:write")
        try:
            quiz, destination_folder = move_quiz_to_folder(self.request.user, quiz_id, folder_id)
        except QuizOperationError as exc:
            return _operation_error(exc)

        return {"quiz_id": str(quiz.id), "folder_id": str(destination_folder.id), "status": "moved"}
