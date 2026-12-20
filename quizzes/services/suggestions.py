"""
Accepting and rejecting changes to questions suggested in comments.

A suggestion remembers the question content it was made for. Accepting it
fails with a conflict when the question says something else by then, unless
forced; changes to other questions do not matter.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound

from quizzes.models import Comment, QuestionChangeSuggestion, QuizVersionSource, SuggestionStatus
from quizzes.serializers import QuestionSerializer, validate_suggested_changes
from quizzes.services.history import question_snapshot, track_quiz_change

# Parts of a snapshot which do not change what the question says.
IGNORED_FIELDS = {"order", "is_ai_generated"}


class SuggestionConflict(APIException):
    status_code = status.HTTP_409_CONFLICT

    def __init__(self, detail, code):
        super().__init__({"detail": detail, "code": code})


def _lock_pending(comment: Comment) -> QuestionChangeSuggestion:
    """Call inside a transaction, after locking the quiz if it will change too."""
    suggestion = (
        QuestionChangeSuggestion.objects.select_for_update(of=("self",))
        .select_related("comment__question")
        .filter(comment=comment, comment__is_deleted=False)
        .first()
    )
    if suggestion is None:
        raise NotFound("This comment has no suggestion.")
    if suggestion.status != SuggestionStatus.PENDING:
        raise SuggestionConflict("This suggestion was already accepted or rejected.", "resolved")
    return suggestion


def _resolve(suggestion, new_status, user):
    suggestion.status = new_status
    suggestion.resolved_by = user
    suggestion.resolved_at = timezone.now()
    suggestion.save(update_fields=["status", "resolved_by", "resolved_at"])


def _says_the_same(snapshot, other):
    return {**snapshot, **dict.fromkeys(IGNORED_FIELDS)} == {**other, **dict.fromkeys(IGNORED_FIELDS)}


def accept_suggestion(comment: Comment, *, request, force: bool = False):
    with track_quiz_change(comment.quiz, user=request.user, source=QuizVersionSource.SUGGESTION):
        suggestion = _lock_pending(comment)
        question = suggestion.comment.question
        if not force and not _says_the_same(question_snapshot(question), suggestion.base):
            raise SuggestionConflict("The question has changed since this suggestion was made.", "question_changed")
        validate_suggested_changes(question, suggestion.changes)
        serializer = QuestionSerializer(question, data=suggestion.changes, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _resolve(suggestion, SuggestionStatus.ACCEPTED, request.user)


def reject_suggestion(comment: Comment, *, user):
    with transaction.atomic():
        _resolve(_lock_pending(comment), SuggestionStatus.REJECTED, user)
