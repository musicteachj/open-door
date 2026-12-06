"""Small text helpers the assistant's modules share."""

import unicodedata
from functools import cache, lru_cache
from typing import Final


def one_line(text: str) -> str:
    """Collapse every run of whitespace, newlines included, so a value can't add lines."""
    return " ".join(text.split())


def error_name(error: BaseException) -> str:
    """The type of an error, for a log line. The rule everywhere: log the type, never the content,
    because the message of an error can hold a question, an answer, or a tool result."""
    return type(error).__name__


# The characters a model may read as a tag's `<`: the ASCII one, its full-width and small forms
# (which NFKC folds to `<`), and the angle brackets and arrowheads that look like one.
_TAG_OPENERS: Final = frozenset(
    "<\uff1c\ufe64\u2039\u2329\u3008\u27e8\u02c2\u1438\u276c\u276e\u2770\ufe3f"
    "\u00ab\u300a\u27ea\u226a\ufe3d"
)
# Unicode's Default_Ignorable_Code_Point ranges: characters shown as nothing. A few are letters to
# `isalnum` (the Hangul fillers), so they are dropped by range, not by category.
_IGNORABLE_RANGES: Final = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _is_ignorable(character: str) -> bool:
    point = ord(character)
    return any(low <= point <= high for low, high in _IGNORABLE_RANGES)


@lru_cache(maxsize=4096)
def _folded_character(character: str) -> str:
    """What is left of one character in a tag's name: its letters and digits after NFKC and case
    folding, so spaces, slashes, underscores, hyphens, and invisible characters fold to nothing."""
    if _is_ignorable(character):
        return ""
    folded = unicodedata.normalize("NFKC", character).casefold()
    return "".join(c for c in folded if c.isalnum() and not _is_ignorable(c))


@cache
def _folded_names(tags: tuple[str, ...]) -> tuple[str, ...]:
    return tuple("".join(map(_folded_character, tag)) for tag in tags)


def neutralize(text: str, tags: tuple[str, ...]) -> str:
    """Stop untrusted text from closing or forging one of `tags`: the `<` of any opening or closing
    tag of those names becomes `&lt;`. A tag counts in any case, with spaces, slashes, or invisible
    characters around the name, a hyphen or space for its underscore, full-width letters, or a
    full-width, small, or look-alike angle bracket, and invisible characters (Unicode's default
    ignorables, the Hangul fillers included) anywhere in it. Look-alike letters from other scripts,
    such as a Cyrillic letter in the name, are not folded. Only a `<` ever changes, and it also
    changes before ordinary text that starts with a tag's name (`< New Message`); only the model
    reads the result, so that costs nothing.

    Linear in the text: each character is folded once, and each bracket reads ahead at most as many
    letters as the longest name, skipping a run of characters that fold to nothing in one step."""
    if not tags or _TAG_OPENERS.isdisjoint(text):
        return text
    names = _folded_names(tags)
    longest = max(len(name) for name in names)
    pieces = [_folded_character(c) for c in text]
    # The next position, from each one, whose character folds to something.
    end = len(text)
    next_kept = [end] * (end + 1)
    for position in range(end - 1, -1, -1):
        next_kept[position] = position if pieces[position] else next_kept[position + 1]
    escaped = list(text)
    for position, character in enumerate(text):
        if character not in _TAG_OPENERS:
            continue
        seen = ""
        kept = next_kept[position + 1]
        while kept < end and len(seen) < longest:
            seen += pieces[kept]
            kept = next_kept[kept + 1]
        if seen.startswith(names):
            escaped[position] = "&lt;"
    return "".join(escaped)
