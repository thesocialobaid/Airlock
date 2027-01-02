"""Finds secrets that were split into pieces, or that no scanner knows the format of."""

import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

# What may stand between two pieces of one text: "abc" + "def", ["abc", "def"] and so on.
GLUE = re.compile(r"""["'`][\s+.,&|\\()\[\]]{0,200}["'`]""")
QUOTED = re.compile(r'''"([^"\n]*)"|'([^'\n]*)'|`([^`\n]*)`''')
LONG_TEXT = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
HEX = re.compile(r"[0-9a-f]+|[0-9A-F]+")
# In bits per character. Over 95% of random texts of 32 characters reach this, and nearly
# all longer ones. In Python's standard library, 1 line in 20,000 does.
MIN_RANDOMNESS = 4.3


@dataclass(frozen=True)
class Joined:
    """The pieces of a file put together, remembering which line each one came from."""

    pieces: tuple[tuple[int, str], ...]

    @property
    def text(self) -> str:
        return "".join(piece for _, piece in self.pieces)

    def line_of(self, secret: str) -> int | None:
        position = self.text.find(secret)
        if position < 0:
            return None  # it was also encoded, so it does not appear as it is
        for line, piece in self.pieces:
            if position < len(piece):
                return line + piece.count("\n", 0, position)
            position -= len(piece)
        return None


def joined(text: str) -> list[Joined]:
    """Undo splitting in two ways, as each one misses cases that the other finds."""
    # Pieces next to each other: everything except what stands between them.
    beside, line, start = [], 1, 0
    for glue in GLUE.finditer(text):
        beside.append((line, text[start : glue.start()]))
        line += text.count("\n", start, glue.end())
        start = glue.end()
    beside.append((line, text[start:]))

    # Pieces kept in separate variables: every quoted text in the file, one after another.
    quoted, line, start = [], 1, 0
    for quote in QUOTED.finditer(text):
        line += text.count("\n", start, quote.start())
        start = quote.start()
        quoted.append((line, quote[quote.lastindex]))
    return [Joined(tuple(pieces)) for pieces in (beside, quoted) if len(pieces) > 1]


def random_looking(line: str) -> Iterator[str]:
    """Long texts that are too random to be a name, a path or a sentence."""
    for found in LONG_TEXT.findall(line):
        if HEX.fullmatch(found):
            if len(set(found)) >= 10:
                yield found
            continue
        kinds = (str.islower, str.isupper, str.isdigit)
        if all(any(map(kind, found)) for kind in kinds) and _randomness(found) >= MIN_RANDOMNESS:
            yield found


def _randomness(text: str) -> float:
    """Shannon entropy, in bits per character."""
    return -sum(n / len(text) * math.log2(n / len(text)) for n in Counter(text).values())
