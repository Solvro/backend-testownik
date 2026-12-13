import json
import zlib

from django.db import migrations, transaction
from django.db.models import Count, Q

VERSION_BATCH_SIZE = 200


def convert_questions(Question, db):
    """Single choice needs exactly one correct answer; multiple choice may have none or several."""
    invalid = (
        Question.objects.using(db)
        .filter(type="single_choice")
        .annotate(
            answer_count=Count("answers"),
            correct_count=Count("answers", filter=Q(answers__is_correct=True)),
        )
        .filter(answer_count__gt=0)
        .exclude(correct_count=1)
        .order_by()
    )
    Question.objects.using(db).filter(pk__in=invalid.values("pk")).update(type="multiple_choice")


def convert_snapshot(snapshot):
    """Converts the questions of a snapshot in place; tells whether any changed."""
    changed = False
    for question in snapshot["questions"]:
        answers = question["answers"]
        if question["type"] == "single_choice" and answers and sum(a["is_correct"] for a in answers) != 1:
            question["type"] = "multiple_choice"
            changed = True
    return changed


def convert_versions(Version, db):
    last = None
    while True:
        # One transaction per batch; the lock keeps a save merged into a version meanwhile.
        with transaction.atomic(using=db):
            page = Version.objects.using(db).select_for_update().order_by("pk")
            if last is not None:
                page = page.filter(pk__gt=last)
            page = list(page.only("pk", "snapshot")[:VERSION_BATCH_SIZE])
            if not page:
                return
            last = page[-1].pk
            converted = []
            for version in page:
                snapshot = json.loads(zlib.decompress(bytes(version.snapshot)))
                if convert_snapshot(snapshot):
                    version.snapshot = zlib.compress(
                        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()
                    )
                    converted.append(version)
            Version.objects.using(db).bulk_update(converted, ["snapshot"])


def forwards(apps, schema_editor):
    db = schema_editor.connection.alias
    convert_questions(apps.get_model("quizzes", "Question"), db)
    convert_versions(apps.get_model("quizzes", "QuizVersion"), db)


class Migration(migrations.Migration):
    # Safe to run again after an interruption: converted questions no longer match.
    atomic = False
    dependencies = [("quizzes", "0038_keep_ratings_after_account_deletion")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
