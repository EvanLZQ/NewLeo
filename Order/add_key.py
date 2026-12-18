"""Idempotency for "Add to Cart" (round 5, #8).

The storefront sends one random key per press of Add to Cart (reused by its
retries). The key lives on the CompleteSet (``add_key``), globally unique, so
a retry of a request whose answer was lost finds the pair it already made
instead of creating a second one.
"""
import hashlib
import json
import uuid

from rest_framework import serializers

REUSED_BODY = {
    'code': 'idempotency_key_reused',
    'error': 'This add was already used for a different pair. Please check your cart.',
}


def parse_add_key(value):
    """UUID (version 4 only) or None when absent. A present but malformed key
    raises a 400. ``null`` means "no key" (old storefront)."""
    if value is None:
        return None
    try:
        if not isinstance(value, str):
            raise ValueError
        key = uuid.UUID(value)
        if key.version != 4 or str(key) != value.lower():
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise serializers.ValidationError({'idempotency_key': ['Must be a UUID (version 4).']})
    return key


def _canon_selection(sel):
    if not sel:
        return None
    try:
        from lens_workflow.pricing_v2.cart import selection_from_json
        cat, s, extra = selection_from_json(sel)
        body = {'category': cat,
                'sel': None if s is None else {k: str(v) for k, v in vars(s).items()},
                'extra': {k: str(v) for k, v in extra.items()
                          if not (k == 'addon_coatings' and not v)}}
    except Exception:
        body = sel
    return json.loads(json.dumps(body, sort_keys=True, default=str))


def _pk(obj):
    return obj.pk if obj is not None else None


def pair_fingerprint(validated_data, raw):
    """sha256 over the canonical pair configuration. Prices are excluded (a
    "Proceed" retry after a price prompt must still replay)."""
    frame = raw.get('frame') or {}
    rx = raw.get('prescription') or {}
    upload = validated_data.get('prescription_upload')
    canon = {
        'frame': frame.get('sku'),
        'lens_selection': _canon_selection(validated_data.get('lens_selection')),
        'ids': [_pk(validated_data.get(f)) for f in (
            'lens_type', 'function_path', 'tint_type', 'index_option',
            'color_option', 'reader_strength')],
        'coatings': sorted(c.pk for c in (validated_data.get('coatings') or [])),
        'rx': rx.get('id'),
        'upload': str(upload.pk) if upload is not None else None,
        'density': validated_data.get('density') or None,
        'sub_color': validated_data.get('sub_color') or None,
        'saved': bool(validated_data.get('saved_for_later', False)),
    }
    return hashlib.sha256(
        json.dumps(canon, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def as_account_requested(data):
    value = data.get('as_account')
    return value is True or (isinstance(value, str) and value.lower() == 'true')
