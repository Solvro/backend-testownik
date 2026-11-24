from pydantic import BaseModel

# The provider fills this schema through structured outputs. Ids, order and the
# question type are assigned on our side in quiz_generation.build_quiz.


class Answer(BaseModel):
    text: str
    is_correct: bool


class Question(BaseModel):
    text: str
    explanation: str
    multiple: bool
    answers: list[Answer]


class Quiz(BaseModel):
    title: str
    description: str
    questions: list[Question]
