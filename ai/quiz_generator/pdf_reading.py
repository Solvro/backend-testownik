import logging

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .errors import QuizGenerationInputError

logger = logging.getLogger(__name__)

MAX_PDF_SIZE_MB = 10
MAX_PDF_SIZE_BYTES = MAX_PDF_SIZE_MB * 1024 * 1024
MAX_PDF_PAGES = 500


def read_pdf(file_obj) -> str:
    """Return the text of an uploaded PDF, or raise an error the user can act on."""
    file_obj.seek(0)
    if file_obj.read(5) != b"%PDF-":
        raise QuizGenerationInputError("invalid_pdf", "The uploaded file is not a PDF.")
    file_obj.seek(0)

    try:
        reader = PdfReader(file_obj)
        if reader.is_encrypted and not reader.decrypt(""):
            raise QuizGenerationInputError("encrypted_pdf", "The PDF is password protected.")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise QuizGenerationInputError("pdf_too_long", f"The PDF has more than {MAX_PDF_PAGES} pages.")
        text = [page_text for page in reader.pages if (page_text := page.extract_text())]
    except QuizGenerationInputError:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError) as error:
        # pypdf surfaces malformed files through several exception types.
        logger.info("Could not read uploaded PDF: %s", error)
        raise QuizGenerationInputError("invalid_pdf", "The PDF could not be read.") from error

    return "\n\n".join(text)
