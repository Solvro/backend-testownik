from django.db.models import Q

from quizzes.models import Comment, Quiz
from quizzes.permissions import user_has_quiz_read_access
from quizzes.tasks import send_comment_emails_task, send_quiz_shared_emails_task
from users.models import StudyGroup, User, UserSettings


def should_send_notification(user: User) -> bool:
    if not user.email:
        return False
    user_settings, _ = UserSettings.objects.get_or_create(user=user)
    return user_settings.notify_quiz_shared


def notify_quiz_shared_to_users(quiz: Quiz, user: User):
    if not should_send_notification(user):
        return
    send_quiz_shared_emails_task.enqueue(str(quiz.id), [str(user.id)])


def notify_quiz_shared_to_groups(quiz: Quiz, group: StudyGroup):
    user_ids = [str(user.id) for user in group.members.all() if should_send_notification(user)]
    if user_ids:
        send_quiz_shared_emails_task.enqueue(str(quiz.id), user_ids)


def get_comment_recipients(comment: Comment) -> list[User]:
    """Everyone else who can edit the quiz and did not turn these emails off."""
    quiz = comment.quiz
    editors = (
        User.objects.filter(
            Q(id=quiz.folder.owner_id)
            | Q(shared_folders__folder=quiz.folder_id, shared_folders__allow_edit=True)
            | Q(study_groups__shared_folders__folder=quiz.folder_id, study_groups__shared_folders__allow_edit=True)
            | Q(shared_quizzes__quiz=quiz, shared_quizzes__allow_edit=True)
            | Q(study_groups__shared_quizzes__quiz=quiz, study_groups__shared_quizzes__allow_edit=True)
        )
        .exclude(id=comment.author_id)
        .filter(email__gt="")
        .exclude(settings__notify_bug_reported=False)
        .distinct()
    )
    # Editors of a shared folder cannot open the private quizzes in it.
    return [user for user in editors if user_has_quiz_read_access(user, quiz)]


def notify_comment_created(comment: Comment):
    user_ids = [str(user.id) for user in get_comment_recipients(comment)]
    if user_ids:
        send_comment_emails_task.enqueue(str(comment.id), user_ids)
