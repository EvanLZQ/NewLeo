"""Product highlights: short selling points shown as cards on the product page.

Stored on ProductInfo.highlights as a JSON list:

    [{"title": "Thick-cut acetate", "text": "Substantial, high-quality feel."}, ...]

The field is optional. An empty list means "no highlights" and the storefront
hides the highlight cards entirely.

Staff edit them in Django admin as plain lines, one highlight per line:

    Thick-cut acetate | Substantial, high-quality feel.
    3-barrel metal hinge | Heavy-duty, stays aligned.
"""
from django.core.exceptions import ValidationError

MAX_HIGHLIGHTS = 6
MAX_TITLE_LENGTH = 60
MAX_TEXT_LENGTH = 160
LINE_SEPARATOR = '|'


def validate_highlights(value):
    """Model-level validator for ProductInfo.highlights."""
    if value in (None, ''):
        return
    if not isinstance(value, list):
        raise ValidationError('Highlights must be a list.')
    if len(value) > MAX_HIGHLIGHTS:
        raise ValidationError(f'At most {MAX_HIGHLIGHTS} highlights are allowed.')
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValidationError(f'Highlight {index} must be an object with a title.')
        unknown = set(item) - {'title', 'text'}
        if unknown:
            raise ValidationError(
                f'Highlight {index} has unknown keys: {", ".join(sorted(unknown))}.')
        title = item.get('title')
        text = item.get('text', '')
        if not isinstance(title, str) or not title.strip():
            raise ValidationError(f'Highlight {index} needs a title.')
        if not isinstance(text, str):
            raise ValidationError(f'Highlight {index}: text must be a string.')
        if len(title.strip()) > MAX_TITLE_LENGTH:
            raise ValidationError(
                f'Highlight {index}: title is longer than {MAX_TITLE_LENGTH} characters.')
        if len(text.strip()) > MAX_TEXT_LENGTH:
            raise ValidationError(
                f'Highlight {index}: text is longer than {MAX_TEXT_LENGTH} characters.')


def normalize_highlights(value):
    """What the API returns: always a list of {"title", "text"} strings.

    Tolerant of hand-edited data — entries without a usable title are
    dropped instead of breaking the product page.
    """
    if not isinstance(value, list):
        return []
    cleaned = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = item.get('title')
        text = item.get('text', '')
        if not isinstance(title, str) or not title.strip():
            continue
        cleaned.append({
            'title': title.strip()[:MAX_TITLE_LENGTH],
            'text': text.strip()[:MAX_TEXT_LENGTH] if isinstance(text, str) else '',
        })
    return cleaned[:MAX_HIGHLIGHTS]


def parse_highlight_lines(raw):
    """Admin textarea -> list. Blank lines are ignored; blank input -> []."""
    items = []
    for line_number, line in enumerate((raw or '').splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        title, sep, text = line.partition(LINE_SEPARATOR)
        title, text = title.strip(), text.strip() if sep else ''
        if not title:
            raise ValidationError(
                f'Line {line_number}: write the title before "{LINE_SEPARATOR}".')
        items.append({'title': title, 'text': text})
    validate_highlights(items)
    return items


def format_highlight_lines(value):
    """List -> admin textarea text (inverse of parse_highlight_lines)."""
    lines = []
    for item in normalize_highlights(value):
        lines.append(f"{item['title']} {LINE_SEPARATOR} {item['text']}" if item['text'] else item['title'])
    return '\n'.join(lines)
