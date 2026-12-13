import urllib.parse

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import get_connection
from django.tasks import task
from django.utils.html import escape, linebreaks, strip_tags
from django.utils.text import Truncator

from notifications.models import NotificationType
from notifications.utils import send_notification


@task()
def send_quiz_shared_emails_task(quiz_id: str, user_ids: list[str]):
    Quiz = apps.get_model("quizzes", "Quiz")
    User = get_user_model()

    try:
        quiz = Quiz.objects.get(id=quiz_id)
    except Quiz.DoesNotExist:
        return

    users = User.objects.filter(id__in=user_ids)
    if not users.exists():
        return

    safe_title = strip_tags(quiz.title)
    connection = get_connection(fail_silently=True)

    for user in users:
        safe_first_name = f" {strip_tags(user.first_name)}" if user.first_name else ""
        send_notification(
            user=user,
            title=f"Cześć{safe_first_name}! 👋",
            content=f'Quiz <strong>"{safe_title}"</strong> został Ci udostępniony.',
            notification_type=NotificationType.EMAIL,
            subject=f'Quiz "{safe_title}" został Ci udostępniony',
            cta_url=f"{settings.FRONTEND_URL}/quiz/{quiz.id}",
            cta_text="Rozpocznij quiz",
            cta_description="Powodzenia! 🎓",
            connection=connection,
        )


@task()
def send_comment_emails_task(comment_id: str, user_ids: list[str]):
    Comment = apps.get_model("quizzes", "Comment")
    User = get_user_model()

    comment = Comment.objects.select_related("author", "quiz", "question", "suggestion").filter(id=comment_id).first()
    if comment is None or comment.is_deleted:
        return

    title = "Nowa sugestia zmiany w pytaniu" if hasattr(comment, "suggestion") else "Nowy komentarz w quizie"
    cta_url = f"{settings.FRONTEND_URL}/edit-quiz/{comment.quiz_id}/"
    content = f"Quiz: <strong>{escape(comment.quiz.title)}</strong>"
    if comment.question:
        content += f"<br>Pytanie: <strong>{escape(Truncator(comment.question.text).chars(200))}</strong>"
        cta_url += "?" + urllib.parse.urlencode({"scroll_to": f"question-{comment.question_id}"})
    author = comment.author.full_name if comment.author else "Użytkownik Testownika"
    content += f"<br><br>{escape(author)}:{linebreaks(comment.content, autoescape=True)}"

    connection = get_connection(fail_silently=True)
    for user in User.objects.filter(id__in=user_ids):
        send_notification(
            user=user,
            title=title,
            content=content,
            notification_type=NotificationType.EMAIL,
            subject=f"{title}: {comment.quiz.title}",
            cta_url=cta_url,
            cta_text="Przejdź do edycji",
            connection=connection,
        )
