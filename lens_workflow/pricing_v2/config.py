"""Every lens-pricing parameter that may change lives here.

`DEFAULTS` holds the shipped values. The single LensPricingSettings row in
the database (admin: Lens pricing settings) overrides them: its typed fields
for the common switches, and its `overrides` JSON for anything else in
DEFAULTS (same keys). Nothing in engine.py hard-codes a price, an index
bracket or a colour list; it reads them from the dict `get_config()` returns.

Business decisions recorded here:

* enforce_limitation=True   — boss, written answer Q3 (2026-11-15): the
  Limitation columns override the prices. A global switch because the
  boss may drop limitations later (meeting, not decided).
* Readers: every active line quotes (Edward 2026-11-29), Clear + Blue
  Light; range +0.25..+4.50 step 0.25 — written answer R2-5. `reader_line`
  only prices old cart items saved without a line.
* ADD per category (boss files 2026-11-29 + written answer P1): bifocal
  +1.00..+3.50 (no line prices below 1.00, E!D153 / P!D47), progressive
  +0.75..+3.50; each price row's own ADD range (Limitation C) is checked too.
  The typed add_min / add_max settings, when filled, narrow every category.
* gradient_ignore_dedicated_depths=[] — gradients use the same blocks as
  solid tints (boss deck slide 40: gradient price = Sun/Tint price).
* stock_quarter_rule — boss 2026-11-29 on the 80% gray/brown stock-lens rows
  (E!99-109): "只要出现 25 度，不论是球镜或是柱镜，一律按定制片的价格，就是柱镜的
  下一档". An eye whose |S'| or |C'| (minus-cylinder form) is exactly 0.25
  pays the next cylinder band; rows already in a later band are unchanged.
  mode "quarter_step" would instead trigger on any power ending .25/.75.
* gradient_80gb_always_custom=False — an 80% gray/brown gradient follows the
  same rule as solid (slide 40). True: gradients always pay the custom
  (next band) price. Pending Edward.
* Line display names live in LensLine: seeded "Value Lens" / "Conant Lens"
  (0017), renamed "Digital Relax Core" (economic) / "Digital Relax Elite"
  (premium) by 0019 (Leon 2026-12-17). Codes stay economic / premium.
"""
import copy
from decimal import Decimal

DEFAULTS = {
    # ── switches ────────────────────────────────────────────────────────────
    "enforce_limitation": True,
    "max_cyl": "6.00",
    # Lines whose card lists "Other available lenses" (deck slides 14-18:
    # only Value Lens indexes are folded under the two recommendations).
    "folded_lines": ["economic"],

    # ── Index recommendation (Leon 2026-12-17, deck slide 42) ──────────────
    # "transmission": among the RECOMMENDED options of a line (the table's
    # steep-meridian ranges decide what is suitable) pick the highest light
    # transmission of the index actually delivered, then the cheaper, then
    # the lower index. "price": the earlier rule (cheapest, then lower index),
    # kept for comparison.
    "recommendation_strategy": "transmission",
    "transmission_order": ["1.50", "1.60", "1.56", "1.67", "1.74"],
    # Large frame + narrow PD: one index up (slide 42 principle 3; Leon
    # 2026-12-17 11:04). OFF by default. Needs the optional pd and frame
    # (product_id / sku / model_number) of the quote request.
    #   max_pd_mm   bump when total PD <= this (inclusive; single PD as given,
    #               dual PD = pd_r + pd_l). The request carries no adult flag:
    #               the PD is treated as an adult PD.
    # "Large frame" = the frame's size label ProductInfo.letter_size: "L"
    # (case-insensitive, trimmed) bumps; M / S / XS / XL never; no label
    # (blank, or frame unknown) bumps on PD alone. No PD: never.
    #   index_order "one index up" follows this size order.
    # (An old large_frame_min_mm key in admin overrides is ignored.)
    "pd_bump": {"enabled": False, "max_pd_mm": "53",
                "index_order": ["1.50", "1.56", "1.60", "1.67", "1.74"],
                "categories": ["SINGLE_VISION", "BIFOCAL", "PROGRESSIVE"]},

    # ── ADD (bifocal / progressive only; never decides the index) ──────────
    "add_ranges": {
        "BIFOCAL": {"min": "1.00", "max": "3.50"},
        "PROGRESSIVE": {"min": "0.75", "max": "3.50"},
    },
    "add_step": "0.25",
    "add_required_categories": ["BIFOCAL", "PROGRESSIVE"],

    # ── Readers (ready-made reading glasses) ───────────────────────────────
    "reader_min": "0.25",
    "reader_max": "4.50",
    "reader_step": "0.25",
    # Line for Readers cart items saved before every line quoted Readers.
    "reader_line": "economic",
    "reader_rx_type": "SV_FAR",
    "reader_lens_type": "CLEAR",
    "reader_coatings": [
        {"code": "N", "label": "Clear"},
        {"code": "BLUE", "label": "Blue Light Filtering"},
    ],

    # ── Gradient ───────────────────────────────────────────────────────────
    "gradient_enabled": True,
    # Depths at which a gradient does NOT use a separately priced colour
    # block and uses the general colour block instead. [] = like solid.
    "gradient_ignore_dedicated_depths": [],
    # True: an 80% gray/brown gradient on a stock-lens row always pays the
    # custom price (next cylinder band), whatever the prescription.
    "gradient_80gb_always_custom": False,

    # ── 80% gray/brown stock lenses (E!99-109, boss 2026-11-29) ───────────
    # mode "exact": |S'| or |C'| equal to one of trigger_abs triggers;
    # mode "quarter_step": any |S'| or |C'| ending in .25 / .75 triggers.
    "stock_quarter_rule": {"enabled": True, "mode": "exact", "trigger_abs": ["0.25"],
                           "from_band": 0, "to_band": 1},

    # ── Sheet vocabulary → codes ───────────────────────────────────────────
    "rx_types": {
        "single vision nearsighted": "SV_NEAR",
        "single vision farsighted": "SV_FAR",
        "bifocal": "BIFOCAL",
        "progressive": "PROGRESSIVE",
    },
    "lens_types": {"clear": "CLEAR", "photochromic": "PHOTOCHROMIC", "sun/tint": "SUN", "sun / tint": "SUN"},
    "coatings": {
        "n": "N", "blue light filtering": "BLUE", "blue light": "BLUE",
        "polarized": "POLARIZED", "mirrored": "MIRRORED",
    },
    # Colour column text (lower case, single spaced) → colour codes. A group
    # listed in generic_color_groups is used only when no other block of the
    # same product prices that colour (R2-3(b), 8(c)).
    "color_groups": {
        "n": [],
        "gray, brown": ["gray", "brown"],
        "pink, purple, blue": ["pink", "purple", "blue"],
        "sun & tint colors": ["gray", "brown", "green", "red", "blue", "yellow", "purple"],
        # Economic SV nearsighted (E!J82): 80% gray / brown are priced in
        # their own blocks (E!99-117), see color_group_exclusions.
        "sun & tint colors except 80% gray and brown": ["gray", "brown", "green", "red", "blue", "yellow",
                                                        "purple"],
        "gray": ["gray"],
        "brown": ["brown"],
        "gray, brown, pink": ["gray", "brown", "pink"],
        "gray, brown, blue": ["gray", "brown", "blue"],
        # Polarized "Gray, Brown, Green" = Black Gray, Brown, Gray Green, plus
        # Night Vision Yellow at the same price (R2-4(b), Q10=B).
        "gray, brown, green": ["night-vision-yellow", "gray-green", "black-gray", "brown"],
        "gray, brown, green, yellow": ["night-vision-yellow", "gray-green", "black-gray", "brown"],
        # Mirrored = the polarized swatch card minus its first four (R2-4(a)).
        "polarized colors": ["rv-green", "rv-red", "rv-purple", "white-mercury",
                             "rose-gold", "yellow-gold", "blue", "ice-blue"],
    },
    # "<colour text>|<coating code>": colour codes when the same text means
    # different swatches per coating. Premium P!41-44 "Polarized Colors" with
    # coating Polarized = the polarized card (the Economic text for the same
    # lenses is "Gray, Brown, Green"); with Mirrored it is the mirrored card.
    "color_groups_by_coating": {
        "polarized colors|POLARIZED": ["night-vision-yellow", "gray-green", "black-gray", "brown"],
    },
    "generic_color_groups": ["sun & tint colors", "sun & tint colors except 80% gray and brown"],
    # {colour text: {depth: [colour codes not sold from this group]}}
    "color_group_exclusions": {
        "sun & tint colors except 80% gray and brown": {"80": ["gray", "brown"]},
    },

    # ── Storefront vocabulary ──────────────────────────────────────────────
    "categories": [
        {"code": "SINGLE_VISION", "label": "Single Vision", "rx_required": True,
         "description": "Lenses with one power, for distance or near prescription correction."},
        {"code": "BIFOCAL", "label": "Bifocal", "rx_required": True,
         "description": "Two powers in one lens: far vision on top, reading at the bottom."},
        {"code": "PROGRESSIVE", "label": "Progressive", "rx_required": True,
         "description": "Smooth multi-focus lenses for distance, intermediate and near vision, "
                        "no visible lines."},
        {"code": "READERS", "label": "Readers", "rx_required": False,
         "description": "Prescription or custom single-vision lenses made specifically for close "
                        "reading work."},
        {"code": "NON_RX", "label": "Non-prescription", "rx_required": False,
         "description": "Fashion, blue-light and plain glasses, no custom refractive correction."},
    ],
    "lens_type_labels": {
        "CLEAR": "Clear", "PHOTOCHROMIC": "Light-responsive (Photochromic)", "SUN": "Sun / Tint",
    },
    "tint_labels": {
        "SOLID": "Solid tint", "GRADIENT": "Gradient tint",
        "MIRRORED": "Mirrored (polarized)", "POLARIZED": "Polarized",
    },
    "coating_labels": {"N": "Standard", "BLUE": "Blue Light Filtering"},
    "depths": [30, 50, 80],
    "color_labels": {
        "gray": "Gray", "brown": "Brown", "green": "Green", "red": "Red", "blue": "Blue",
        "yellow": "Yellow", "purple": "Purple", "pink": "Pink",
        "night-vision-yellow": "Night Vision Yellow", "gray-green": "Gray Green",
        "black-gray": "Black Gray", "rv-green": "RV Green", "rv-red": "RV Red",
        "rv-purple": "RV Purple", "white-mercury": "White Mercury", "rose-gold": "Rose Gold",
        "yellow-gold": "Yellow Gold", "ice-blue": "Ice Blue",
    },
    # Swatch image file names (under the storefront's /lens-swatches/).
    # {depth} is 30/50/80. Missing entries fall back to a plain dot.
    "swatches": {
        "SOLID": "sun_solid-{depth}_{color}.png",
        "GRADIENT": "sun_gradient-{depth}_{color}.png",
        "POLARIZED": "polarized_{color}.png",
        "MIRRORED": "polarized_{color}.png",
        "PHOTOCHROMIC": "photochromic_{color}_stronglight.png",
    },
    "swatch_color_alias": {"gray": {"PHOTOCHROMIC": "grey"}},
    # Coatings & Add-ons step (final step after Lens Index). Prices live on
    # LensCoating rows (admin); these flags only switch / order the options.
    "addon_coatings_enabled": True,
    "addon_coatings": ["SHIELDCOAT", "HYDROPHOBIC", "OLEOPHOBIC", "ANTIFOG_CLOTH"],
    "show_included_coatings": True,
    "addon_coatings_readers": True,
    "addon_coatings_non_rx": True,
}

# Recommendation label texts in the sheet → label code.
LABEL_RECOMMENDED = "RECOMMENDED"
LABEL_AVAILABLE = "AVAILABLE"
LABEL_FREE_UPGRADE = "FREE_UPGRADE"
# "Recommended when 1.74 not available" (Economic E!14 …): Recommended for an
# eye that cannot have the named index, otherwise Available.
LABEL_RECOMMENDED_IF_UNAVAILABLE = "RECOMMENDED_IF_UNAVAILABLE"

TYPED_FIELDS = (
    "enforce_limitation", "max_cyl",
    "add_min", "add_max", "add_step",
    "reader_min", "reader_max", "reader_step", "reader_line", "reader_coatings",
    "gradient_ignore_dedicated_depths",
)


def defaults():
    return copy.deepcopy(DEFAULTS)


def merge(base, row=None):
    """DEFAULTS + one LensPricingSettings row (or any object/dict with the
    same attributes) → plain dict."""
    cfg = copy.deepcopy(base)
    if row is None:
        return cfg
    get = row.get if isinstance(row, dict) else (lambda k, d=None: getattr(row, k, d))
    overrides = get("overrides") or {}
    for key, value in overrides.items():
        if key in cfg:
            cfg[key] = value
    for key in TYPED_FIELDS:
        value = get(key, None)
        if value is None or value == "":
            continue
        cfg[key] = str(value) if isinstance(value, Decimal) else value
    return cfg


def get_config():
    """Current configuration (defaults merged with the settings row)."""
    from lens_workflow.models import LensPricingSettings
    return merge(DEFAULTS, LensPricingSettings.load())


def add_range(cfg, category):
    """(min, max, step) Decimals for one category, or None when it takes no
    ADD. The typed settings add_min / add_max (blank by default) narrow it."""
    if category not in cfg.get("add_required_categories", []):
        return None
    r = (cfg.get("add_ranges") or {}).get(category)
    if not r:
        return None
    lo, hi = dec(r["min"]), dec(r["max"])
    if cfg.get("add_min") not in (None, ""):
        lo = max(lo, dec(cfg["add_min"]))
    if cfg.get("add_max") not in (None, ""):
        hi = min(hi, dec(cfg["add_max"]))
    return lo, hi, dec(cfg.get("add_step") or "0.25")


def dec(value):
    return Decimal(str(value))


def power_steps(lo, hi, step):
    lo, hi, step = dec(lo), dec(hi), dec(step)
    out = []
    v = lo
    while v <= hi:
        out.append(v.quantize(Decimal("0.01")))
        v += step
    return out
