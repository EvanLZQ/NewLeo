"""Display-only index label mapping.

Internal index values such as 1.56 are logic keys used throughout pricing,
DB rows, and lens-selection JSON. Customers see the marketing label 1.57
instead. This module translates at the boundary between logic and display.

Do NOT use these functions anywhere that affects pricing, routing, DB writes,
or machine-readable API fields that the frontend sends back.
"""
import re

_INDEX_MAP: dict[str, str] = {
    "1.56": "1.57",
}

# Pre-compiled pattern that matches whole-word occurrences of any mapped value.
_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _INDEX_MAP) + r")\b"
)


def display_index(value: str) -> str:
    """Return the customer-facing display label for an index value string.

    >>> display_index("1.56")
    '1.57'
    >>> display_index("1.60")
    '1.60'
    """
    return _INDEX_MAP.get(str(value), str(value))


def display_text(text: str) -> str:
    """Replace every whole-word occurrence of a mapped index value in *text*.

    >>> display_text("Standard - 1.56 Index")
    'Standard - 1.57 Index'
    >>> display_text("Free Upgrade to 1.56")
    'Free Upgrade to 1.57'
    >>> display_text("")
    ''
    """
    if not text:
        return text
    return _PATTERN.sub(lambda m: _INDEX_MAP[m.group(0)], text)
