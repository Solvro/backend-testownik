class QuizGenerationError(Exception):
    status_code = 500

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class QuizGenerationInputError(QuizGenerationError):
    status_code = 400


class QuizGenerationUnavailable(QuizGenerationError):
    status_code = 503


class QuizGenerationProviderError(QuizGenerationError):
    status_code = 502


class QuizGenerationQuotaExceeded(Exception):
    def __init__(self, decision: dict):
        self.decision = decision
        super().__init__(decision.get("exceeded_window") or "quota_exceeded")


class QuizGenerationInProgress(QuizGenerationError):
    status_code = 409

    def __init__(self, job_id):
        self.job_id = job_id
        super().__init__("generation_in_progress", "A quiz is already being generated. Wait for it to finish.")
