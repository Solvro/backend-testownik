import random
from dataclasses import dataclass
from datetime import timedelta
from difflib import SequenceMatcher

from django.contrib.postgres.search import TrigramWordSimilarity
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection, transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.lookups import GreaterThanOrEqual
from django.utils import timezone

from quizzes.models import (
    AnswerRecord,
    FolderType,
    Question,
    QuestionType,
    Quiz,
    QuizSession,
    SharedQuiz,
)
from quizzes.permissions import DELETED_QUIZ_MESSAGE, not_guest_owned_q, quiz_is_deleted, user_has_quiz_read_access
from quizzes.services.normalizer import normalize
from quizzes.services.search import search_tokens
from users.account_levels import active_grants_prefetch

PUBLIC_VISIBILITY = 3
SEARCH_RESULTS_LIMIT = 50
FUZZY_POSTGRES_THRESHOLD = 0.5
FUZZY_FALLBACK_THRESHOLD = 0.75
UNSET = object()


class QuizOperationError(ValueError):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class SessionState:
    session: QuizSession
    quiz: Quiz
    created: bool = False


@dataclass(frozen=True)
class AnswerResult:
    record: AnswerRecord
    session: QuizSession
    question: Question
    was_correct: bool
    selected_answers: list


def owned_quizzes_queryset(user):
    return (
        Quiz.objects.filter(folder__owner=user, folder__folder_type=FolderType.REGULAR)
        .select_related("creator")
        .prefetch_related(active_grants_prefetch("creator"))
        .annotate(questions_count=Count("questions"))
        .order_by("-updated_at")
    )


def _contains_all_q(tokens, field, prefix=""):
    condition = Q()
    for token in tokens:
        condition &= Q(**{f"{prefix}{field}__contains": token})
    return condition


def _is_similar_word(token, words):
    return any(SequenceMatcher(None, token, word).ratio() >= FUZZY_FALLBACK_THRESHOLD for word in words)


def _fuzzy_title_q(tokens, prefix=""):
    if connection.vendor == "postgresql":
        condition = Q()
        for token in tokens:
            similarity = TrigramWordSimilarity(token, f"{prefix}search_title")
            condition &= Q(GreaterThanOrEqual(similarity, FUZZY_POSTGRES_THRESHOLD))
        return condition
    matching_ids = [
        quiz_id
        for quiz_id, title in Quiz.objects.values_list("id", "search_title")
        if all(_is_similar_word(token, title.split()) for token in tokens)
    ]
    return Q(**{f"{prefix}id__in": matching_ids})


def _search_q(tokens, prefix=""):
    return (
        _contains_all_q(tokens, "search_title", prefix)
        | _contains_all_q(tokens, "search_description", prefix)
        | _fuzzy_title_q(tokens, prefix)
    )


def _search_rank(tokens, prefix=""):
    phrase = " ".join(tokens)
    title = f"{prefix}search_title"
    return Case(
        When(**{title: phrase}, then=Value(5)),
        When(**{f"{title}__startswith": phrase}, then=Value(4)),
        When(_contains_all_q(tokens, "search_title", prefix), then=Value(3)),
        When(_fuzzy_title_q(tokens, prefix), then=Value(2)),
        default=Value(1),
        output_field=IntegerField(),
    )


def searchable_quizzes_queryset(user, query: str):
    tokens = search_tokens(query)
    if not tokens:
        return Quiz.objects.none()
    base = Quiz.objects.filter(_search_q(tokens)).exclude(folder__folder_type=FolderType.TRASH)
    return (
        base.filter(
            Q(folder__owner=user)
            | (
                not_guest_owned_q()
                & (
                    Q(visibility__gte=PUBLIC_VISIBILITY)
                    | Q(sharedquiz__user=user, visibility__gte=1)
                    | Q(
                        sharedquiz__study_group__in=user.study_groups.all(),
                        visibility__gte=1,
                    )
                )
            )
        )
        .select_related("creator")
        .prefetch_related(active_grants_prefetch("creator"))
        .annotate(questions_count=Count("questions"), search_rank=_search_rank(tokens))
        .order_by("-search_rank", "-created_at")
        .distinct()
    )


def grouped_search_quizzes(user, query: str, *, include_public: bool):
    tokens = search_tokens(query)
    if not tokens:
        return {
            "user_quizzes": [],
            "shared_quizzes": [],
            "group_quizzes": [],
            "public_quizzes": [],
        }

    active_quiz_filter = ~Q(folder__folder_type=FolderType.TRASH)
    active_shared_quiz_filter = ~Q(quiz__folder__folder_type=FolderType.TRASH)
    search_filter = _search_q(tokens)
    shared_search_filter = _search_q(tokens, prefix="quiz__")
    rank = _search_rank(tokens)
    shared_rank = _search_rank(tokens, prefix="quiz__")
    user_quizzes = (
        Quiz.objects.filter(active_quiz_filter, search_filter, creator=user)
        .select_related("creator")
        .annotate(search_rank=rank)
        .order_by("-search_rank", "-created_at")[:SEARCH_RESULTS_LIMIT]
    )
    shared_quizzes = (
        SharedQuiz.objects.filter(
            active_shared_quiz_filter,
            shared_search_filter,
            user=user,
            quiz__visibility__gte=1,
        )
        .select_related("quiz__creator")
        .annotate(search_rank=shared_rank)
        .order_by("-search_rank", "-quiz__created_at")[:SEARCH_RESULTS_LIMIT]
    )
    group_quizzes = (
        SharedQuiz.objects.filter(
            active_shared_quiz_filter,
            shared_search_filter,
            study_group__in=user.study_groups.all(),
            quiz__visibility__gte=1,
        )
        .select_related("quiz__creator")
        .annotate(search_rank=shared_rank)
        .order_by("-search_rank", "-quiz__created_at")[:SEARCH_RESULTS_LIMIT]
    )
    public_quizzes = Quiz.objects.none()
    if include_public:
        public_quizzes = (
            Quiz.objects.filter(
                active_quiz_filter, not_guest_owned_q(), search_filter, visibility__gte=PUBLIC_VISIBILITY
            )
            .select_related("creator")
            .annotate(search_rank=rank)
            .order_by("-search_rank", "-created_at")[:SEARCH_RESULTS_LIMIT]
        )
    return {
        "user_quizzes": user_quizzes,
        "shared_quizzes": [share.quiz for share in shared_quizzes],
        "group_quizzes": [share.quiz for share in group_quizzes],
        "public_quizzes": public_quizzes,
    }


def get_readable_quiz(user, quiz_id, *, queryset=None, prefetch_questions: bool = False):
    queryset = queryset or Quiz.objects.all()
    if prefetch_questions:
        queryset = queryset.prefetch_related("questions__answers")
    try:
        quiz = queryset.get(pk=quiz_id)
    except (Quiz.DoesNotExist, ValueError, TypeError, DjangoValidationError) as exc:
        raise QuizOperationError("Quiz not found.", status_code=404) from exc
    if quiz_is_deleted(quiz):
        raise QuizOperationError(DELETED_QUIZ_MESSAGE, status_code=403)
    if not user_has_quiz_read_access(user, quiz):
        raise QuizOperationError("You do not have access to this quiz.", status_code=403)
    return quiz


def get_editable_quiz(user, quiz_id):
    try:
        quiz = Quiz.objects.get(pk=quiz_id)
    except (Quiz.DoesNotExist, ValueError, TypeError, DjangoValidationError) as exc:
        raise QuizOperationError("Quiz not found.", status_code=404) from exc
    if quiz_is_deleted(quiz):
        raise QuizOperationError(DELETED_QUIZ_MESSAGE, status_code=403)
    if not quiz.can_edit(user):
        raise QuizOperationError("You do not have permission to edit this quiz.", status_code=403)
    return quiz


def get_editable_question(user, question_id):
    try:
        question = Question.objects.select_related("quiz").get(pk=question_id)
    except (Question.DoesNotExist, ValueError, TypeError, DjangoValidationError) as exc:
        raise QuizOperationError("Question not found.", status_code=404) from exc
    if quiz_is_deleted(question.quiz):
        raise QuizOperationError(DELETED_QUIZ_MESSAGE, status_code=403)
    if not question.quiz.can_edit(user):
        raise QuizOperationError("You do not have permission to edit this question.", status_code=403)
    return question


def get_readable_session(user, quiz_id, *, prefetch_quiz: bool = False) -> SessionState:
    quiz = get_readable_quiz(user, quiz_id, prefetch_questions=prefetch_quiz)
    session, created = QuizSession.get_or_create_active(quiz, user)
    return SessionState(session=session, quiz=quiz, created=created)


def reset_readable_session(user, quiz_id) -> SessionState:
    quiz = get_readable_quiz(user, quiz_id)
    with transaction.atomic():
        QuizSession.objects.filter(quiz=quiz, user=user, is_active=True).update(
            is_active=False,
            ended_at=timezone.now(),
        )
        session, created = QuizSession.get_or_create_active(quiz, user)
    return SessionState(session=session, quiz=quiz, created=created)


def get_current_session_question(session):
    if not session.current_question_id:
        return None
    try:
        return Question.objects.prefetch_related("answers").get(pk=session.current_question_id)
    except Question.DoesNotExist:
        return None


def get_or_choose_session_question(session, quiz):
    question = get_current_session_question(session)
    if question is not None:
        return question

    question = quiz.questions.order_by("?").first()
    if question is None:
        raise QuizOperationError("This quiz has no questions.", status_code=404)
    session.current_question = question
    session.save(update_fields=["current_question"])
    return question


def recently_studied_quiz_ids(user, *, days: int = 90):
    return list(
        QuizSession.objects.filter(
            user=user,
            updated_at__gte=timezone.now() - timedelta(days=days),
        )
        .values_list("quiz_id", flat=True)
        .distinct()
    )


def get_random_recent_question(user, *, days: int = 90):
    recent_quiz_ids = recently_studied_quiz_ids(user, days=days)
    if not recent_quiz_ids:
        raise QuizOperationError("No recent quizzes found.", status_code=404)

    questions = Question.objects.filter(quiz_id__in=recent_quiz_ids).exclude(quiz__folder__folder_type=FolderType.TRASH)
    total_questions = questions.count()
    if total_questions == 0:
        raise QuizOperationError("No questions found in recent quizzes.", status_code=404)

    random_offset = random.randint(0, total_questions - 1)
    return questions.select_related("quiz").prefetch_related("answers").order_by("id")[random_offset]


CHOICE_TYPES = (QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE, QuestionType.TRUE_FALSE)


def _resolve_answer_correctness(question, selected_answers):
    if question.type in CHOICE_TYPES:
        answers = list(question.answers.all())
        selected_ids = set(str(answer) for answer in selected_answers)
        valid_answer_ids = set(str(answer.id) for answer in answers)
        if not selected_ids.issubset(valid_answer_ids):
            raise QuizOperationError("One or more selected answers do not belong to this question", status_code=400)
        correct_answer_ids = set(str(answer.id) for answer in answers if answer.is_correct)
        return correct_answer_ids == selected_ids, list(selected_ids)

    if question.type == QuestionType.OPEN:
        if not selected_answers:
            return False, []
        if len(selected_answers) > 1:
            raise QuizOperationError("Invalid list size for this question type", status_code=400)
        input_text = selected_answers[0]
        if not isinstance(input_text, str):
            raise QuizOperationError("Invalid data type", status_code=400)
        accepted = [normalize(answer.text) for answer in question.answers.all() if answer.is_correct]
        if not accepted:
            raise QuizOperationError("Question has no correct answer", status_code=500)
        return normalize(input_text) in accepted, selected_answers

    raise QuizOperationError("Unsupported question type", status_code=400)


def record_quiz_answer(
    user,
    quiz_id,
    question_id,
    selected_answers,
    *,
    study_time=None,
    next_question_id=UNSET,
    choose_random_next: bool = False,
) -> AnswerResult:
    state = get_readable_session(user, quiz_id)
    quiz = state.quiz
    session = state.session

    try:
        question = Question.objects.prefetch_related("answers").get(id=question_id, quiz=quiz)
    except (Question.DoesNotExist, ValueError, TypeError, DjangoValidationError) as exc:
        raise QuizOperationError("Question not found in this quiz", status_code=404) from exc

    was_correct, recorded_answers = _resolve_answer_correctness(question, selected_answers)
    record = AnswerRecord.objects.create(
        session=session,
        question=question,
        selected_answers=list(recorded_answers),
        was_correct=was_correct,
    )

    update_fields = ["updated_at"]
    if study_time is not None:
        try:
            session.study_time = timedelta(seconds=float(study_time))
        except (TypeError, ValueError) as exc:
            raise QuizOperationError("study_time must be a numeric value", status_code=400) from exc
        update_fields.append("study_time")

    if next_question_id is not UNSET:
        if next_question_id is not None:
            try:
                exists = Question.objects.filter(id=next_question_id, quiz=quiz).exists()
            except (ValueError, TypeError, DjangoValidationError) as exc:
                raise QuizOperationError(
                    "next_question must be a valid question in this quiz", status_code=400
                ) from exc
            if not exists:
                raise QuizOperationError("next_question must be a valid question in this quiz", status_code=400)
        session.current_question_id = next_question_id
        update_fields.append("current_question_id")
    elif choose_random_next:
        next_question = quiz.questions.order_by("?").first()
        if next_question:
            session.current_question = next_question
            update_fields.append("current_question")

    session.save(update_fields=update_fields)
    return AnswerResult(
        record=record,
        session=session,
        question=question,
        was_correct=was_correct,
        selected_answers=list(recorded_answers),
    )
