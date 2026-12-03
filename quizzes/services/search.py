import re
import unicodedata

""" Ręcznie będzie robione Ł natomiast reszta będzie z unicodedata -> NFKD 
    dla typowo polskich znaków można by zrobić wszytsko przez SpecialLetters 
    ale jak będzie jakaś inna litera np. z czeskiego to będzie lipa
"""


_SPECIAL_LETTERS = str.maketrans(
    {
        "Ł": "L",
        "ł": "l",
    }
)


def normalize_search_text(text: str | None) -> str:
    if not text:
        return ""
    text = text.translate(_SPECIAL_LETTERS)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))  # wyrzucam ogonki
    text = text.lower()
    text = re.sub(r"[\W_]+", " ", text)  # usuwam znaki specjalne
    return text.strip()
