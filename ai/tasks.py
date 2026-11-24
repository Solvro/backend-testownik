from django.tasks import task


@task(queue_name="ai", backend="background")
def generate_quiz_task(job_id: str):
    """Generate a quiz for a queued AIQuizGenerationJob; the outcome is stored on the job."""
    from ai.quiz_generator.service import run_quiz_generation_job

    run_quiz_generation_job(job_id)
