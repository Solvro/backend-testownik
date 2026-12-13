"""Provider adapters for quiz generation: one provider call per chunk.

Each adapter turns one chunk into a ChunkResult and never raises, so the
service can record usage for every call. Usage is read before the content is
validated, so a billed response with unusable content is still recorded.
"""

import sys

import anthropic
import openai
from django.conf import settings
from pydantic import ValidationError as PydanticValidationError

from ai.models import AIProvider

from .errors import QuizGenerationUnavailable
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_generation import ChunkResult, build_prompt, token_count
from .quiz_schema import RESPONSE_FORMAT, Quiz

# No SDK retries: a retried timeout doubles both the wait and the bill. A failed call only
# drops its chunk's questions, since the other calls of the job still return theirs.
TIMEOUT_SECONDS = 120
MAX_RETRIES = 0

ANTHROPIC_OUTPUT_FORMAT = {"type": "json_schema", "schema": anthropic.transform_schema(Quiz)}


def _api_key(provider) -> str:
    return {
        AIProvider.OPENAI: getattr(settings, "OPENAI_API_KEY", None),
        AIProvider.ANTHROPIC: getattr(settings, "ANTHROPIC_API_KEY", None),
    }.get(provider) or ""


def configured_providers() -> set[str]:
    """Providers quiz generation can call: those with an adapter and an API key."""
    return {provider for provider in ADAPTERS if _api_key(provider)}


def require_configured_provider() -> None:
    if not configured_providers():
        raise QuizGenerationUnavailable("not_configured", "Quiz generation is not configured.")


def openai_client() -> openai.OpenAI:
    return openai.OpenAI(api_key=_api_key(AIProvider.OPENAI), timeout=TIMEOUT_SECONDS, max_retries=MAX_RETRIES)


def anthropic_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=_api_key(AIProvider.ANTHROPIC), timeout=TIMEOUT_SECONDS, max_retries=MAX_RETRIES)


def _openai_usage(completion) -> dict:
    usage = getattr(completion, "usage", None)
    if usage is None:
        return {}
    details = getattr(usage, "prompt_tokens_details", None)
    cached = token_count(getattr(details, "cached_tokens", 0))
    prompt_tokens = token_count(getattr(usage, "prompt_tokens", 0))
    return {
        # OpenAI counts cached tokens inside prompt_tokens; they are billed at the cache read weight.
        "input_tokens": max(0, prompt_tokens - cached),
        "cache_read_tokens": min(cached, prompt_tokens),
        "output_tokens": token_count(getattr(usage, "completion_tokens", 0)),
    }


def _anthropic_usage(message) -> dict:
    usage = getattr(message, "usage", None)
    if usage is None:
        return {}
    return {
        # Anthropic reports uncached input, cache reads and cache writes separately.
        "input_tokens": token_count(getattr(usage, "input_tokens", 0)),
        "cache_read_tokens": token_count(getattr(usage, "cache_read_input_tokens", 0)),
        "cache_write_tokens": token_count(getattr(usage, "cache_creation_input_tokens", 0)),
        "output_tokens": token_count(getattr(usage, "output_tokens", 0)),
    }


def _timed_out(index, error, estimated_usage) -> ChunkResult:
    # The provider bills the prompt and what it wrote before we gave up, without telling us: charge an estimate.
    return ChunkResult(index=index, usage=dict(estimated_usage or {}), usage_estimated=True, error=type(error).__name__)


def generate_with_openai(
    *, client, model, index, chunk, question_count, difficulty, max_output_tokens, estimated_usage=None
) -> ChunkResult:
    try:
        completion = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": PROMPT_QUIZ_GENERATOR},
                {"role": "user", "content": build_prompt(chunk, question_count, difficulty)},
            ],
            response_format=RESPONSE_FORMAT,
            max_completion_tokens=max_output_tokens,
        )
    except openai.APITimeoutError as error:
        return _timed_out(index, error, estimated_usage)
    except Exception as error:  # Provider and network errors must not escape the worker pool.
        return ChunkResult(index=index, error=type(error).__name__)

    result = ChunkResult(index=index)
    try:
        result.usage = _openai_usage(completion)
        choice = completion.choices[0]
        result.finish_reason = choice.finish_reason or ""
        if choice.message.refusal:
            result.error = "refusal"
        elif choice.finish_reason == "length":
            result.error = "length"
        else:
            result.quiz = Quiz.model_validate_json(choice.message.content or "")
    except (IndexError, AttributeError, TypeError):
        result.error = "empty_response"
    except PydanticValidationError:
        result.error = "invalid_output"
    return result


def generate_with_anthropic(
    *, client, model, index, chunk, question_count, difficulty, max_output_tokens, estimated_usage=None
) -> ChunkResult:
    try:
        message = client.messages.create(
            model=model,
            max_tokens=max_output_tokens,
            # The instructions are identical for every call: cache them across chunks and jobs.
            system=[{"type": "text", "text": PROMPT_QUIZ_GENERATOR, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": build_prompt(chunk, question_count, difficulty)}],
            output_config={"format": ANTHROPIC_OUTPUT_FORMAT},
        )
    except anthropic.APITimeoutError as error:
        return _timed_out(index, error, estimated_usage)
    except Exception as error:  # Provider and network errors must not escape the worker pool.
        return ChunkResult(index=index, error=type(error).__name__)

    result = ChunkResult(index=index)
    try:
        result.usage = _anthropic_usage(message)
        result.finish_reason = message.stop_reason or ""
        if message.stop_reason == "refusal":
            result.error = "refusal"
        elif message.stop_reason == "max_tokens":
            result.error = "length"
        else:
            # Thinking blocks may come first; the JSON answer is the text block.
            text = next(block.text for block in message.content if block.type == "text")
            result.quiz = Quiz.model_validate_json(text)
    except (StopIteration, AttributeError, TypeError):
        result.error = "empty_response"
    except PydanticValidationError:
        result.error = "invalid_output"
    return result


# Looked up by name at call time, so the module attributes stay the single point to patch in tests.
ADAPTERS = {
    AIProvider.OPENAI: ("openai_client", "generate_with_openai"),
    AIProvider.ANTHROPIC: ("anthropic_client", "generate_with_anthropic"),
}


def adapter_for(provider):
    """Return (client factory, generate function) for a provider."""
    client_name, generate_name = ADAPTERS[provider]
    module = sys.modules[__name__]
    return getattr(module, client_name), getattr(module, generate_name)
