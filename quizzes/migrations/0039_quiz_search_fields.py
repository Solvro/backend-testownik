import re
import unicodedata

from django.db import migrations, models

_SPECIAL_LETTERS = str.maketrans({"Ł": "L", "ł": "l"})


def _normalize(text):
    if not text:
        return ""
    text = text.translate(_SPECIAL_LETTERS)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[\W_]+", " ", text)
    return text.strip()


def fill_search_fields(apps, schema_editor):
    Quiz = apps.get_model("quizzes", "Quiz")
    db = schema_editor.connection.alias
    batch = []
    for quiz in Quiz.objects.using(db).only("id", "title", "description").iterator(chunk_size=1000):
        quiz.search_title = _normalize(quiz.title)
        quiz.search_description = _normalize(quiz.description)
        batch.append(quiz)
        if len(batch) >= 1000:
            Quiz.objects.using(db).bulk_update(batch, ["search_title", "search_description"])
            batch = []
    if batch:
        Quiz.objects.using(db).bulk_update(batch, ["search_title", "search_description"])


class Migration(migrations.Migration):
    dependencies = [
        ("quizzes", "0038_keep_ratings_after_account_deletion"),
    ]

    operations = [
        migrations.AddField(
            model_name="quiz",
            name="search_description",
            field=models.TextField(blank=True, default="", editable=False),
        ),
        migrations.AddField(
            model_name="quiz",
            name="search_title",
            field=models.TextField(blank=True, default="", editable=False),
        ),
        migrations.RunPython(fill_search_fields, migrations.RunPython.noop),
    ]
