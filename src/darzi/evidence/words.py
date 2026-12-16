"""One text model for the hold rules and the index (docs/SPEC.md section 16).

The hold rules and the FTS5 index must agree on what a word is: each
difference lets held text into the index. So:

- `normalize` is the one function that makes the text that the hold rules see
  and the text that the store writes into the index.
- A word is a run of letters and digits (Unicode categories L* and N*); each
  other character separates words. Letter case is ignored, and diacritics
  (Unicode category Mn) are removed. This is the word model of the FTS5
  `unicode61` tokenizer that the index uses, with its default options: it
  folds letter case, `remove_diacritics 1` removes the marks, and each
  character that is not a letter, a digit, a mark or a private-use or
  unassigned character separates words. Where the two cannot be the same
  (`unicode61` keeps a private-use character in a word, and removes fewer
  diacritics), the rule side is the wider one: it holds more, never less.
"""

import re
import sys
import unicodedata
from functools import cache

# Tab, newline and carriage return stay: they separate words and lines.
_KEPT_CONTROLS = frozenset("\t\n\r")
# A run of letters and digits: `\w` without `_` is Unicode L* and N*.
_WORD = re.compile(r"[^\W_]+")
_SEPARATORS = r"[\W_]+"
_NOT_WORD_BEFORE = r"(?<![^\W_])"
_NOT_WORD_AFTER = r"(?![^\W_])"


@cache
def _tables() -> tuple[dict[int, str | None], dict[int, None]]:
    """Return the translate tables: format and control characters, and marks.

    The first table removes Unicode category Cf and makes each character of
    category Cc a space (but not tab, newline and carriage return, which
    stay). The second removes category Mn.
    """
    hidden: dict[int, str | None] = {}
    marks: dict[int, None] = {}
    for code in range(sys.maxunicode + 1):
        category = unicodedata.category(chr(code))
        if category == "Cf":
            hidden[code] = None
        elif category == "Cc" and chr(code) not in _KEPT_CONTROLS:
            hidden[code] = " "
        elif category == "Mn":
            marks[code] = None
    return hidden, marks


def normalize(text: str) -> str:
    """Return `text` as the hold rules see it and the index stores it.

    Removes each format character (Unicode category Cf: zero-width spaces and
    joiners, the word joiner, the soft hyphen, direction marks, the
    byte-order mark) and makes each control character (category Cc) other
    than tab, newline and carriage return one space, so that it separates
    words; then applies Unicode NFKC, so that fullwidth forms and composed or
    decomposed accents are the same. The removal comes first, so an accent
    after a removed character composes.
    """
    hidden, _ = _tables()
    out = text.translate(hidden)
    if out.isascii():
        return out
    return unicodedata.normalize("NFKC", out).translate(hidden)


def fold(text: str) -> str:
    """Return the normalized `text` with letter case and diacritics removed.

    The hold rules compare the folded text with the folded word.
    """
    out = text.casefold()
    if out.isascii():
        return out
    _, marks = _tables()
    return unicodedata.normalize("NFD", out).translate(marks)


@cache
def word_pattern(word: str) -> re.Pattern[str] | None:
    """Return the pattern of the rule word `word` in folded text, or None.

    The words of `word` must come in order, with only separators between
    them, and with no letter or digit just before or after. A `word` with
    no letter or digit matches as a part of the text. An empty `word`
    matches nothing (None).
    """
    folded = fold(normalize(word))
    parts = _WORD.findall(folded)
    if not parts:
        return re.compile(re.escape(folded)) if folded else None
    body = _SEPARATORS.join(re.escape(p) for p in parts)
    return re.compile(f"{_NOT_WORD_BEFORE}{body}{_NOT_WORD_AFTER}")


def phrase(word: str) -> str:
    """Return the rule word `word` as one FTS5 phrase.

    The word is normalized, put in double quotes, and each double quote in
    it is doubled. So FTS5 reads the word as text only, never as query
    syntax.
    """
    return '"' + normalize(word).replace('"', '""') + '"'
