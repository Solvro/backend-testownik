from pydantic import BaseModel, ConfigDict

# The provider fills this schema through strict structured outputs, which need
# every field required and no additional properties. Ids, order and the
# question type are assigned on our side in quiz_generation.build_quiz.


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    is_correct: bool


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    explanation: str
    multiple: bool
    answers: list[Answer]


class Quiz(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    description: str
    questions: list[Question]


RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "quiz", "strict": True, "schema": Quiz.model_json_schema()},
}
