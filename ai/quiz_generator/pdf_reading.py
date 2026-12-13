"""Text extraction from uploaded PDFs.

pypdf runs in a separate Python process (``python -I``, empty environment) that
limits its own memory, CPU time and wall-clock time, and that the web worker
also kills at the deadline.
Inside the child, a per-operator budget stops extraction gracefully at the
deadline or the text cap, so a normal long PDF still returns partial text.
The process boundary covers what that budget cannot: work pypdf does before the
first content operator (building fonts, tokenizing a stream), which crafted
files can make arbitrarily expensive.

This module must stay importable without Django, because the child imports it.
"""

import contextlib
import io
import json
import logging
import math
import signal
import subprocess
import sys
import time
import warnings
from collections.abc import Mapping
from pathlib import Path

from pypdf import PdfReader, apply_configuration

from .errors import QuizGenerationInputError, QuizGenerationUnavailable

try:
    import resource
except ImportError:  # Not available on Windows; the parent's wall-clock kill still applies.
    resource = None

logger = logging.getLogger(__name__)

MAX_PDF_SIZE_MB = 10
MAX_PDF_SIZE_BYTES = MAX_PDF_SIZE_MB * 1024 * 1024
MAX_PDF_FILES = 5
MAX_TOTAL_PDF_SIZE_MB = 25
MAX_TOTAL_PDF_SIZE_BYTES = MAX_TOTAL_PDF_SIZE_MB * 1024 * 1024
MAX_PDF_PAGES = 500
# Far more text than the provider calls of one request can use; sampling only needs the whole outline.
MAX_TEXT_CHARS = 1_000_000
MAX_EXTRACTION_SECONDS = 20
# Time the child gets past its own deadline to report what it has before it is killed.
EXTRACTION_KILL_GRACE_SECONDS = 5
EXTRACTION_MEMORY_BYTES = 1024 * 1024 * 1024
HEADER_SEARCH_BYTES = 1024
# Tighter than pypdf's 75 MB defaults: one stream of a lecture PDF never needs this much.
DECODE_LIMIT_BYTES = 10_000_000
PDF_LIMITS = {
    "maximum_declared_stream_length": DECODE_LIMIT_BYTES,
    "array_based_stream_maximum_output_length": DECODE_LIMIT_BYTES,
    "zlib_maximum_output_length": DECODE_LIMIT_BYTES,
    "lzw_maximum_output_length": DECODE_LIMIT_BYTES,
    "run_length_maximum_output_length": DECODE_LIMIT_BYTES,
    "brotli_maximum_output_length": DECODE_LIMIT_BYTES,
    "stream_decoding_work_maximum_length": 4 * DECODE_LIMIT_BYTES,
    # Content streams are tokenized in full before the first visitor runs; this bounds that step to about a second.
    "stream_parsing_work_maximum_count": 1_000_000,
}
TEXT_OPERATOR = b"BT"
TOO_COMPLEX = ("pdf_too_complex", "The PDF is too complex to read.")
STDERR_TAIL_BYTES = 2000


class _ExtractionLimit(BaseException):
    # A BaseException, so pypdf's `except Exception` around form XObjects cannot swallow it.
    pass


class _PageBudget:
    """Stops extraction inside a page, where a few bytes can expand into millions of operators."""

    def __init__(self, deadline: float, max_chars: int):
        self.deadline = deadline
        self.max_chars = max_chars
        self.chars_left = max_chars
        self.parts = []

    def check(self, *_args):
        if self.chars_left <= 0 or time.monotonic() > self.deadline:
            raise _ExtractionLimit

    def add_text(self, text, *_args):
        self.check()
        if text:
            self.parts.append(text[: self.chars_left])
            self.chars_left -= len(text)
            self.check()


def _may_have_text(page) -> bool:
    """Cheap pre-check so pages with only vector graphics are not tokenized.

    pypdf skips such streams on its own, but not once visitors are passed.
    """
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else None
    if isinstance(resources, Mapping) and "/XObject" in resources:
        return True
    contents = page.get_contents()
    return contents is not None and TEXT_OPERATOR in contents.get_data()


def _caused_by_memory(error: BaseException) -> bool:
    """pypdf sometimes wraps a MemoryError in its own exception types."""
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, MemoryError):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _page_text(page, budget: _PageBudget) -> str:
    try:
        if not _may_have_text(page):
            return ""
        text = page.extract_text(visitor_operand_before=budget.check, visitor_text=budget.add_text)
        return (text or "")[: budget.max_chars]
    except _ExtractionLimit:
        return "".join(budget.parts)
    except Exception as error:  # One unreadable or oversized page must not reject the whole document.
        if _caused_by_memory(error):
            raise
        logger.info("Skipped an unreadable PDF page: %s: %s", type(error).__name__, error)
        return "".join(budget.parts)


def _extract(data: bytes, limits: dict) -> str:
    deadline = time.monotonic() + limits["seconds"]
    text = []
    length = 0
    with apply_configuration(**limits["pypdf"]):
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise QuizGenerationInputError("encrypted_pdf", "The PDF is password protected.")
        if len(reader.pages) > limits["pages"]:
            raise QuizGenerationInputError("pdf_too_long", f"The PDF has more than {limits['pages']} pages.")
        for page in reader.pages:
            if length >= limits["chars"] or time.monotonic() > deadline:
                break
            page_text = _page_text(page, _PageBudget(deadline, limits["chars"] - length))
            if page_text:
                text.append(page_text)
                length += len(page_text)
    return "\n\n".join(text)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHILD_COMMAND = (
    "import sys; sys.path.insert(0, sys.argv[1]); from ai.quiz_generator.pdf_reading import child_main; child_main()"
)


def _limit_child(limits: dict) -> None:
    """Bound the child even if the web worker that started it is killed first."""
    hard_seconds = max(1, math.ceil(limits["seconds"] + limits["grace"]))
    if hasattr(signal, "alarm"):
        # An ignored SIGALRM is inherited across exec; the default action terminates the process.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(hard_seconds)
    if resource is None:
        return
    # Some platforms (macOS) refuse an address-space limit; the time limits still apply there.
    for limit, value in (
        (resource.RLIMIT_AS, (limits["memory"], limits["memory"])),
        (resource.RLIMIT_CPU, (hard_seconds, hard_seconds + 1)),
        (resource.RLIMIT_CORE, (0, 0)),  # A killed child must not leave a core dump of up to 1 GB.
    ):
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(limit, value)


def extraction_result(data: bytes, limits: dict) -> dict:
    """Run the extraction and describe its outcome as JSON-safe data."""
    try:
        return {"status": "ok", "text": _extract(data, limits)}
    except QuizGenerationInputError as error:
        return {"status": "error", "code": error.code, "message": error.message}
    except Exception as error:  # pypdf reports malformed and hostile files through many exception types.
        if _caused_by_memory(error):
            return {"status": "error", "code": TOO_COMPLEX[0], "message": TOO_COMPLEX[1]}
        return {"status": "unreadable", "detail": f"{type(error).__name__}: {error}"[:500]}


def child_main() -> None:
    """Entry point of the extraction process: limits as a JSON line, then the PDF bytes, on stdin."""
    # pypdf logs a warning per malformed entry, and the parent buffers stderr without a memory limit.
    # Tracebacks of a crashed child still reach stderr for the parent's log.
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    header = sys.stdin.buffer.readline()
    limits = json.loads(header)
    _limit_child(limits)
    result = extraction_result(sys.stdin.buffer.read(), limits)
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()


RESULT_FIELDS = {"ok": ("text",), "unreadable": ("detail",), "error": ("code", "message")}


def _valid_result(result) -> bool:
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return False
    required = RESULT_FIELDS.get(result["status"])
    return required is not None and all(isinstance(result.get(name), str) for name in required)


def _reader_unavailable() -> QuizGenerationUnavailable:
    return QuizGenerationUnavailable("pdf_reader_unavailable", "PDF reading is temporarily unavailable.")


def read_pdf(file_obj, max_chars: int | None = None) -> str:
    """Return the text of an uploaded PDF, or raise an error the user can act on.

    ``max_chars`` lowers the text cap, e.g. to what several uploads have left of a shared budget.
    """
    file_obj.seek(0)
    data = file_obj.read()
    if b"%PDF-" not in data[:HEADER_SEARCH_BYTES]:
        raise QuizGenerationInputError("invalid_pdf", "The uploaded file is not a PDF.")

    # Read at call time so the limits can be configured (and patched in tests) in this process.
    limits = {
        "seconds": MAX_EXTRACTION_SECONDS,
        "grace": EXTRACTION_KILL_GRACE_SECONDS,
        "chars": MAX_TEXT_CHARS if max_chars is None else max(0, min(max_chars, MAX_TEXT_CHARS)),
        "pages": MAX_PDF_PAGES,
        "memory": EXTRACTION_MEMORY_BYTES,
        "pypdf": dict(PDF_LIMITS),
    }
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-c", CHILD_COMMAND, str(PROJECT_ROOT)],
            input=json.dumps(limits).encode() + b"\n" + data,
            capture_output=True,
            timeout=MAX_EXTRACTION_SECONDS + EXTRACTION_KILL_GRACE_SECONDS,
            env={},  # The child parses untrusted input: it inherits no secrets.
            check=False,
        )
    except subprocess.TimeoutExpired as error:  # run() has already killed the child.
        logger.info("PDF extraction exceeded its time limit and was killed")
        raise QuizGenerationInputError(*TOO_COMPLEX) from error
    except OSError as error:  # The process could not start, e.g. EAGAIN or ENOMEM under load.
        logger.warning("Could not start the PDF extraction process: %s", error)
        raise _reader_unavailable() from error

    try:
        result = json.loads(completed.stdout) if completed.returncode == 0 else None
    except ValueError:
        result = None
    if not _valid_result(result):
        stderr = completed.stderr[-STDERR_TAIL_BYTES:].decode(errors="replace")
        logger.warning("PDF extraction process exited with code %s: %s", completed.returncode, stderr)
        if completed.returncode < 0:  # Killed by a signal: its own time or CPU limit, or the OOM killer.
            raise QuizGenerationInputError(*TOO_COMPLEX)
        raise _reader_unavailable()

    if result["status"] == "ok":
        # pypdf can decode lone surrogates, which the provider request cannot encode as UTF-8.
        return result["text"].encode("utf-8", "replace").decode()
    if result["status"] == "unreadable":
        logger.info("Could not read uploaded PDF: %s", result["detail"])
        raise QuizGenerationInputError("invalid_pdf", "The PDF could not be read.")
    raise QuizGenerationInputError(result["code"], result["message"])
