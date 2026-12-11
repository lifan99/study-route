"""Resolve a model's proposed textbook quotation to a contiguous original passage slice."""

import re
import unicodedata

# A PDF may wrap Chinese text at any character, or separate a number from its
# degree sign. Other token boundaries and paragraph breaks remain significant.
# Tabs and Unicode space separators are horizontal. Python's \s also includes
# form feeds and paragraph separators, which cannot disappear in a citation.
_HORIZONTAL = r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]"
_LINE_BREAK = r"(?:\r\n?|[\n\u0085\u2028])"
_INLINE_SPACE = re.compile(rf"{_HORIZONTAL}*(?:{_LINE_BREAK}{_HORIZONTAL}*)?")


def _is_han(char: str) -> bool:
    return unicodedata.name(char, "").startswith(
        ("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
    )


def _quote_pattern(quote: str) -> re.Pattern[str]:
    decomposed = unicodedata.normalize("NFD", quote)
    pieces = []
    previous_end = 0
    previous = ""
    for match in re.finditer(r"\S", decomposed):
        char = match.group()
        gap = decomposed[previous_end : match.start()]
        if previous and gap and not _INLINE_SPACE.fullmatch(gap):
            pieces.append(re.escape(gap))
        elif previous and (
            _is_han(previous) or _is_han(char) or (previous.isdecimal() and char == "°")
        ):
            pieces.append(_INLINE_SPACE.pattern)
        elif previous and gap:
            pieces.append(r"(?=\s)" + _INLINE_SPACE.pattern)
        pieces.append(re.escape(char))
        previous_end = match.end()
        previous = char
    return re.compile("".join(pieces))


def _whole_edges(text: str, start: int, end: int) -> bool:
    # Reject a partial combining sequence or a partial signed/decimal number.
    while text[start].isspace():
        start += 1
    while text[end - 1].isspace():
        end -= 1
    if start and unicodedata.combining(text[start]):
        return False
    if end < len(text) and unicodedata.combining(text[end]):
        return False
    left, right = text[:start], text[end:]
    if text[start].isdecimal() and (
        left.rstrip().endswith(("+", "-", "−", "＋", "－")) or re.search(r"\d[.,，]?$", left)
    ):
        return False
    return not (text[end - 1].isdecimal() and re.match(r"[.,，]?\d", right))


def original_quote(text: str, proposed: str) -> str | None:
    """Return the source's own characters if the proposed excerpt matches this passage."""
    if not proposed.strip():
        return None
    exact = text.find(proposed)
    if exact >= 0 and _whole_edges(text, exact, exact + len(proposed)):
        return proposed

    decomposed = unicodedata.normalize("NFD", text)
    # Only offsets between original characters may be returned. A canonical
    # decomposition can turn one source character into several search characters.
    boundaries = {0: 0}
    width = 0
    for end, char in enumerate(text, 1):
        width += len(unicodedata.normalize("NFD", char))
        boundaries[width] = end

    pattern = _quote_pattern(proposed)
    pos = 0
    while match := pattern.search(decomposed, pos):
        start, end = boundaries.get(match.start()), boundaries.get(match.end())
        if start is not None and end is not None and _whole_edges(text, start, end):
            original = text[start:end]
            if pattern.fullmatch(unicodedata.normalize("NFD", original)):
                return original
        pos = match.start() + 1
    return None


def source_reference(passage: dict) -> dict:
    return {
        "passage_id": passage["id"],
        "material_id": passage["material_id"],
        "version": passage["version"],
        "page": passage["page"],
        "name": passage["name"],
        "kind": passage.get("kind"),
        "box": passage.get("box"),
        "parser_version": passage.get("parser_version"),
        **({"locator": passage["locator"]} if passage.get("locator") else {}),
    }
