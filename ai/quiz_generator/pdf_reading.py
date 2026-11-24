import logging
import time

from pypdf import PdfReader, apply_configuration

from .errors import QuizGenerationInputError

logger = logging.getLogger(__name__)

MAX_PDF_SIZE_MB = 10
MAX_PDF_SIZE_BYTES = MAX_PDF_SIZE_MB * 1024 * 1024
MAX_PDF_PAGES = 500
# Far more text than the provider calls of one request can use; sampling only needs the whole outline.
MAX_TEXT_CHARS = 1_000_000
MAX_EXTRACTION_SECONDS = 20
# A few dense figures are normal; many unreadable pages mean a hostile or broken file.
MAX_SKIPPED_PAGES = 5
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
        self.skipped = False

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
    if resources is not None and "/XObject" in resources.get_object():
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
        budget.skipped = True
        return "".join(budget.parts)


def read_pdf(file_obj) -> str:
    """Return the text of an uploaded PDF, or raise an error the user can act on.

    Extraction stops at MAX_TEXT_CHARS or MAX_EXTRACTION_SECONDS, checked on
    every content operator, so a small hostile file cannot hold the request worker.
    """
    file_obj.seek(0)
    if b"%PDF-" not in file_obj.read(HEADER_SEARCH_BYTES):
        raise QuizGenerationInputError("invalid_pdf", "The uploaded file is not a PDF.")
    file_obj.seek(0)

    deadline = time.monotonic() + MAX_EXTRACTION_SECONDS
    text = []
    length = 0
    try:
        with apply_configuration(**PDF_LIMITS):
            reader = PdfReader(file_obj)
            if reader.is_encrypted and not reader.decrypt(""):
                raise QuizGenerationInputError("encrypted_pdf", "The PDF is password protected.")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise QuizGenerationInputError("pdf_too_long", f"The PDF has more than {MAX_PDF_PAGES} pages.")
            skipped = 0
            for page in reader.pages:
                if length >= MAX_TEXT_CHARS or time.monotonic() > deadline or skipped > MAX_SKIPPED_PAGES:
                    break
                budget = _PageBudget(deadline, MAX_TEXT_CHARS - length)
                page_text = _page_text(page, budget)
                skipped += budget.skipped
                if page_text:
                    text.append(page_text)
                    length += len(page_text)
    except QuizGenerationInputError:
        raise
    except Exception as error:  # pypdf reports malformed and hostile files through many exception types.
        logger.info("Could not read uploaded PDF: %s: %s", type(error).__name__, error)
        raise QuizGenerationInputError("invalid_pdf", "The PDF could not be read.") from error

    return "\n\n".join(text)
