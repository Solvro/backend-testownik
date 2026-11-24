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
}


def read_pdf(file_obj) -> str:
    """Return the text of an uploaded PDF, or raise an error the user can act on.

    Extraction stops at MAX_TEXT_CHARS or MAX_EXTRACTION_SECONDS, so a small,
    highly compressed file cannot hold the request worker.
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
            for page in reader.pages:
                if length >= MAX_TEXT_CHARS or time.monotonic() > deadline:
                    break
                page_text = (page.extract_text() or "")[: MAX_TEXT_CHARS - length]
                if page_text:
                    text.append(page_text)
                    length += len(page_text)
    except QuizGenerationInputError:
        raise
    except Exception as error:  # pypdf reports malformed and hostile files through many exception types.
        logger.info("Could not read uploaded PDF: %s: %s", type(error).__name__, error)
        raise QuizGenerationInputError("invalid_pdf", "The PDF could not be read.") from error

    return "\n\n".join(text)
