"""Price a CompleteSet (cart item / order line) made by the v2 lens flow.

`CompleteSet.lens_selection` holds the customer's choice; this module turns
it into the lens price with the ACTIVE price version (boss Q15=A: an open
cart is re-priced at checkout), and fills the snapshot fields
(price_version, lens_line, pricing_rx, price_snapshot) that `save()` stores.

A pair on a paid order is never re-priced: its snapshot is returned as is,
so a later price file cannot change an old order.
"""
from decimal import Decimal

from django.utils import timezone

from . import config as C
from lens_workflow.display import display_index
from . import engine as E
from . import store
from . import addons as A


class LensUnavailable(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


REASON_NO_TABLE = "Lens prices are being updated. Please try again in a few minutes."
REASON_NEED_RX = "A prescription is required to price this lens"
REASON_ADD = "ADD must be between +{lo} and +{hi} for {kind} lenses"
REASON_GONE = "This lens option is no longer available for this prescription. Please choose your lenses again."
REASON_SUNGLASSES_SUN_ONLY = (
    "Only sun lenses (tinted, polarized, or mirrored) are available for sunglasses frames."
)
REASON_NON_RX_SUNGLASSES_ONLY = (
    "Non-prescription ready-made sun lenses are only available for sunglasses frames."
)
REASON_NON_RX_SUNGLASSES_CONFLICT = (
    "Non-prescription ready-made sunglasses cannot include a prescription, "
    "prescription upload, prism, or additional lens options."
)
REASON_NON_RX_CLIPON_ONLY = (
    "Non-prescription quick-buy clear lenses are only available for clip-on frames."
)
REASON_NON_RX_CLIPON_CONFLICT = (
    "Non-prescription quick-buy clip-on frames cannot include a prescription, "
    "prescription upload, prism, or additional lens options."
)
REASON_CLIPON_CLEAR_ONLY = (
    "Non-prescription quick-buy clip-on frames only support clear lenses with standard coating."
)
REASON_FRAME_UNAVAILABLE = "This frame is currently unavailable or out of stock."

_NON_RX_SUNGLASSES_ALLOWED_KEYS = frozenset({
    "category", "lens_type", "non_rx_sunglasses",
    "tint", "color", "depth", "coating", "line", "index", "power",
})
_NON_RX_SUNGLASSES_FORBIDDEN_CONFIG_KEYS = (
    "tint", "color", "depth", "line", "index", "power",
)
_NON_RX_CLIPON_ALLOWED_KEYS = frozenset({
    "category", "lens_type", "non_rx_clipon",
    "tint", "color", "depth", "coating", "line", "index", "power",
})
_NON_RX_CLIPON_FORBIDDEN_CONFIG_KEYS = (
    "tint", "color", "depth", "line", "index", "power",
)


def _product_category_of(complete_set):
    """Return the frame's ProductInfo.category, defaulting missing/unknown to 'optical'."""
    frame = getattr(complete_set, "frame", None)
    product = getattr(frame, "product", None) if frame is not None else None
    raw = (getattr(product, "category", None) or "").strip().lower()
    return raw if raw in ("optical", "sunglasses", "clipon") else "optical"


def is_v2(complete_set):
    return bool(getattr(complete_set, "lens_selection", None))


def _d(v):
    return Decimal(str(v)) if v not in (None, "") else Decimal("0")


def selection_from_json(data, cfg=None):
    """lens_selection JSON → (category, engine.Selection | None, extra). Raises E.SelectionError.
    extra["addon_coatings"] is the canonical (catalog-ordered) add-on code list."""
    cat, sel, extra = _selection_core(data)
    raw = data.get("addon_coatings")
    cfg = cfg or (C.get_config() if raw not in (None, [], ()) else None)
    extra["addon_coatings"] = A.resolve_addons(raw, cfg, cat)[0] if cfg is not None else []
    return cat, sel, extra


def _selection_core(data):
    if not isinstance(data, dict):
        raise E.SelectionError("lens_selection must be an object")
    cat = data.get("category")
    if cat not in E.CATEGORIES:
        raise E.SelectionError(f"category must be one of {', '.join(E.CATEGORIES)}")
    non_rx_flag = data.get("non_rx_sunglasses")
    if non_rx_flag is not None and not isinstance(non_rx_flag, bool):
        raise E.SelectionError("non_rx_sunglasses must be a boolean")
    non_rx_clipon_flag = data.get("non_rx_clipon")
    if non_rx_clipon_flag is not None and not isinstance(non_rx_clipon_flag, bool):
        raise E.SelectionError("non_rx_clipon must be a boolean")
    if non_rx_flag is True:
        if cat != E.NON_RX:
            raise E.SelectionError(REASON_NON_RX_SUNGLASSES_CONFLICT)
        lens_type = data.get("lens_type")
        if lens_type not in (None, "", "SUN"):
            raise E.SelectionError(REASON_SUNGLASSES_SUN_ONLY)
        if set(data.keys()) - _NON_RX_SUNGLASSES_ALLOWED_KEYS:
            raise E.SelectionError(REASON_NON_RX_SUNGLASSES_CONFLICT)
        if any(data.get(k) not in (None, "") for k in _NON_RX_SUNGLASSES_FORBIDDEN_CONFIG_KEYS):
            raise E.SelectionError(REASON_NON_RX_SUNGLASSES_CONFLICT)
        if data.get("coating") not in (None, "", "N"):
            raise E.SelectionError(REASON_NON_RX_SUNGLASSES_CONFLICT)
        return cat, None, {"non_rx_sunglasses": True}
    if non_rx_clipon_flag is True:
        if cat != E.NON_RX:
            raise E.SelectionError(REASON_NON_RX_CLIPON_CONFLICT)
        lens_type = data.get("lens_type")
        if lens_type not in (None, "", "CLEAR"):
            raise E.SelectionError(REASON_CLIPON_CLEAR_ONLY)
        if set(data.keys()) - _NON_RX_CLIPON_ALLOWED_KEYS:
            raise E.SelectionError(REASON_NON_RX_CLIPON_CONFLICT)
        if any(data.get(k) not in (None, "") for k in _NON_RX_CLIPON_FORBIDDEN_CONFIG_KEYS):
            raise E.SelectionError(REASON_NON_RX_CLIPON_CONFLICT)
        if data.get("coating") not in (None, "", "N"):
            raise E.SelectionError(REASON_NON_RX_CLIPON_CONFLICT)
        return cat, E.Selection(lens_type="CLEAR", coating="N"), {"non_rx_clipon": True}
    if cat == E.READERS:
        if data.get("power") in (None, ""):
            raise E.SelectionError("power is required for READERS")
        if not data.get("coating"):
            raise E.SelectionError("coating is required for READERS")
        # Items saved before every line quoted Readers carry no line.
        return cat, None, {"power": E.Q(data["power"]), "coating": data["coating"],
                           "line": data.get("line") or ""}
    depth = data.get("depth")
    sel = E.Selection(
        lens_type=data.get("lens_type") or "", tint=data.get("tint") or "",
        color=data.get("color") or "", depth=int(depth) if depth not in (None, "") else None,
        coating=data.get("coating") or "N")
    E.validate_selection(sel)
    if not data.get("line") or data.get("index") in (None, ""):
        raise E.SelectionError("line and index are required")
    return cat, sel, {"line": data["line"], "index": E.Q(data["index"])}


def eyes_from_prescription(rx):
    add_r, add_l = getattr(rx, "add_r", None), getattr(rx, "add_l", None)
    od = E.EyeRx(_d(rx.sphere_r), _d(rx.cylinder_r), int(rx.axis_r) if rx.axis_r is not None else None,
                 _d(add_r) if add_r not in (None, "") else None)
    os_ = E.EyeRx(_d(rx.sphere_l), _d(rx.cylinder_l), int(rx.axis_l) if rx.axis_l is not None else None,
                  _d(add_l) if add_l not in (None, "") else None)
    return od, os_


def check_add(cfg, category, add_r, add_l):
    """Both eyes need an ADD inside the category range (bifocal +1.00..+3.50,
    progressive +0.75..+3.50 by default); None when fine."""
    rng = C.add_range(cfg, category)
    if rng is None:
        return None
    lo, hi, step = rng
    for v in (add_r, add_l):
        v = _d(v)
        if v < lo or v > hi or ((v - lo) % step) != 0:
            return REASON_ADD.format(lo=f"{lo:.2f}", hi=f"{hi:.2f}", kind=category.lower())
    return None


def _frozen(complete_set):
    order = getattr(complete_set, "order", None) if complete_set.order_id else None
    return bool(order is not None and getattr(order, "payment_status", "UNPAID") != "UNPAID"
                and complete_set.price_snapshot)


def _has_non_rx_shortcut_conflict(complete_set):
    """True when a CompleteSet carries Rx, upload, prism, or legacy lens config
    incompatible with non-Rx direct-buy shortcuts (sunglasses or clip-on)."""
    from lens_workflow.pricing import _has_prism_row

    if (
        getattr(complete_set, "prescription_id", None) is not None
        or getattr(complete_set, "prescription", None) is not None
    ):
        return True
    if (
        getattr(complete_set, "prescription_upload_id", None) is not None
        or getattr(complete_set, "prescription_upload", None) is not None
    ):
        return True
    if _has_prism_row(complete_set):
        return True
    if any(
        getattr(complete_set, field, None) is not None
        for field in (
            "lens_type_id", "function_path_id", "tint_type_id",
            "index_option_id", "color_option_id", "reader_strength_id",
            "lens_type", "function_path", "tint_type",
            "index_option", "color_option", "reader_strength",
        )
    ):
        return True
    if (getattr(complete_set, "density", None) or "").strip():
        return True
    if getattr(complete_set, "pk", None) and complete_set.coatings.exists():
        return True
    return False


_has_non_rx_sunglasses_conflict = _has_non_rx_shortcut_conflict


def _frame_ctx(complete_set, cfg, rx, category):
    """Same FrameCtx the quote API builds (total PD from the prescription,
    size label of the frame); None when the PD bump is off."""
    if category == E.NON_RX or not E.pd_bump_cfg(cfg).get("enabled"):
        return None
    pd = letter_size = None
    if rx is not None:
        r, l = _d(getattr(rx, "pd_r", None)), _d(getattr(rx, "pd_l", None))
        if r > 0 and l > 0:
            pd = r + l
    product = getattr(getattr(complete_set, "frame", None), "product", None)
    if product is not None:
        letter_size = product.letter_size
    return E.FrameCtx(pd=pd, letter_size=letter_size)


def price(complete_set):
    """→ dict(lens_price, prism_price, items, snapshot fields). Raises LensUnavailable."""
    if _frozen(complete_set):
        snap = complete_set.price_snapshot
        return {"lens_price": Decimal(snap["unit_price"]), "frozen": True, "snapshot": snap,
                "items": snap.get("items") or []}
    try:
        cfg = C.get_config()
        category, sel, extra = selection_from_json(complete_set.lens_selection, cfg)
        addon_rows = A.resolve_addons(extra["addon_coatings"], cfg, category)[1]
    except (E.SelectionError, ValueError, TypeError) as exc:
        raise LensUnavailable(f"Invalid lens selection: {exc}")

    product_category = _product_category_of(complete_set)
    if extra.get("non_rx_sunglasses"):
        if product_category != "sunglasses":
            raise LensUnavailable(REASON_NON_RX_SUNGLASSES_ONLY)
        if _has_non_rx_sunglasses_conflict(complete_set):
            raise LensUnavailable(REASON_NON_RX_SUNGLASSES_CONFLICT)
        frame = getattr(complete_set, "frame", None)
        if frame is None or not getattr(frame, "online", False) or (getattr(frame, "stock", 0) or 0) <= 0:
            raise LensUnavailable(REASON_FRAME_UNAVAILABLE)
        version = store.active_version()
        unit = Decimal("0.00")
        label = "Non-prescription Sun Lenses"
        items = [{"component": "lens", "label": label, "price": 0.0, "tier": "included",
                  "lens_index": "", "free_upgrade": False}]
        snapshot = {
            "category": category,
            "non_rx_sunglasses": True,
            "line": "",
            "index": "",
            "charged_index": "",
            "free_upgrade": False,
            "unit_price": "0.00",
            "blocks": [],
            "selection": {"lens_type": "SUN", "tint": None, "color": None, "depth": None, "coating": "N"},
            "version_id": version.pk if version else None,
            "version_label": version.label if version else "",
            "computed_at": timezone.now().isoformat(),
            "items": items,
        }
        return {"lens_price": unit, "frozen": False, "snapshot": snapshot, "items": items,
                "version": version, "line": "", "pricing_rx": {}}

    if extra.get("non_rx_clipon"):
        if product_category != "clipon":
            raise LensUnavailable(REASON_NON_RX_CLIPON_ONLY)
        if _has_non_rx_shortcut_conflict(complete_set):
            raise LensUnavailable(REASON_NON_RX_CLIPON_CONFLICT)
        frame = getattr(complete_set, "frame", None)
        if frame is None or not getattr(frame, "online", False) or (getattr(frame, "stock", 0) or 0) <= 0:
            raise LensUnavailable(REASON_FRAME_UNAVAILABLE)

    if product_category == "sunglasses":
        if category == E.READERS or (sel is not None and sel.lens_type != "SUN"):
            raise LensUnavailable(REASON_SUNGLASSES_SUN_ONLY)

    version = store.active_version()
    if version is None:
        raise LensUnavailable(REASON_NO_TABLE)
    catalog = store.catalog_for(version)
    rx = complete_set.prescription if complete_set.prescription_id else None

    if category == E.READERS:
        try:
            opts = E.quote_reader(catalog, cfg, extra["power"])
        except E.SelectionError as exc:
            raise LensUnavailable(str(exc))
        want_line = extra["line"] or cfg.get("reader_line", "economic")
        hit = next((o for o in opts if o["coating"] == extra["coating"] and o["line"] == want_line), None)
        if hit is None:
            raise LensUnavailable(REASON_GONE)
        unit = hit["price"]
        label = f"Readers +{extra['power']} / {hit['display_name']} · Index {display_index(str(hit['index']))} / {hit['label']}"
        snapshot = {"category": category, "line": hit["line"], "index": str(hit["index"]),
                    "charged_index": str(hit["charged_index"]), "unit_price": str(unit),
                    "blocks": [hit["block"]], "power": str(extra["power"]), "coating": hit["coating"]}
        pricing_rx = {"reader_power": str(extra["power"]), "table": cfg.get("reader_rx_type")}
        line_code = hit["line"]
    else:
        if category != E.NON_RX:
            if rx is None:
                raise LensUnavailable(REASON_NEED_RX)
            bad_add = check_add(cfg, category, rx.add_r, rx.add_l)
            if bad_add:
                raise LensUnavailable(bad_add)
            od, os_ = eyes_from_prescription(rx)
        else:
            od, os_ = E.EyeRx(), E.EyeRx()
        q = E.quote(catalog, cfg, category, od, os_, sel, coating_deltas=False,
                    ctx=_frame_ctx(complete_set, cfg, rx, category))
        if q.blocked_reason:
            raise LensUnavailable(q.blocked_reason)
        if extra.get("non_rx_clipon"):
            if not q.cards:
                raise LensUnavailable(E.REASON_NO_RX)
            card = q.cards[0]
            opt = card.recommended
        else:
            card = q.card(extra["line"])
            opt = card.option(extra["index"]) if card else None
            if opt is None:
                raise LensUnavailable(REASON_GONE if q.cards else E.REASON_NO_RX)
        unit = opt.price
        bits = [f"{card.display_name} · Index {opt.index}"]
        bits.append(cfg["lens_type_labels"].get(sel.lens_type, sel.lens_type))
        if sel.tint:
            bits.append(cfg["tint_labels"].get(sel.tint, sel.tint))
        if sel.color:
            bits.append(cfg["color_labels"].get(sel.color, sel.color))
        if sel.depth:
            bits.append(f"{sel.depth}%")
        if sel.coating == "BLUE":
            bits.append(cfg["coating_labels"]["BLUE"])
        if opt.free_upgrade:
            bits[0] += f" (free upgrade from {opt.charged_index})"
        label = " / ".join(bits)
        snapshot = {"category": category, "line": card.line, "index": str(opt.index),
                    "charged_index": str(opt.charged_index), "free_upgrade": opt.free_upgrade,
                    "unit_price": str(unit), "blocks": opt.blocks,
                    "eye_prices": {k: str(v) for k, v in opt.eye_prices.items()},
                    "recommended_index": str(card.recommended_index),
                    "selection": sel.as_dict(), "material": opt.material,
                    "custom_price": opt.custom}
        if extra.get("non_rx_clipon"):
            snapshot["non_rx_clipon"] = True
        pricing_rx = {k: v.as_dict() for k, v in q.eyes.items()}
        line_code = card.line

    base_unit = unit
    if addon_rows:
        addon_sum = A.addon_total(addon_rows)
        unit = base_unit + addon_sum
        snapshot.update({"base_unit_price": str(base_unit), "addon_total": str(addon_sum),
                         "addon_coatings": A.addon_snapshot(addon_rows), "unit_price": str(unit)})
    items = [{"component": "lens", "label": label, "price": float(base_unit), "tier": line_code,
              "lens_index": snapshot["index"], "free_upgrade": bool(snapshot.get("free_upgrade"))}]
    items += A.addon_items(addon_rows)
    snapshot.update({"version_id": version.pk, "version_label": version.label,
                     "computed_at": timezone.now().isoformat(), "items": items})
    return {"lens_price": unit, "frozen": False, "snapshot": snapshot, "items": items,
            "version": version, "line": line_code, "pricing_rx": pricing_rx}


def apply_snapshot(complete_set, result):
    """Copy the pricing result onto the instance (saved by the caller)."""
    if result.get("frozen"):
        return
    complete_set.price_version = result["version"]
    complete_set.lens_line = result["line"]
    complete_set.pricing_rx = result["pricing_rx"]
    complete_set.price_snapshot = result["snapshot"]
