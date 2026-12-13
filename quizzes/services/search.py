import re
import unicodedata

_SPECIAL_LETTERS = str.maketrans(
    {
        "Ł": "L",
        "ł": "l",
    }
)


def search_tokens(text: str | None) -> list[str]:
    return normalize_search_text(text).split()


def normalize_search_text(text: str | None) -> str:
    if not text:
        return ""
    text = text.translate(_SPECIAL_LETTERS)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[\W_]+", " ", text)
    return text.strip()
