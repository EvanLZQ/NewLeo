"""Storefront endpoints for lens pricing v2 (all under /api/lens-workflow/v2/).

    GET  config/        categories, ADD / reader ranges, labels, swatches, lines
    POST selections/    every lens choice that at least one line can make for
                        this prescription (drives the Lens Type / tint / colour /
                        depth / coating steps — §3.4)
    POST quote/         line cards for one full choice (§1.3–1.4)
    POST reader-quote/  the Readers price buttons for one power (§1.6)

Prices here are informative; checkout re-prices server-side
(lens_workflow.pricing_v2.cart) and ignores any client price.
"""
from decimal import Decimal, InvalidOperation

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import addons as A
from . import config as C
from . import engine as E
from . import store
from .cart import REASON_SUNGLASSES_SUN_ONLY, check_add


def _resolve_product_category(data):
    """Resolve product category from optional sku (authoritative DB lookup) or
    product_category. Missing/unknown values default to 'optical'."""
    sku = (data.get("sku") or "").strip() if isinstance(data.get("sku"), str) else ""
    if sku:
        from Product.models import ProductInstance
        inst = ProductInstance.objects.select_related("product").filter(sku=sku).first()
        if inst is not None and inst.product_id:
            raw = (inst.product.category or "").strip().lower()
            return raw if raw in ("optical", "sunglasses", "clipon") else "optical"
    raw = (
        (data.get("product_category") or "").strip().lower()
        if isinstance(data.get("product_category"), str)
        else ""
    )
    return raw if raw in ("optical", "sunglasses", "clipon") else "optical"


def _err(msg, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": msg}, status=code)


def _num(v, name):
    if v in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise E.SelectionError(f"{name} must be a number")


def _eye(d, side):
    d = d or {}
    axis = d.get("axis")
    try:
        axis = int(Decimal(str(axis))) if axis not in (None, "") else None
    except (InvalidOperation, ValueError):
        raise E.SelectionError(f"{side}.axis must be a number")
    add = _num(d.get("add"), f"{side}.add")
    return E.EyeRx(_num(d.get("sph"), f"{side}.sph"), _num(d.get("cyl"), f"{side}.cyl"), axis,
                   add if d.get("add") not in (None, "") else None), add


def _rx(data, cfg):
    cat = data.get("category")
    if cat not in (E.SV, E.BIFOCAL, E.PROGRESSIVE, E.NON_RX):
        raise E.SelectionError("category must be SINGLE_VISION, BIFOCAL, PROGRESSIVE or NON_RX")
    if cat == E.NON_RX:
        return cat, E.EyeRx(), E.EyeRx()
    if not data.get("od") or not data.get("os"):
        raise E.SelectionError("od and os are required")
    od, add_r = _eye(data["od"], "od")
    os_, add_l = _eye(data["os"], "os")
    bad = check_add(cfg, cat, add_r, add_l)
    if bad:
        raise E.SelectionError(bad)
    return cat, od, os_


def _pd_value(v):
    """A PD in mm, or None when absent / not a positive number."""
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and 0 < d <= 200 else None   # bounded: no Decimal overflow later


def _total_pd(data):
    """Total PD from the optional `pd` (single PD as given, or the total) or
    od.pd + os.pd (dual PD: only when both sides are valid; a lone side is no PD).
    None when the request carries no PD. Never an error: a bad PD only
    disables the optional PD bump."""
    pd = _pd_value(data.get("pd"))
    if pd is not None:
        return pd
    right = _pd_value((data.get("od") or {}).get("pd")) if isinstance(data.get("od"), dict) else None
    left = _pd_value((data.get("os") or {}).get("pd")) if isinstance(data.get("os"), dict) else None
    if right is not None and left is not None:
        return right + left
    return None


def _product_id(v):
    """A positive integer id, or None (booleans, fractions, <= 0, junk)."""
    if isinstance(v, bool) or v in (None, ""):
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d != d.to_integral_value() or d <= 0 or d > 2**31 - 1:
        return None
    return int(d)


def _sku(v):
    """The frame SKU (the cart resolves the frame by it), or None."""
    return v.strip() if isinstance(v, str) and 0 < len(v.strip()) <= 20 else None


def _letter_size(data):
    """Size label (letter_size) of the optional frame, or None when absent /
    unknown / malformed / unlabelled. Resolved like the cart: the frame of `sku`
    when it resolves, else `product_id` (ProductInfo id), else `model_number`
    (as the storefront does). A value that finds nothing is skipped."""
    from Product.models import ProductInfo, ProductInstance
    pid, sku, model = _product_id(data.get("product_id")), _sku(data.get("sku")), data.get("model_number")
    p = None
    if sku:
        frame = ProductInstance.objects.select_related("product").filter(sku=sku).first()
        if frame is not None:
            # An existing sku decides the frame, even with no linked product
            # (unlabelled, like the cart): never fall back to product_id/model.
            return frame.product.letter_size if frame.product_id else None
    if p is None and pid is not None:
        p = ProductInfo.objects.filter(pk=pid).first()
    if p is None and model not in (None, "") and isinstance(model, (str, int)) and not isinstance(model, bool):
        p = ProductInfo.objects.current(str(model))
    return p.letter_size if p else None


def _frame_ctx(data, cfg):
    """FrameCtx for the PD bump; looked up only when the switch is on."""
    if not E.pd_bump_cfg(cfg).get("enabled"):
        return None
    return E.FrameCtx(pd=_total_pd(data), letter_size=_letter_size(data))


def _catalog():
    v = store.active_version()
    return (store.catalog_for(v), v) if v else (None, None)


def _swatch(cfg, sel_tint, color, depth):
    fam = sel_tint
    pattern = cfg["swatches"].get(fam)
    if not pattern:
        return None
    alias = (cfg.get("swatch_color_alias", {}).get(color) or {}).get(fam, color)
    return pattern.format(color=alias, depth=depth or 50)


def _add_union(cfg):
    ranges = [C.add_range(cfg, c) for c in cfg["add_required_categories"]]
    ranges = [r for r in ranges if r]
    if not ranges:
        return None
    return {"min": f"{min(r[0] for r in ranges):.2f}", "max": f"{max(r[1] for r in ranges):.2f}",
            "step": f"{ranges[0][2]:.2f}", "required_for": cfg["add_required_categories"]}


def _addons_in(request, cfg, category):
    """(codes, total Decimal) of the optional `addon_coatings` of a quote request."""
    codes, rows = A.resolve_addons(request.data.get("addon_coatings"), cfg, category)
    return codes, A.addon_total(rows)


def _decorate(opt, total):
    """Add addon_total / grand_total (sheet price + add-ons) to a priced option dict."""
    opt["addon_total"] = f"{total:.2f}"
    opt["grand_total"] = f"{Decimal(opt['price']) + total:.2f}"


def _decorate_quote(out, codes, total):
    out["addon_coatings"] = codes
    out["addon_total"] = f"{total:.2f}"
    for card in out.get("cards", []):
        for o in [card["recommended"], *card["folded"], *card["options"]]:
            _decorate(o, total)


class ConfigView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        cfg = C.get_config()
        cat, v = _catalog()
        paid, included = A.addon_catalog(cfg)
        return Response({
            "addon_coatings_enabled": bool(cfg.get("addon_coatings_enabled")),
            "addon_coatings_readers": bool(cfg.get("addon_coatings_readers", True)),
            "addon_coatings_non_rx": bool(cfg.get("addon_coatings_non_rx", True)),
            "show_included_coatings": bool(cfg.get("show_included_coatings", True)),
            "addon_coatings": paid, "included_coatings": included,
            "pricing_active": v is not None,
            "price_version": {"id": v.pk, "label": v.label} if v else None,
            "categories": cfg["categories"],
            # add: the widest range (for one shared prescription form); add_ranges:
            # per category, checked again when pricing.
            "add": _add_union(cfg),
            "add_ranges": {cat_code: {"min": f"{r[0]:.2f}", "max": f"{r[1]:.2f}", "step": f"{r[2]:.2f}"}
                           for cat_code in cfg["add_required_categories"]
                           for r in [C.add_range(cfg, cat_code)] if r},
            "readers": {"min": cfg["reader_min"], "max": cfg["reader_max"], "step": cfg["reader_step"],
                        "powers": [str(p) for p in E.reader_powers(cfg)],
                        "coatings": cfg["reader_coatings"]},
            "max_cyl": cfg["max_cyl"],
            "lens_type_labels": cfg["lens_type_labels"], "tint_labels": cfg["tint_labels"],
            "coating_labels": cfg["coating_labels"], "color_labels": cfg["color_labels"],
            "depths": cfg["depths"],
            "lines": [{"code": x.code, "display_name": x.display_name, "description": x.description}
                      for x in (cat.lines if cat else [])],
        })


class SelectionsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        cfg = C.get_config()
        catalog, v = _catalog()
        if catalog is None:
            return _err("Lens prices are being updated. Please try again in a few minutes.", 503)
        try:
            cat, od, os_ = _rx(request.data, cfg)
        except E.SelectionError as exc:
            return _err(str(exc))
        eyes = E.make_eyes(cat, od, os_)
        blocked = cat != E.NON_RX and E.over_max_cyl(cfg, od, os_)
        found = {} if blocked else E.available_selections(catalog, cfg, cat, od, os_)
        if _resolve_product_category(request.data) == "sunglasses":
            found = {sel: lines for sel, lines in found.items() if sel.lens_type == "SUN"}
        rows = []
        for sel, lines in sorted(found.items(), key=lambda kv: (
                kv[0].lens_type, kv[0].tint, kv[0].color, kv[0].depth or 0, kv[0].coating)):
            d = sel.as_dict()
            d["lines"] = lines
            if sel.color:
                fam = sel.tint if sel.lens_type == "SUN" else "PHOTOCHROMIC"
                d["swatch"] = _swatch(cfg, fam, sel.color, sel.depth)
            rows.append(d)
        reason = None
        if blocked:
            reason = E.REASON_MAX_CYL.format(max_cyl=cfg["max_cyl"])
        elif not rows:
            reason = E.REASON_NO_RX
        return Response({"price_version": v.pk, "category": cat,
                         "pricing_rx": {k: e.as_dict() for k, e in eyes.items()},
                         "selections": rows, "unavailable_reason": reason})


class QuoteView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        cfg = C.get_config()
        catalog, v = _catalog()
        if catalog is None:
            return _err("Lens prices are being updated. Please try again in a few minutes.", 503)
        try:
            cat, od, os_ = _rx(request.data, cfg)
            s = request.data.get("selection") or {}
            depth = s.get("depth")
            sel = E.Selection(lens_type=s.get("lens_type") or "", tint=s.get("tint") or "",
                              color=s.get("color") or "",
                              depth=int(depth) if depth not in (None, "") else None,
                              coating=s.get("coating") or "N")
            if _resolve_product_category(request.data) == "sunglasses" and sel.lens_type != "SUN":
                return _err(REASON_SUNGLASSES_SUN_ONLY)
            q = E.quote(catalog, cfg, cat, od, os_, sel, ctx=_frame_ctx(request.data, cfg))
            codes, total = _addons_in(request, cfg, cat)
        except (E.SelectionError, ValueError) as exc:
            return _err(str(exc))
        out = q.as_dict()
        _decorate_quote(out, codes, total)
        out["price_version"] = v.pk
        return Response(out)


class ReaderQuoteView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        cfg = C.get_config()
        catalog, v = _catalog()
        if catalog is None:
            return _err("Lens prices are being updated. Please try again in a few minutes.", 503)
        if _resolve_product_category(request.data) == "sunglasses":
            return _err(REASON_SUNGLASSES_SUN_ONLY)
        try:
            opts = E.quote_reader(catalog, cfg, _num(request.data.get("power"), "power"))
        except E.SelectionError as exc:
            return _err(str(exc))
        try:
            codes, total = _addons_in(request, cfg, E.READERS)
        except E.SelectionError as exc:
            return _err(str(exc))
        options = [{"coating": o["coating"], "label": o["label"], "price": str(o["price"]),
                    "line": o["line"], "display_name": o["display_name"], "index": str(o["index"]),
                    "charged_index": str(o["charged_index"]), "rationale": o["rationale"]}
                   for o in opts]
        for o in options:
            _decorate(o, total)
        return Response({
            "price_version": v.pk, "power": str(E.Q(request.data.get("power"))),
            "addon_coatings": codes, "addon_total": f"{total:.2f}", "options": options,
        })
