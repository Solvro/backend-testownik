"""Text extraction from uploaded PDFs.

pypdf runs in a child process with a memory limit and a hard wall-clock kill.
Inside the child, a per-operator budget stops extraction gracefully at the
deadline or the text cap, so a normal long PDF still returns partial text.
The process boundary covers what that budget cannot: work pypdf does before the
first content operator (building fonts, tokenizing a stream), which crafted
files can make arbitrarily expensive.

This module must stay importable without Django, because the child imports it.
"""

import contextlib
import io
import logging
import multiprocessing
import time
from collections.abc import Mapping
from functools import cache

from pypdf import PdfReader, apply_configuration

from .errors import QuizGenerationInputError

try:
    import resource
except ImportError:  # Not available on Windows; the wall-clock kill still applies.
    resource = None

logger = logging.getLogger(__name__)

MAX_PDF_SIZE_MB = 10
MAX_PDF_SIZE_BYTES = MAX_PDF_SIZE_MB * 1024 * 1024
MAX_PDF_PAGES = 500
# Far more text than the provider calls of one request can use; sampling only needs the whole outline.
MAX_TEXT_CHARS = 1_000_000
MAX_EXTRACTION_SECONDS = 20
# Time the child gets past its own deadline to send what it has before it is killed.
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


def _page_text(page, budget: _PageBudget) -> str:
    try:
        if not _may_have_text(page):
            return ""
        text = page.extract_text(visitor_operand_before=budget.check, visitor_text=budget.add_text)
        return (text or "")[: budget.max_chars]
    except _ExtractionLimit:
        return "".join(budget.parts)
    except Exception as error:  # One unreadable or oversized page must not reject the whole document.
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


def _limit_memory(max_bytes: int) -> None:
    if resource is None:
        return
    # Some platforms (macOS) refuse an address-space limit; the wall-clock kill still applies there.
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_AS, (max_bytes, max_bytes))


def _extract_in_child(data: bytes, limits: dict, connection) -> None:
    _limit_memory(limits["memory"])
    try:
        connection.send(("ok", _extract(data, limits)))
    except QuizGenerationInputError as error:
        connection.send(("error", error.code, error.message))
    except MemoryError:
        connection.send(("error", *TOO_COMPLEX))
    except Exception as error:  # pypdf reports malformed and hostile files through many exception types.
        connection.send(("unreadable", f"{type(error).__name__}: {error}"[:500]))
    finally:
        connection.close()


@cache
def _process_context():
    if "forkserver" in multiprocessing.get_all_start_methods():
        # Fork children from a small server that already imported pypdf, not from the web worker.
        context = multiprocessing.get_context("forkserver")
        context.set_forkserver_preload([__name__])
        return context
    return multiprocessing.get_context("spawn")


def read_pdf(file_obj) -> str:
    """Return the text of an uploaded PDF, or raise an error the user can act on."""
    file_obj.seek(0)
    data = file_obj.read()
    if b"%PDF-" not in data[:HEADER_SEARCH_BYTES]:
        raise QuizGenerationInputError("invalid_pdf", "The uploaded file is not a PDF.")

    # Read at call time so the limits can be configured (and patched in tests) in this process.
    limits = {
        "seconds": MAX_EXTRACTION_SECONDS,
        "chars": MAX_TEXT_CHARS,
        "pages": MAX_PDF_PAGES,
        "memory": EXTRACTION_MEMORY_BYTES,
        "pypdf": dict(PDF_LIMITS),
    }
    context = _process_context()
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_extract_in_child, args=(data, limits, sender), daemon=True)
    process.start()
    sender.close()
    try:
        if not receiver.poll(MAX_EXTRACTION_SECONDS + EXTRACTION_KILL_GRACE_SECONDS):
            logger.info("PDF extraction exceeded its time limit and was killed")
            raise QuizGenerationInputError(*TOO_COMPLEX)
        try:
            outcome = receiver.recv()
        except EOFError as error:  # The child died, typically at its memory limit.
            logger.info("PDF extraction process exited with code %s", process.exitcode)
            raise QuizGenerationInputError(*TOO_COMPLEX) from error
    finally:
        receiver.close()
        if process.is_alive():
            process.kill()
        process.join()

    status, *details = outcome
    if status == "ok":
        return details[0]
    if status == "unreadable":
        logger.info("Could not read uploaded PDF: %s", details[0])
        raise QuizGenerationInputError("invalid_pdf", "The PDF could not be read.")
    raise QuizGenerationInputError(*details)
