"""Characters that a model or a compiler reads but a person cannot see."""

import unicodedata


def is_invisible(char: str) -> bool:
    variation_selector = "\ufe00" <= char <= "\ufe0f" or "\U000e0100" <= char <= "\U000e01ef"
    blank_letter = char in "\u115f\u1160\u3164\uffa0\u034f"
    return variation_selector or blank_letter or unicodedata.category(char) in ("Cc", "Cf", "Co")
