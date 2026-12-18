"""Lens pricing rules (round 3 spec + boss files / decisions of 2026-11-29,
see R1-R9 in DEBATE.md).

Pure functions over a `Catalog` (parsed blocks of one price version) and a
config dict (config.get_config()). No database access, so every rule is
unit-tested directly.

Glossary
    Rx'        prescription after minus-cylinder transposition; used ONLY to
               classify and price (orders keep the original Rx, R2-17)
    rx_type    which table an eye uses: SV_NEAR / SV_FAR / BIFOCAL / PROGRESSIVE
    product    (line, rx_type, lens_type, colour group, depths, coating)
    m          steepest meridian = max(|S'|, |S' + C'|)
"""
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from . import config as C
from .sheet import SubRow

CENTS = Decimal("0.01")
Q = lambda v: Decimal(str(v)).quantize(CENTS, rounding=ROUND_HALF_UP)   # noqa: E731

SV = "SINGLE_VISION"
BIFOCAL = "BIFOCAL"
PROGRESSIVE = "PROGRESSIVE"
READERS = "READERS"
NON_RX = "NON_RX"
CATEGORIES = (SV, BIFOCAL, PROGRESSIVE, READERS, NON_RX)

REASON_NO_RX = "This prescription can't be ordered online right now. Please contact us and we'll help."
REASON_MAX_CYL = "Max CYL is {max_cyl}D"


class SelectionError(ValueError):
    """The request itself is invalid (unknown code, missing step)."""


# ── catalog ──────────────────────────────────────────────────────────────────

@dataclass
class Fit:
    price: Decimal
    label: str              # sheet label of the row whose range holds m, or None
    upgrade_to: Decimal
    if_unavailable: Decimal
    rationale: str
    row: int
    custom: bool            # stock-lens rule moved the price to the next band


def stock_rule_triggers(rule, eye):
    """25-degree rule (boss 2026-11-29) on |S'| / |C'| of one eye."""
    mode = rule.get("mode", "exact")
    if mode == "quarter_step":
        return any((v % Decimal("0.5")) == Decimal("0.25") for v in (eye.s, eye.c))
    trig = {Q(x) for x in rule.get("trigger_abs", ["0.25"])}
    return eye.s in trig or eye.c in trig


@dataclass
class Block:
    id: object
    line: str
    sheet: str
    source_row: int
    position: int
    rx_type: str
    lens_type: str
    color_group: str
    colors: list
    is_generic_color: bool
    depths: list
    coating: str
    lens_index: Decimal
    material: str
    rows: list            # [SubRow]
    grid: dict            # (|S|, |C|) -> Decimal (v2 only)
    rationale: str = ""

    def price(self, s, c):
        return self.grid.get((Q(s), Q(c)))

    def limitation_ok(self, s, c):
        return any(r.limitation_ok(s, c) for r in self.rows)

    def label_for(self, m, s, c):
        """Label of the first sub-row whose steep range holds m and whose
        Limitation holds (Q13=A: the range only picks the label)."""
        for r in self.rows:
            if r.steep_min <= m <= r.steep_max and r.limitation_ok(s, c):
                return r.label, r.upgrade_to
        return None, None

    def steep_covers(self, m):
        return any(r.steep_min <= m <= r.steep_max for r in self.rows)

    @property
    def is_v3(self):
        return any(r.is_v3 for r in self.rows)

    @property
    def delivered_index(self):
        """1.50 rows marked "Free Upgrade to 1.56" are always made in 1.56."""
        return next((r.upgrade_to for r in self.rows if r.label == C.LABEL_FREE_UPGRADE and r.upgrade_to),
                    self.lens_index)

    def evaluate(self, eye, cfg, force_custom=False):
        """Fit for one eye, or None when this index cannot be made for it.

        v3 (R2/R3): a row fits when S' is in its sphere range, its
        limitations hold (absolute values; "if S positive" limits only when
        S' > 0), the eye's ADD is in its ADD range and the eye's cylinder band
        has a price. The label comes from a fitting row whose steep-meridian
        range holds m. 80% gray/brown stock rows apply stock_quarter_rule."""
        if not self.is_v3:
            return self._evaluate_v2(eye, cfg)
        enforce = bool(cfg.get("enforce_limitation", True))
        fitting = []
        for r in self.rows:
            if not r.sphere_ok(eye.sph):
                continue
            if enforce:
                if not r.limitation_ok(eye.s, eye.c):
                    continue
                if r.plus_only and eye.sph > 0 and (eye.s > r.plus_only["s_max"] or eye.c > r.plus_only["c_max"]):
                    continue
            if r.add_min is not None and eye.add is not None and not (r.add_min <= eye.add <= r.add_max):
                continue
            band = r.band_of(eye.c)
            if band is None or r.bands[band][2] is None:
                continue
            fitting.append((r, band))
        if not fitting:
            return None
        labelled = [(r, b) for r, b in fitting if r.covers(eye.m)]
        row, band = labelled[0] if labelled else fitting[0]
        price = row.bands[band][2]
        custom = False
        rule = cfg.get("stock_quarter_rule") or {}
        if row.stock_quarter and rule.get("enabled", True) and band == int(rule.get("from_band", 0)):
            if force_custom or stock_rule_triggers(rule, eye):
                to = int(rule.get("to_band", 1))
                if to < len(row.bands) and row.bands[to][2] is not None:
                    price, custom = row.bands[to][2], True
        label = row.label if labelled else None
        return Fit(price=price, label=label, upgrade_to=row.upgrade_to if labelled else None,
                   if_unavailable=row.if_unavailable if labelled else None,
                   rationale=row.rationale if labelled else "", row=row.row, custom=custom)

    def _evaluate_v2(self, eye, cfg):
        p = self.price(eye.s, eye.c)
        if p is None:
            return None
        enforce = bool(cfg.get("enforce_limitation", True))
        if enforce and not self.limitation_ok(eye.s, eye.c):
            return None
        label, upgrade_to = self.label_for(eye.m, eye.s, eye.c)
        if not enforce and label is None:
            for r in self.rows:
                if r.steep_min <= eye.m <= r.steep_max:
                    label, upgrade_to = r.label, r.upgrade_to
                    break
        return Fit(price=p, label=label, upgrade_to=upgrade_to, if_unavailable=None,
                   rationale=self.rationale if label else "", row=0, custom=False)

    def ref(self):
        return {"block_id": self.id, "sheet": self.sheet, "row": self.source_row,
                "index": str(self.lens_index), "line": self.line}


def block_from_parsed(pb, id=None):
    grid = {k: v for k, v in pb.grid.items() if not (isinstance(k[0], str) and "~" in k[0])}
    return Block(id=id, line=pb.line, sheet=pb.sheet, source_row=pb.source_row, position=pb.position,
                 rx_type=pb.rx_type, lens_type=pb.lens_type, color_group=pb.color_group,
                 colors=list(pb.colors), is_generic_color=pb.is_generic_color, depths=list(pb.depths),
                 coating=pb.coating, lens_index=pb.lens_index, material=pb.material,
                 rows=list(pb.rows), grid=grid, rationale=pb.rationale)


def block_from_row(row):
    grid = {}
    for k, v in (row.grid or {}).items():
        s, c = k.split("|")
        if "~" in s:            # v3: report-only "range|band" keys; rows hold the prices
            continue
        grid[(Q(s), Q(c))] = Decimal(v)
    return Block(id=row.id, line=row.line.code, sheet=row.sheet, source_row=row.source_row,
                 position=row.position, rx_type=row.rx_type, lens_type=row.lens_type,
                 color_group=row.color_group, colors=list(row.colors or []),
                 is_generic_color=row.is_generic_color, depths=list(row.depths or []),
                 coating=row.coating, lens_index=Decimal(row.lens_index), material=row.material,
                 rows=[SubRow.from_dict(d) for d in (row.rows or [])], grid=grid,
                 rationale=row.rationale or "")


@dataclass
class Line:
    code: str
    display_name: str
    sort_order: int = 0
    description: str = ""


class Catalog:
    """All blocks of one price version, indexed for lookup."""

    def __init__(self, blocks, lines, version_id=None, version_label=""):
        self.version_id = version_id
        self.version_label = version_label
        self.lines = sorted(lines, key=lambda x: (x.sort_order, x.code))
        self.line_by_code = {x.code: x for x in self.lines}
        self.blocks = [b for b in blocks if b.line in self.line_by_code]
        self._by = defaultdict(list)
        for b in self.blocks:
            self._by[(b.line, b.rx_type, b.lens_type, b.coating)].append(b)

    def candidates(self, line, rx_type, lens_type, coating):
        return self._by.get((line, rx_type, lens_type, coating), [])


# ── prescription ─────────────────────────────────────────────────────────────

@dataclass
class EyeRx:
    sph: Decimal = Decimal("0")
    cyl: Decimal = Decimal("0")
    axis: int = None
    add: Decimal = None


@dataclass
class PricingEye:
    sph: Decimal          # S' (minus-cyl form)
    cyl: Decimal          # C' (<= 0)
    axis: int
    s: Decimal            # |S'|
    c: Decimal            # |C'|
    m: Decimal            # steepest meridian
    rx_type: str
    add: Decimal = None   # bifocal / progressive only

    def as_dict(self):
        d = {"sph": str(self.sph), "cyl": str(self.cyl), "axis": self.axis,
             "steep_meridian": str(self.m), "table": self.rx_type}
        if self.add is not None:
            d["add"] = str(self.add)
        return d


def transpose(eye):
    """Plus-cylinder → minus-cylinder (R2-17). S'=S+C, C'=-C, axis ±90."""
    s, c = Q(eye.sph or 0), Q(eye.cyl or 0)
    axis = eye.axis
    if c > 0:
        s, c = Q(s + c), Q(-c)
        if axis is not None:
            axis = ((int(axis) + 90 - 1) % 180) + 1
    return s, c, axis


def pricing_eye(eye, category):
    s, c, axis = transpose(eye)
    if category in (SV, NON_RX, READERS):
        # S' > 0 → farsighted table; S' <= 0 (incl. plano with cylinder) →
        # nearsighted. Mixed astigmatism (S'>0, S'+C'<0) → farsighted (Q1=A).
        rx_type = "SV_FAR" if s > 0 else "SV_NEAR"
    elif category == BIFOCAL:
        rx_type = "BIFOCAL"
    elif category == PROGRESSIVE:
        rx_type = "PROGRESSIVE"
    else:
        raise SelectionError(f"unknown category {category}")
    m = max(abs(s), abs(s + c))
    add = Q(eye.add) if eye.add is not None and category in (BIFOCAL, PROGRESSIVE) else None
    return PricingEye(sph=s, cyl=c, axis=axis, s=abs(s), c=abs(c), m=Q(m), rx_type=rx_type, add=add)


# ── selection → blocks ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Selection:
    lens_type: str              # CLEAR / PHOTOCHROMIC / SUN
    tint: str = ""              # SOLID / GRADIENT / POLARIZED / MIRRORED (SUN only)
    color: str = ""             # colour code (PHOTOCHROMIC, SUN)
    depth: int = None           # 30 / 50 / 80 (SOLID, GRADIENT)
    coating: str = "N"          # N / BLUE (POLARIZED / MIRRORED imply their own)

    @property
    def sheet_coating(self):
        if self.tint in ("POLARIZED", "MIRRORED"):
            return self.tint
        return self.coating or "N"

    def as_dict(self):
        return {"lens_type": self.lens_type, "tint": self.tint or None, "color": self.color or None,
                "depth": self.depth, "coating": self.coating or "N"}


def validate_selection(sel):
    if sel.lens_type not in ("CLEAR", "PHOTOCHROMIC", "SUN"):
        raise SelectionError("lens_type must be CLEAR, PHOTOCHROMIC or SUN")
    if sel.lens_type == "SUN":
        if sel.tint not in ("SOLID", "GRADIENT", "POLARIZED", "MIRRORED"):
            raise SelectionError("tint must be SOLID, GRADIENT, POLARIZED or MIRRORED for SUN")
        if not sel.color:
            raise SelectionError("color is required")
        if sel.tint in ("SOLID", "GRADIENT") and sel.depth is None:
            raise SelectionError("depth is required for solid and gradient tints")
        if sel.tint in ("POLARIZED", "MIRRORED") and (sel.coating or "N") != "N":
            raise SelectionError("polarized / mirrored lenses take no extra coating")
    elif sel.lens_type == "PHOTOCHROMIC":
        if not sel.color:
            raise SelectionError("color is required")
    if (sel.coating or "N") not in ("N", "BLUE"):
        raise SelectionError("coating must be N or BLUE")


def product_blocks(catalog, cfg, line, rx_type, sel):
    """Blocks (one per index) that price `sel` for one eye table.

    Colour priority (R2-3(b), 8(c)): if any non-generic block of the product
    lists the colour at this depth, only those blocks are used; the generic
    "Sun & Tint Colors" blocks are a fallback. Gradient at a depth in
    gradient_ignore_dedicated_depths skips the dedicated blocks (boss Q3
    default: 80% gray/brown gradient = general price)."""
    found = []
    for b in catalog.candidates(line, rx_type, sel.lens_type, sel.sheet_coating):
        if sel.lens_type == "CLEAR":
            if b.colors:
                continue
        elif sel.color not in b.colors:
            continue
        if sel.lens_type == "SUN" and sel.tint in ("SOLID", "GRADIENT"):
            if sel.depth not in b.depths:
                continue
        elif b.depths:
            continue
        excl = (cfg.get("color_group_exclusions") or {}).get(b.color_group) or {}
        if sel.depth is not None and sel.color in (excl.get(str(sel.depth)) or []):
            continue
        found.append(b)
    if sel.lens_type == "SUN" and sel.tint == "GRADIENT":
        if not cfg.get("gradient_enabled", True):
            return {}
        if sel.depth in (cfg.get("gradient_ignore_dedicated_depths") or []):
            generic = [b for b in found if b.is_generic_color]
            if generic:
                found = generic
    dedicated = [b for b in found if not b.is_generic_color]
    if dedicated:
        found = dedicated
    out = {}
    for b in sorted(found, key=lambda x: (x.position,)):
        out.setdefault(b.lens_index, b)
    return out


# ── one eye ──────────────────────────────────────────────────────────────────

RECOMMENDABLE = (C.LABEL_RECOMMENDED, C.LABEL_FREE_UPGRADE)
# Labels whose sheet rationale argues FOR the index. An AVAILABLE row's
# rationale is a reason NOT to pick it ("Upgrade yields little visual
# thinning; unnecessary extra expense", "Index 1.56 hits its power ceiling").
_POSITIVE_LABELS = RECOMMENDABLE + (C.LABEL_RECOMMENDED_IF_UNAVAILABLE,)


# The price file carries this sentence as the RECOMMENDED rationale of every
# Premium row. Leon 2026-12-17 ("不写了"): Elite shows no such text, so it is
# dropped from what the API returns (the stored sheet text is left as imported).
_RETIRED_RATIONALES = {
    "Conant® branded lenses feature premium hard multi-coating, strict quality checks "
    "and more reliable optical performance for long-term use."}


def public_rationale(text):
    t = " ".join((text or "").split())
    return "" if t in _RETIRED_RATIONALES else (text or "")


def block_positive_rationale(block):
    """The block's own "why choose this index" text: that of its
    Recommended / Free-Upgrade row (the sheet gives each index one), or ""
    when it has none -- never a rationale of an Available row."""
    if not block.is_v3:
        return block.rationale or ""
    for r in block.rows:
        if r.label in _POSITIVE_LABELS and r.rationale:
            return r.rationale
    return ""


def recommended_rationale(*options):
    """Rationale for an option shown as RECOMMENDED: from an eye whose row is
    itself positive, else the block's positive text. A fallback target (e.g.
    1.60 promoted because the usual index is not made for this tint /
    progressive) can sit on an Available row; its "upgrade is not worth it"
    reason must not be shown under a Recommended badge."""
    for o in options:
        if o.label in _POSITIVE_LABELS and o.rationale:
            return o.rationale
    return block_positive_rationale(options[0].block)


@dataclass
class EyeOption:
    index: Decimal          # index sold (the price row); 1.50 for a free upgrade
    price: Decimal
    label: str              # RECOMMENDED / AVAILABLE / FREE_UPGRADE / None (range does not hold m)
    upgrade_to: Decimal
    block: Block
    rationale: str = ""
    custom: bool = False
    if_unavailable: Decimal = None

    @property
    def delivered(self):
        return self.block.delivered_index


def eye_options(blocks, eye, cfg, force_custom=False):
    """index → EyeOption for every index this eye can buy (R2, R3)."""
    out = {}
    for idx, b in blocks.items():
        f = b.evaluate(eye, cfg, force_custom=force_custom)
        if f is None:
            continue
        out[idx] = EyeOption(idx, f.price, f.label, f.upgrade_to, b, f.rationale, f.custom, f.if_unavailable)
    # "Recommended when 1.74 not available": Recommended only when the named
    # index cannot be made for this eye (not priced, outside its limits, or
    # not offered for this product at all).
    for o in out.values():
        if o.label == C.LABEL_RECOMMENDED_IF_UNAVAILABLE:
            o.label = C.LABEL_AVAILABLE if o.if_unavailable in out else C.LABEL_RECOMMENDED
    return out


def _transmission_rank(cfg, delivered):
    order = [Q(x) for x in (cfg or C.DEFAULTS).get("transmission_order") or C.DEFAULTS["transmission_order"]]
    d = Q(delivered)
    return order.index(d) if d in order else len(order)


def recommendation_key(cfg, opt):
    """Sort key of a RECOMMENDABLE option (smaller wins). "transmission":
    light transmission of the index DELIVERED (1.50 > 1.60 > 1.56 > 1.67 >
    1.74), then the cheaper, then the lower index. "price": cheaper, then
    lower index (the earlier rule)."""
    if (cfg or {}).get("recommendation_strategy", "transmission") == "price":
        return (opt.price, opt.index)
    return (_transmission_rank(cfg, opt.delivered), opt.price, opt.index)


def eye_recommendation(blocks, opts, eye, cfg=None):
    """(index, how) for one eye (R4); how = "table" | "fallback"; None when
    this line cannot make a lens for the eye.

    R4.1 among the Recommended / Free-upgrade options whose range holds m,
    the one with the best light transmission (config recommendation_strategy;
    "price" = the cheapest). Available-only indexes are never candidates.
    R4.2 none: start at the lowest index with a Recommended row whose range
    holds m — or, when m falls in no Recommended range, the lowest index
    whose Recommended range starts above m ("next tier") — and go UP to the
    first index the eye can have, crossing range boundaries (deck slides
    28, 32). m above every Recommended range → this line has no lens."""
    if not opts:
        return None
    good = [o for o in opts.values() if o.label in RECOMMENDABLE]
    if good:
        return min(good, key=lambda o: recommendation_key(cfg, o)).index, "table"
    rec_rows = (C.LABEL_RECOMMENDED, C.LABEL_FREE_UPGRADE, C.LABEL_RECOMMENDED_IF_UNAVAILABLE)
    start = min((i for i, b in blocks.items()
                 if any(r.covers(eye.m) and r.label in rec_rows for r in b.rows)), default=None)
    if start is None:
        start = min((i for i, b in blocks.items()
                     if any(r.steep_min > eye.m and r.label in rec_rows for r in b.rows)), default=None)
    if start is None:
        return None
    up = sorted(i for i in opts if i >= start)
    return (up[0], "fallback") if up else None


# ── pair / card ──────────────────────────────────────────────────────────────

@dataclass
class CardOption:
    index: Decimal          # index the customer gets (1.56 for a free upgrade)
    price: Decimal
    material: str
    recommended: bool
    free_upgrade: bool
    charged_index: Decimal  # index whose price row is charged (1.50 for a free upgrade)
    blocks: list            # refs (od, os)
    eye_prices: dict
    label: str = ""         # RECOMMENDED / FREE_UPGRADE / AVAILABLE
    rationale: str = ""
    custom: bool = False    # an eye pays the stock-lens "next band" price
    coating_deltas: dict = field(default_factory=dict)   # {"BLUE": Decimal}

    def as_dict(self):
        return {"index": str(self.index), "price": str(self.price), "material": self.material,
                "recommended": self.recommended, "free_upgrade": self.free_upgrade,
                "charged_index": str(self.charged_index), "label": self.label,
                "rationale": public_rationale(self.rationale), "custom_price": self.custom,
                "coating_deltas": {k: str(v) for k, v in self.coating_deltas.items()},
                "blocks": self.blocks,
                "eye_prices": {k: str(v) for k, v in self.eye_prices.items()}}


@dataclass
class Card:
    line: str
    display_name: str
    description: str
    recommended_index: Decimal
    options: list           # [CardOption]: recommended first, then folded (ascending index)
    fallback: str = ""      # "" / "fallback" (R4.2) / "up" / "down" (pair could not share the index)
    priced: dict = field(default_factory=dict)   # delivered index → CardOption, every index both eyes can buy
    pd_bumped: bool = False  # recommendation moved one index up (large frame + narrow PD)

    @property
    def recommended(self):
        return self.options[0]

    @property
    def folded(self):
        return self.options[1:]

    def option(self, index):
        """Any index both eyes can buy (shown or not): the cart prices what
        the customer chose, e.g. an index picked before a coating change."""
        index = Q(index)
        return next((o for o in self.options if o.index == index), None) or self.priced.get(index)

    def as_dict(self):
        d = {"line": self.line, "display_name": self.display_name, "description": self.description,
             "recommended_index": str(self.recommended_index), "fallback": self.fallback or None,
             "recommended": self.recommended.as_dict(),
             "folded": [o.as_dict() for o in self.folded],
             "options": [o.as_dict() for o in self.options]}
        if self.pd_bumped:
            d["pd_bumped"] = True       # absent unless the switch moved the index
        return d


def _material(catalog, block, delivered):
    """Material of the index delivered (a free upgrade 1.50 → 1.56 is made in
    the 1.56 of the same product)."""
    if delivered == block.lens_index:
        return block.material
    for b in catalog.candidates(block.line, block.rx_type, block.lens_type, block.coating):
        if b.lens_index == delivered and b.color_group == block.color_group and b.depths == block.depths:
            return b.material
    return ""


def _pair_option(catalog, idx, o_od, o_os, recommended, label):
    a, b = o_od[idx], o_os[idx]
    if recommended:
        rationale = recommended_rationale(a, b)
    else:
        rationale = (a.rationale if a.label else "") or (b.rationale if b.label else "") or a.block.rationale
    delivered = a.delivered
    return CardOption(
        index=delivered, price=max(a.price, b.price), material=_material(catalog, a.block, delivered),
        recommended=recommended, free_upgrade=delivered != idx, charged_index=idx,
        blocks=[dict(a.block.ref(), eye="od"), dict(b.block.ref(), eye="os")],
        eye_prices={"od": a.price, "os": b.price},
        label=C.LABEL_FREE_UPGRADE if delivered != idx else label,
        rationale=rationale, custom=a.custom or b.custom)


def _per_eye(catalog, cfg, line, eyes, sel):
    force = bool(cfg.get("gradient_80gb_always_custom")) and sel.tint == "GRADIENT"
    out = {}
    for name, eye in eyes.items():
        blocks = product_blocks(catalog, cfg, line, eye.rx_type, sel)
        opts = eye_options(blocks, eye, cfg, force_custom=force)
        out[name] = (blocks, opts, eye_recommendation(blocks, opts, eye, cfg))
    return out


@dataclass
class FrameCtx:
    """Optional facts about the order for the PD bump (never needed to quote)."""
    pd: Decimal = None            # total PD: single PD as given, dual PD = pd_r + pd_l
    letter_size: str = None       # frame size label (ProductInfo.letter_size); None/blank = no label


def pd_bump_cfg(cfg):
    return {**C.DEFAULTS["pd_bump"], **((cfg or {}).get("pd_bump") or {})}


def pd_bump_applies(cfg, category, ctx):
    """Large frame + narrow PD (Leon 2026-12-17). Frame labelled L: bump when
    total PD <= max_pd_mm; M/S/XS/XL: never; no label (or unknown frame): PD
    alone. No PD, or a switch that is off: never."""
    b = pd_bump_cfg(cfg)
    if not b.get("enabled") or ctx is None or category not in (b.get("categories") or []):
        return False
    if ctx.pd is None:
        return False
    label = (ctx.letter_size or "").strip().upper()
    if label and label != "L":
        return False
    return ctx.pd <= Decimal(str(b["max_pd_mm"]))


def _bump_target(cfg, target, common):
    """The next index up in size order if both eyes can have it on this line,
    else the target (1.74 and unlisted indexes stay)."""
    order = [Q(x) for x in pd_bump_cfg(cfg)["index_order"]]
    if target not in order or order.index(target) + 1 >= len(order):
        return target
    nxt = order[order.index(target) + 1]
    return nxt if nxt in common else target


def _card_for_line(catalog, cfg, line, eyes, sel, category=None, ctx=None):
    per_eye = _per_eye(catalog, cfg, line.code, eyes, sel)
    if any(v[2] is None for v in per_eye.values()):
        return None
    (_, o_od, (r_od, how_od)), (_, o_os, (r_os, how_os)) = per_eye["od"], per_eye["os"]
    od, os_ = eyes["od"], eyes["os"]
    # R5 (11-15 answer Q2): the higher recommendation; equal meridians with
    # one eye near and one far → the farsighted eye's recommendation.
    if od.m == os_.m and od.rx_type != os_.rx_type and {od.rx_type, os_.rx_type} == {"SV_NEAR", "SV_FAR"}:
        target = r_od if od.rx_type == "SV_FAR" else r_os
    else:
        target = max(r_od, r_os)
    fallback = "fallback" if "fallback" in (how_od, how_os) else ""
    common = sorted(set(o_od) & set(o_os))
    if not common:
        return None
    if target not in common:
        up = [i for i in common if i > target]
        down = [i for i in common if i < target]
        target, fallback = (up[0], "up") if up else (down[-1], "down")
    bumped = False
    if pd_bump_applies(cfg, category, ctx):
        new = _bump_target(cfg, target, common)
        bumped, target = new != target, new

    rec = _pair_option(catalog, target, o_od, o_os, True, C.LABEL_RECOMMENDED)
    if bumped:
        rec.rationale = (PD_BUMP_RATIONALE if (ctx.letter_size or "").strip().upper() == "L"
                         else PD_BUMP_RATIONALE_PD_ONLY)
    priced = {}
    for i in common:
        opt = rec if i == target else _pair_option(catalog, i, o_od, o_os, False, "")
        if opt.index not in priced or opt.price < priced[opt.index].price or i == target:
            priced[opt.index] = opt
    # R6: folded = other indexes both eyes can buy whose range holds m for an
    # eye (Available, or a Recommended row that lost on price).
    folded = []
    for i in common:
        if line.code != "economic" or line.code not in (cfg.get("folded_lines") or []):
            break                     # R6 / deck slides 14-18: other indexes are Value Lens only
        if i == target or not (o_od[i].label or o_os[i].label):
            continue
        # One Recommended per line (deck slide 40): a Recommended row that lost
        # on price, or the other eye's recommendation, is shown as Available.
        opt = _pair_option(catalog, i, o_od, o_os, False, C.LABEL_AVAILABLE)
        if opt.index == rec.index:
            continue
        folded.append(opt)
    return Card(line=line.code, display_name=line.display_name, description=line.description,
                recommended_index=rec.index, options=[rec] + folded, fallback=fallback, priced=priced,
                pd_bumped=bumped)


def _add_coating_deltas(catalog, cfg, line, eyes, sel, card):
    """R7: price difference of each shown index with Blue Light Filtering
    (same line, index and cylinder band) — shown at the coating step."""
    if sel.coating != "N" or sel.tint in ("POLARIZED", "MIRRORED"):
        return
    blue = Selection(lens_type=sel.lens_type, tint=sel.tint, color=sel.color, depth=sel.depth, coating="BLUE")
    per_eye = _per_eye(catalog, cfg, line, eyes, blue)
    o_od, o_os = per_eye["od"][1], per_eye["os"][1]
    for opt in card.options:
        i = opt.charged_index
        if i in o_od and i in o_os:
            opt.coating_deltas["BLUE"] = max(o_od[i].price, o_os[i].price) - opt.price


@dataclass
class Quote:
    category: str
    selection: Selection
    eyes: dict              # name -> PricingEye
    cards: list = field(default_factory=list)
    blocked_reason: str = ""

    @property
    def available(self):
        return bool(self.cards) and not self.blocked_reason

    def card(self, line):
        return next((c for c in self.cards if c.line == line), None)

    def as_dict(self):
        return {
            "category": self.category, "selection": self.selection.as_dict() if self.selection else None,
            "pricing_rx": {k: v.as_dict() for k, v in self.eyes.items()},
            "cards": [c.as_dict() for c in self.cards],
            "available": self.available,
            "unavailable_reason": self.blocked_reason or (None if self.cards else REASON_NO_RX),
        }


def make_eyes(category, od, os_):
    if category == NON_RX:
        od = os_ = EyeRx()
    return {"od": pricing_eye(od, category), "os": pricing_eye(os_, category)}


def over_max_cyl(cfg, od, os_):
    lim = Decimal(str(cfg.get("max_cyl", "6.00")))
    return abs(Q(od.cyl or 0)) > lim or abs(Q(os_.cyl or 0)) > lim


PD_BUMP_RATIONALE = "A thinner index is suggested for a large frame with a narrow PD."
PD_BUMP_RATIONALE_PD_ONLY = "A thinner index is suggested for a narrow PD."   # unlabelled / unknown frame


def quote(catalog, cfg, category, od, os_, sel, coating_deltas=True, ctx=None):
    """Cards (one per line that can make this pair), R4-R7. `ctx` (FrameCtx)
    is optional; without it the result is the same as before the PD bump."""
    if category not in (SV, BIFOCAL, PROGRESSIVE, NON_RX):
        raise SelectionError("use quote_reader for READERS")
    validate_selection(sel)
    eyes = make_eyes(category, od, os_)
    q = Quote(category=category, selection=sel, eyes=eyes)
    if category != NON_RX and over_max_cyl(cfg, od, os_):
        q.blocked_reason = REASON_MAX_CYL.format(max_cyl=cfg.get("max_cyl", "6.00"))
        return q
    for line in catalog.lines:
        card = _card_for_line(catalog, cfg, line, eyes, sel, category, ctx)
        if card is not None:
            if coating_deltas:
                _add_coating_deltas(catalog, cfg, line.code, eyes, sel, card)
            q.cards.append(card)
    return q


# ── Readers ──────────────────────────────────────────────────────────────────

def reader_powers(cfg):
    return C.power_steps(cfg["reader_min"], cfg["reader_max"], cfg["reader_step"])


def quote_reader(catalog, cfg, power):
    """[{line, display_name, coating, label, price, index, charged_index,
    rationale, block}] for one power: S=+power, C=0 on the farsighted table
    of every active line (Edward 2026-11-29: Readers show Conant too),
    index picked by R4 and shown as the lens description."""
    power = Q(power)
    if power not in reader_powers(cfg):
        raise SelectionError(f"reader power must be one of {', '.join('+' + str(p) for p in reader_powers(cfg))}")
    eye = PricingEye(sph=power, cyl=Decimal("0"), axis=None, s=power, c=Decimal("0.00"), m=power,
                     rx_type=cfg.get("reader_rx_type", "SV_FAR"))
    out = []
    for line in catalog.lines:
        for coat in cfg["reader_coatings"]:
            sel = Selection(lens_type=cfg.get("reader_lens_type", "CLEAR"), coating=coat["code"])
            blocks = product_blocks(catalog, cfg, line.code, eye.rx_type, sel)
            opts = eye_options(blocks, eye, cfg)
            rec = eye_recommendation(blocks, opts, eye, cfg)
            if rec is None:
                continue
            o = opts[rec[0]]
            out.append({"coating": coat["code"], "label": coat["label"], "line": line.code,
                        "display_name": line.display_name, "price": o.price, "index": o.delivered,
                        "charged_index": o.index, "rationale": public_rationale(recommended_rationale(o)),
                        "block": o.block.ref()})
    return out


# ── step options (§3.4: only show what at least one line can price) ─────────

def selections_for(catalog, cfg, category):
    """Every concrete Selection the active table can describe for this
    category (before checking the prescription)."""
    rx_types = {SV: ("SV_NEAR", "SV_FAR"), NON_RX: ("SV_NEAR",), BIFOCAL: ("BIFOCAL",),
                PROGRESSIVE: ("PROGRESSIVE",)}[category]
    seen = set()
    for b in catalog.blocks:
        if b.rx_type not in rx_types:
            continue
        if b.lens_type == "CLEAR":
            if b.coating in ("N", "BLUE") and not b.colors:
                seen.add(Selection("CLEAR", coating=b.coating))
        elif b.lens_type == "PHOTOCHROMIC":
            if b.coating in ("N", "BLUE"):
                for col in b.colors:
                    seen.add(Selection("PHOTOCHROMIC", color=col, coating=b.coating))
        elif b.lens_type == "SUN":
            if b.coating in ("POLARIZED", "MIRRORED"):
                for col in b.colors:
                    seen.add(Selection("SUN", tint=b.coating, color=col))
            elif b.coating in ("N", "BLUE"):
                tints = ["SOLID"] + (["GRADIENT"] if cfg.get("gradient_enabled", True) else [])
                for col in b.colors:
                    for d in b.depths:
                        for t in tints:
                            seen.add(Selection("SUN", tint=t, color=col, depth=d, coating=b.coating))
    return seen


def available_selections(catalog, cfg, category, od, os_):
    """{Selection: [line codes]} for selections that give at least one card."""
    eyes = make_eyes(category, od, os_)
    if category != NON_RX and over_max_cyl(cfg, od, os_):
        return {}
    out = {}
    for sel in selections_for(catalog, cfg, category):
        lines = [ln.code for ln in catalog.lines if _card_for_line(catalog, cfg, ln, eyes, sel) is not None]
        if lines:
            out[sel] = lines
    return out
