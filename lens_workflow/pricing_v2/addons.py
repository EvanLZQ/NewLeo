"""Coatings & Add-ons (final lens step): validation and pricing helpers.

The options are LensCoating rows (price/active editable in the admin) limited
to a fixed allowlist intersected with the `addon_coatings` config. Blue light
(`BLUE`, priced in the Lens Index step), the free included coatings and any
other catalog code are never accepted as paid add-ons. The engine never sees
add-ons, so they cannot change a recommendation or a charged index.
"""
from decimal import Decimal

from . import engine as E

SUPPORTED = ("SHIELDCOAT", "HYDROPHOBIC", "OLEOPHOBIC", "ANTIFOG_CLOTH")
INCLUDED_CODES = ("ANTI_GLARE", "UV_PROTECTION", "ANTI_SCRATCH")
Q = Decimal("0.01")


def addons_enabled(cfg, category):
    if not cfg.get("addon_coatings_enabled", False):
        return False
    if category == E.READERS and not cfg.get("addon_coatings_readers", True):
        return False
    if category == E.NON_RX and not cfg.get("addon_coatings_non_rx", True):
        return False
    return True


def _rows(cfg):
    from lens_workflow.models import LensCoating
    codes = [c for c in (cfg.get("addon_coatings") or []) if c in SUPPORTED]
    rows = {r.code: r for r in LensCoating.objects.filter(code__in=codes, is_active=True, is_included=False)}
    # A negative effective price is a catalog mistake: treat as unavailable.
    return [rows[c] for c in dict.fromkeys(codes) if c in rows and rows[c].v2_price >= 0]


def addon_dict(row):
    return {"code": row.code, "label": row.v2_label, "description": row.v2_description,
            "price": f"{row.v2_price.quantize(Q)}", "exclusive_group": row.exclusive_group,
            "is_included": False, "kind": row.kind}


def addon_catalog(cfg):
    """(paid options in configured order, included free rows)."""
    from lens_workflow.models import LensCoating
    if not cfg.get("addon_coatings_enabled", False):
        return [], []
    paid = [addon_dict(r) for r in _rows(cfg)]
    included = []
    if cfg.get("show_included_coatings", True):
        by = {r.code: r for r in LensCoating.objects.filter(code__in=INCLUDED_CODES, is_active=True)}
        included = [{"code": c, "label": by[c].label, "description": by[c].description,
                     "price": "0.00", "exclusive_group": "", "is_included": True, "kind": "coating"}
                    for c in INCLUDED_CODES if c in by]
    return paid, included


def resolve_addons(raw, cfg, category):
    """raw (None / list of codes) → (canonical codes, rows). Raises E.SelectionError.
    Missing / empty = none (old carts). Order of the result is the catalog order."""
    if raw in (None, [], ()):
        return [], []
    if not isinstance(raw, (list, tuple)) or any(not isinstance(c, str) for c in raw):
        raise E.SelectionError("addon_coatings must be a list of codes")
    if not addons_enabled(cfg, category):
        raise E.SelectionError("Coatings & add-ons are not available for this lens")
    rows = {r.code: r for r in _rows(cfg)}
    asked = list(dict.fromkeys(raw))
    for c in asked:
        if c not in rows:
            raise E.SelectionError(f"Unknown or unavailable add-on: {c}")
    chosen = [r for code, r in rows.items() if code in asked]
    groups = {}
    for r in chosen:
        for key in r.exclusion_keys:
            if key in groups:
                raise E.SelectionError(f"'{r.v2_label}' and '{groups[key]}' can't both be selected")
        for key in r.exclusion_keys:
            groups[key] = r.v2_label
    return [r.code for r in chosen], chosen


def addon_total(rows):
    return sum((r.v2_price.quantize(Q) for r in rows), Decimal("0.00"))


def addon_snapshot(rows):
    return [{"code": r.code, "label": r.v2_label, "kind": r.kind, "price": f"{r.v2_price.quantize(Q)}"} for r in rows]


def addon_items(rows):
    return [{"component": f"{'accessory' if r.kind == 'accessory' else 'coating'}_{r.code}",
             "label": r.v2_label, "price": float(r.v2_price.quantize(Q)), "kind": r.kind} for r in rows]
