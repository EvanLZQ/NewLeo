"""Lens pricing v2 engine on the boss's v3 price files (2026-11-29).

* SheetTests / EngineTests / StockRuleTests: no database; parse the real
  lens_workflow/data/price_v3/*.xlsx once (with price_v3_overrides.yaml).
* ImporterTests / ApiTests / CartTests: database (versions, endpoints,
  CompleteSet pricing, re-pricing in open carts).

Every expected price names its cell: E! = Economic Final, P! = Premium
Final. The worked examples come from CLAUDE-LOGIC.md / DEBATE.md /
R4-PREP.md (rules R1-R9).
"""
import io
import os
import tempfile
from decimal import Decimal as D

import openpyxl
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from lens_workflow.models import LensLine, LensPricingSettings, PriceBlock, PriceTableVersion
from lens_workflow.pricing_v2 import config as C
from lens_workflow.pricing_v2 import engine as E
from lens_workflow.pricing_v2 import importer, sheet, store
from lens_workflow.pricing_v2.cart import check_add

DATA = os.path.join(os.path.dirname(__file__), "data")
V3_DIR = os.path.join(DATA, "price_v3")
ECON = os.path.join(V3_DIR, "economic_final.xlsx")
PREM = os.path.join(V3_DIR, "premium_final.xlsx")
V3_OVERRIDES_YAML = os.path.join(DATA, "price_v3_overrides.yaml")
V2_XLSX = os.path.join(DATA, "price_v2.xlsx")
V2_OVERRIDES_YAML = os.path.join(DATA, "price_v2_overrides.yaml")
SHEETS = {"economic final": "economic", "premium final": "premium"}
OV = importer.load_overrides(V3_OVERRIDES_YAML)

_PARSED = {}


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def parsed(overrides=None, cfg=None):
    overrides = OV if overrides is None else overrides
    key = repr(overrides) + repr(cfg)
    if key not in _PARSED:
        _PARSED[key] = sheet.parse_workbook([io.BytesIO(_read(ECON)), io.BytesIO(_read(PREM))], SHEETS,
                                            cfg or C.defaults(), overrides)
    return _PARSED[key]


def catalog(overrides=None):
    r = parsed(overrides)
    assert r.ok, [str(p) for p in r.errors]
    return E.Catalog([E.block_from_parsed(b, i) for i, b in enumerate(r.blocks)],
                     [E.Line("premium", "Digital Relax Elite", 10), E.Line("economic", "Digital Relax Core", 20)])


def eye(s, c="0", axis=None, add=None):
    return E.EyeRx(D(str(s)), D(str(c)), axis, D(str(add)) if add is not None else None)


CLEAR = E.Selection("CLEAR")
BLUE = E.Selection("CLEAR", coating="BLUE")


def sun(color, depth=None, tint="SOLID", coating="N"):
    return E.Selection("SUN", tint=tint, color=color, depth=depth, coating=coating)


def opts(q, line):
    """[(index, price, label)] of one card, recommended first; None = no card."""
    c = q.card(line)
    if c is None:
        return None
    return [(str(o.index), str(o.price), o.label) for o in c.options]


def rec(q, line):
    c = q.card(line)
    return (str(c.recommended.index), str(c.recommended.price)) if c else None


def _modified(path, changes):
    # data_only: the 2026-12 files hold formula cells (notes, some prices); openpyxl
    # drops their cached values on save, so save the values instead.
    wb = openpyxl.load_workbook(path, data_only=True)
    for ref, value in changes.items():
        name, addr = ref.split("!")
        wb[name][addr] = value
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── sheet ────────────────────────────────────────────────────────────────────

class SheetTests(SimpleTestCase):
    def test_v3_files_parse_clean(self):
        r = parsed()
        self.assertTrue(r.ok, [str(p) for p in r.errors])
        self.assertEqual(len(r.blocks), 180)
        self.assertEqual(r.sheets, {"Economic Final": "economic", "Premium Final": "premium"})
        # 9 typo fixes + 7 Free Upgrade → Recommended + 2 price typos (E!Q261, Q262; Leon 2026-12-17)
        self.assertEqual(len(r.overrides_applied), 18)

    def test_expected_warnings(self):
        w = [f"{p.sheet}!{p.cell}: {p.message}" for p in parsed().warnings]
        stock = [x for x in w if "stock-lens row" in x]
        self.assertEqual(sorted(x.split(":")[0] for x in stock),
                         sorted(f"Economic Final!A{r}" for r in (111, 112, 114, 115, 116, 118, 119, 120, 121)))
        # The 2026-12-16/17 files price the old never-sold 1.74 row (was E!A35) and no longer
        # have a cheaper-than-Clear photochromic row (was P!O112): only the stock-row notes remain.
        self.assertFalse(any("never sold" in x for x in w), w)
        # P!F27 "1.50 sold both ways" is gone: every Premium 1.50 is Recommended now
        self.assertFalse(any("Free Upgrade" in x for x in w), w)
        # P!O112 is 39.95 now (> Clear 24.95): no "cheaper than Clear" inversion warning is left
        self.assertFalse(any("less than Clear" in x for x in w), w)
        self.assertEqual(len(w), 9, w)

    def test_boss_r10_free_upgrade_rows_are_recommended(self):
        """Boss 2026-11-29 / Edward 20:28: all seven Premium Free Upgrade rows
        are Recommended 1.50 CR-39 at the same price; no FU row is left."""
        blocks = {(b.sheet, r.row): (b, r) for b in parsed().blocks for r in b.rows}
        for row, price in ((34, "79.95"), (47, "49.95"), (59, "59.95"), (66, "59.95"), (73, "64.95"),
                           (80, "74.95"), (93, "79.95")):
            b, r = blocks[("Premium Final", row)]
            self.assertEqual((r.label, r.upgrade_to, b.lens_index, b.material, str(r.bands[0][2])),
                             ("RECOMMENDED", None, D("1.50"), "CR-39", price), row)
            self.assertEqual((r.steep_min, r.steep_max), (D("0"), D("1.00")), row)
        self.assertFalse([k for k, (b, r) in blocks.items() if r.label == C.LABEL_FREE_UPGRADE])
        # Without the R10 entries the file itself still says Free Upgrade (FU code stays covered)
        raw = parsed(overrides=[o for o in OV if not o["cell"].startswith("Premium Final!F")])
        b, r = {(b.sheet, r.row): (b, r) for b in raw.blocks for r in b.rows}[("Premium Final", 47)]
        self.assertEqual((r.label, r.upgrade_to), (C.LABEL_FREE_UPGRADE, D("1.56")))

    def test_limitation_forms(self):
        L = sheet._lim_v3
        self.assertEqual(L("S≤-8.00", "S"), {"min": D("0"), "max": D("8.00"), "gt": False})
        self.assertEqual(L("-4.00≤S≤-8.00", "S"), {"min": D("4.00"), "max": D("8.00"), "gt": False})
        self.assertEqual(L("C\u2264\u20112.00", "C")["max"], D("2.00"))           # E!C14 uses U+2011
        self.assertEqual(L("C>-2.00", "C"), {"min": D("2.00"), "max": D("99"), "gt": True})
        self.assertEqual(L("C=0.00", "C"), {"min": D("0.00"), "max": D("0.00"), "gt": False})
        self.assertEqual(L("If S is position, S≤+8.00 and C≤-4.00", "S"),
                         {"plus_only": {"s_max": D("8.00"), "c_max": D("4.00")}})
        self.assertEqual(L("s=-0.25", "S"), {"stock": True})
        self.assertEqual(L("C=-0.25", "C"), {"stock": True})
        self.assertEqual(L(None, "S"), {})

    def test_ranges_and_labels(self):
        R = sheet.parse_power_range
        self.assertEqual(R("Plano ~ -6.00"), (D("0.00"), D("6.00"), "-"))
        self.assertEqual(R("±1.00 ~ ±11.00"), (D("1.00"), D("11.00"), "±"))
        self.assertEqual(R("Plano ~ +4.00"), (D("0.00"), D("4.00"), "+"))
        self.assertEqual(R("-2.25 ~ -4.00"), (D("2.25"), D("4.00"), "-"))
        self.assertEqual(sheet.parse_label("Recommended When 1.74 Not Available"),
                         (C.LABEL_RECOMMENDED_IF_UNAVAILABLE, D("1.74")))
        self.assertEqual(sheet.parse_label("Free Upgrade to Index 1.56"), (C.LABEL_FREE_UPGRADE, D("1.56")))
        self.assertEqual(sheet.parse_steep("6.25 D ~ Above"), (D("6.25"), D("99")))

    def test_header_variants_and_rows(self):
        blocks = {(b.sheet, b.source_row): b for b in parsed().blocks}
        b = blocks[("Economic Final", 18)]                    # E!16 header has no Recommendation text
        self.assertEqual((b.lens_index, [r.label for r in b.rows]), (D("1.74"), ["AVAILABLE", "RECOMMENDED",
                                                                                 "RECOMMENDED"]))
        last = b.rows[2]                                     # E!20: -12.25 ~ -15.00 only with C=0.00
        self.assertEqual((last.sph_lo, last.sph_hi, last.c_max), (D("12.25"), D("15.00"), D("0.00")))
        b = blocks[("Economic Final", 261)]                  # E!D260 header blank: ADD still read
        self.assertEqual((b.rows[0].add_min, b.rows[0].add_max), (D("0.00"), D("3.50")))
        self.assertEqual(b.rows[0].plus_only, {"s_max": D("8.00"), "c_max": D("4.00")})
        b = blocks[("Economic Final", 12)]                   # 1.67 rows E!12-15
        self.assertEqual([r.label for r in b.rows],
                         ["AVAILABLE", "RECOMMENDED", "AVAILABLE", C.LABEL_RECOMMENDED_IF_UNAVAILABLE,
                          C.LABEL_RECOMMENDED_IF_UNAVAILABLE])
        self.assertEqual(b.rows[3].if_unavailable, D("1.74"))
        b = blocks[("Premium Final", 22)]                    # P!22-24: one header, three colour groups
        self.assertEqual(b.colors, ["gray", "brown"])
        self.assertEqual(blocks[("Premium Final", 23)].colors, ["gray", "brown", "pink"])
        self.assertEqual(blocks[("Economic Final", 161)].colors,
                         ["night-vision-yellow", "gray-green", "black-gray", "brown"])   # full-width comma
        self.assertEqual(blocks[("Premium Final", 41)].colors,
                         ["night-vision-yellow", "gray-green", "black-gray", "brown"])   # Polarized Colors|POLARIZED

    def test_boss_fix_994(self):
        b = next(b for b in parsed().blocks if (b.sheet, b.source_row) == ("Premium Final", 36))
        self.assertEqual([p for _, _, p in b.rows[0].bands], [D("104.95")] * 3)       # P!O36:Q36

    def test_overrides(self):
        r = parsed(overrides=[])
        self.assertTrue(r.ok)
        b = next(b for b in r.blocks if (b.sheet, b.source_row) == ("Premium Final", 102))
        self.assertEqual(b.rows[0].steep_max, D("99"))                    # "4.25 ~ Above" without override
        b = next(b for b in parsed().blocks if (b.sheet, b.source_row) == ("Premium Final", 102))
        self.assertEqual(b.rows[0].steep_max, D("6.00"))
        changed = _modified(PREM, {"Premium Final!A102": "4.25 ~ 5.00 D"})
        r = sheet.parse_workbook([io.BytesIO(_read(ECON)), io.BytesIO(changed)], SHEETS, C.defaults(), OV)
        self.assertFalse(r.ok)
        self.assertIn("The file changed", r.errors[0].message)

    def test_bad_values_are_errors(self):
        data = _modified(ECON, {"Economic Final!O4": "abc", "Economic Final!J7": "Teal",
                                "Economic Final!A8": "two to four"})
        r = sheet.parse_workbook([io.BytesIO(data), io.BytesIO(_read(PREM))], SHEETS, C.defaults(), OV)
        cells = {p.cell for p in r.errors}
        self.assertTrue({"O4", "J7", "A8"} <= cells, [str(p) for p in r.errors])

    def test_v2_file_still_parses(self):
        with open(V2_XLSX, "rb") as f:
            r = sheet.parse_workbook(f, {"economic lens": "economic", "premium lens": "premium"},
                                     C.defaults(), importer.load_overrides(V2_OVERRIDES_YAML))
        self.assertTrue(r.ok, [str(p) for p in r.errors[:5]])
        self.assertEqual(len(r.blocks), 194)


# ── engine ───────────────────────────────────────────────────────────────────

class EngineTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cat = catalog()
        cls.cfg = C.defaults()

    def q(self, cat, od, os_=None, sel=CLEAR, **cfg):
        c = dict(self.cfg, **cfg)
        return E.quote(self.cat, c, cat, od, os_ if os_ is not None else od, sel)

    def test_transpose_and_steep_meridian(self):
        self.assertEqual(E.transpose(eye("-1.00", "+2.00", 90)), (D("1.00"), D("-2.00"), 180))
        e = E.pricing_eye(eye("-2.00", "+1.00"), E.SV)      # deck slide 33, case 1
        self.assertEqual((e.m, e.rx_type), (D("2.00"), "SV_NEAR"))
        e = E.pricing_eye(eye("+1.00", "-0.50"), E.SV)      # slide 33, case 2
        self.assertEqual((e.m, e.rx_type), (D("1.00"), "SV_FAR"))

    def test_ex1_sv_low_and_blue_delta(self):
        q = self.q(E.SV, eye("-1.50", "-0.50"))              # m 2.00
        self.assertEqual(opts(q, "economic"), [("1.56", "4.95", "RECOMMENDED"), ("1.60", "14.95", "AVAILABLE")])
        self.assertEqual(opts(q, "premium"), [("1.56", "14.95", "RECOMMENDED")])         # P!O4
        self.assertEqual(q.card("economic").recommended.coating_deltas, {"BLUE": D("5.00")})   # E!O23 9.95
        self.assertIn("mid", q.card("economic").recommended.rationale)                 # E!G4

    def test_ex2_sv_m450(self):
        q = self.q(E.SV, eye("-3.00", "-1.50"))
        self.assertEqual(opts(q, "economic"), [("1.67", "34.95", "RECOMMENDED"), ("1.60", "14.95", "AVAILABLE"),
                                               ("1.74", "89.95", "AVAILABLE")])        # E!O13, O9, O19
        self.assertTrue(q.card("economic").folded[0].rationale.startswith("Index 1.60 cannot deliver"))
        self.assertEqual(rec(q, "premium"), ("1.67", "49.95"))                          # P!O6

    # A reason NOT to pick an index must never sit under a RECOMMENDED badge
    # (Dec 8 2026 review: Progressive + Sun/Tint, "Index 1.60 Core lens").
    NEGATIVE_REASONS = ("Upgrade yields little", "hits its power ceiling", "cannot deliver acceptable",
                        "Limited thickness improvement", "pushes effective power")

    def test_recommended_option_never_shows_a_not_recommended_reason(self):
        sel = sun("green", 30)
        q = self.q(E.PROGRESSIVE, eye("0.25", "0", 90, add="1.50"), eye("3.00", "-2.00", 90, add="3.25"), sel=sel)
        self.assertEqual(rec(q, "economic")[0], "1.60")
        r = q.card("economic").recommended.rationale
        self.assertTrue(r.startswith("Our high"), r)            # the sheet's 1.60 Recommended text
        for text in self.NEGATIVE_REASONS:
            self.assertNotIn(text, r)

    def test_no_recommended_reason_is_negative_across_combos(self):
        import itertools
        sels = [CLEAR, BLUE, sun("green", 30), sun("brown", 80), E.Selection("PHOTOCHROMIC")]
        eyes = [eye(s, c, 90, "2.00") for s, c in itertools.product(
            ("-8.00", "-4.00", "-1.00", "0.25", "3.00", "5.00"), ("0", "-2.00"))]
        checked = 0
        for cat_, sel, od, os_ in itertools.product(
                (E.SV, E.PROGRESSIVE), sels, eyes[::2], eyes[1::3]):
            if cat_ == E.SV:
                od, os_ = eye(od.sph, od.cyl, 90), eye(os_.sph, os_.cyl, 90)
            try:
                q = self.q(cat_, od, os_, sel=sel)
            except E.SelectionError:
                continue
            for card in q.cards:
                for text in self.NEGATIVE_REASONS:
                    self.assertNotIn(text, card.recommended.rationale, (cat_, sel, od, os_, card.line))
                checked += 1
        self.assertGreater(checked, 100)

    def test_ex3_174_unavailable_then_167(self):
        q = self.q(E.SV, eye("-5.00", "-3.00"))              # m 8.00, cylinder band P
        self.assertEqual(opts(q, "economic"), [("1.67", "44.95", "RECOMMENDED")])      # E!P19 = N → E!P15
        self.assertEqual(rec(q, "premium"), ("1.74", "179.95"))                         # P!P7

    def test_ex4_174_available(self):
        q = self.q(E.SV, eye("-8.00", "-1.00"))              # m 9.00
        self.assertEqual(opts(q, "economic"), [("1.74", "89.95", "RECOMMENDED"), ("1.60", "24.95", "AVAILABLE"),
                                               ("1.67", "34.95", "AVAILABLE")])
        self.assertEqual(rec(q, "premium"), ("1.74", "119.95"))

    def test_ex5_far(self):
        q = self.q(E.SV, eye("+2.50", "-0.75"))
        self.assertEqual(opts(q, "economic"), [("1.60", "14.95", "RECOMMENDED"), ("1.67", "34.95", "AVAILABLE")])
        self.assertEqual(rec(q, "premium"), ("1.60", "34.95"))                          # P!O101
        self.assertEqual(q.eyes["od"].rx_type, "SV_FAR")

    def test_ex6_progressive_two_recommended_cheapest_and_premium_150(self):
        q = self.q(E.PROGRESSIVE, eye("-0.75", "-0.25", add="1.50"))
        self.assertEqual(opts(q, "economic"), [("1.50", "34.95", "RECOMMENDED"), ("1.56", "39.95", "AVAILABLE"),
                                               ("1.60", "59.95", "AVAILABLE")])        # E!O204, O207, O210
        prem = q.card("premium").recommended
        self.assertEqual((str(prem.index), str(prem.charged_index), str(prem.price), prem.free_upgrade, prem.label),
                         ("1.50", "1.50", "59.95", False, "RECOMMENDED"))            # P!O66 (boss R10)
        self.assertEqual(prem.material, "CR-39")                                      # the 1.50 is made

    def test_debate_ex5_progressive(self):
        q = self.q(E.PROGRESSIVE, eye("+0.50", "-0.25", add="2.00"))
        self.assertEqual(rec(q, "economic"), ("1.50", "34.95"))
        self.assertEqual(rec(q, "premium"), ("1.50", "59.95"))

    def test_ex7_plus_sphere_limit_only_premium(self):
        q = self.q(E.PROGRESSIVE, eye("+3.00", "-4.50", add="2.00"))
        self.assertIsNone(q.card("economic"))                                            # E!B211 limit
        self.assertEqual(rec(q, "premium"), ("1.60", "89.95"))                          # P!Q68

    def test_ex8_bifocal_blue_not_offered(self):
        q = self.q(E.BIFOCAL, eye("-4.50", "-0.50", add="2.00"), sel=BLUE)
        self.assertEqual(q.cards, [])                        # E!181 only 0 ~ 4.00; no Premium bifocal BLF
        sels = E.available_selections(self.cat, self.cfg, E.BIFOCAL, eye("-4.50", "-0.50", add="2.00"),
                                      eye("-4.50", "-0.50", add="2.00"))
        self.assertFalse(any(s.coating == "BLUE" and s.lens_type == "CLEAR" for s in sels))

    def test_debate_ex7_blue_delta_plus_5(self):
        q = self.q(E.SV, eye("-2.50", "-1.00"))              # 1.60 Core 14.95 → BLF 19.95
        r = q.card("economic").recommended
        self.assertEqual((str(r.index), str(r.price), r.coating_deltas), ("1.60", "14.95", {"BLUE": D("5.00")}))
        b = self.q(E.SV, eye("-2.50", "-1.00"), sel=BLUE)
        self.assertEqual(rec(b, "economic"), ("1.60", "19.95"))

    def test_mixed_astigmatism_uses_far_table(self):
        q = self.q(E.SV, eye("-1.00", "+2.00", 90))          # → +1.00 -2.00 x 180, m 1.00
        self.assertEqual(q.eyes["od"].rx_type, "SV_FAR")
        self.assertEqual(rec(q, "economic"), ("1.56", "6.95"))                          # E!O306

    def test_two_eyes_take_the_higher_index_and_price(self):
        q = self.q(E.SV, eye("-1.00", "-0.50"), eye("-4.50", "-0.50"))
        c = q.card("economic")
        self.assertEqual((str(c.recommended.index), str(c.recommended.price)), ("1.67", "34.95"))
        self.assertEqual({k: str(v) for k, v in c.recommended.eye_prices.items()}, {"od": "34.95", "os": "34.95"})
        self.assertEqual([str(o.index) for o in c.folded], ["1.56", "1.60", "1.74"])
        self.assertEqual({o.label for o in c.folded}, {"AVAILABLE"})   # the other eye's 1.56 is not "Recommended"
        self.assertEqual(opts(q, "premium"), [("1.67", "49.95", "RECOMMENDED")])     # Elite: no folded list

    def test_one_near_one_far_equal_meridian(self):
        q = self.q(E.SV, eye("-3.00"), eye("+3.00"))
        self.assertEqual((q.eyes["od"].rx_type, q.eyes["os"].rx_type), ("SV_NEAR", "SV_FAR"))
        self.assertEqual(rec(q, "economic"), ("1.60", "14.95"))
        self.assertEqual(rec(q, "premium"), ("1.60", "34.95"))

    def test_fallback_crosses_range_upward(self):
        q = self.q(E.SV, eye("+0.75", "-2.50"))              # far, m 1.75, band P: P!P100 = N
        c = q.card("premium")
        self.assertEqual((rec(q, "premium"), c.fallback), (("1.60", "54.95"), "fallback"))   # P!P101

    def test_premium_994_now_9495(self):
        q = self.q(E.SV, eye("-3.00"), sel=sun("green", 50, coating="BLUE"))
        self.assertEqual(rec(q, "premium"), ("1.60", "104.95"))                         # P!O36
        self.assertIsNone(q.card("economic"))

    def test_bifocal_premium_150_recommended(self):
        q = self.q(E.BIFOCAL, eye("-0.50", add="2.00"))      # m 0.50: only P!47 (1.50) covers it
        r = q.card("premium").recommended
        self.assertEqual((str(r.index), str(r.charged_index), str(r.price), r.label, r.free_upgrade, r.material),
                         ("1.50", "1.50", "49.95", "RECOMMENDED", False, "CR-39"))
        self.assertEqual(rec(q, "economic"), ("1.56", "39.95"))                         # E!O165

    def test_free_upgrade_code_without_r10(self):
        """The file's own Free Upgrade rows (no R10 entries) still price at the
        1.50 row and deliver 1.56 — FU support stays for later files."""
        cat = catalog(overrides=[o for o in OV if not o["cell"].startswith("Premium Final!F")])
        q = E.quote(cat, self.cfg, E.BIFOCAL, eye("-0.50", add="2.00"), eye("-0.50", add="2.00"), CLEAR)
        r = q.card("premium").recommended
        self.assertEqual((str(r.index), str(r.charged_index), str(r.price), r.label),
                         ("1.56", "1.50", "49.95", "FREE_UPGRADE"))

    def test_sun_150_then_blue_same_index(self):
        """Regression: Premium SV sun m≤1 — the index picked without a coating
        (1.50, P!27) must be priceable with Blue Light (P!34). Before R10 the
        Blue table had it as a free upgrade keyed 1.56 and the cart refused."""
        od = eye("-0.50")
        n = E.quote(self.cat, self.cfg, E.SV, od, od, sun("gray", 50))
        idx = n.card("premium").recommended.index
        self.assertEqual((str(idx), n.card("premium").recommended.coating_deltas), ("1.50", {"BLUE": D("15.00")}))
        b = E.quote(self.cat, self.cfg, E.SV, od, od, sun("gray", 50, coating="BLUE"), coating_deltas=False)
        opt = b.card("premium").option(idx)
        self.assertIsNotNone(opt)
        self.assertEqual((str(opt.index), str(opt.price)), ("1.50", "79.95"))          # P!O34

    def test_far_override_p102(self):
        q = self.q(E.SV, eye("+7.00"))
        self.assertEqual(rec(q, "premium"), ("1.74", "89.95"))                          # P!O103
        self.assertEqual(rec(q, "economic"), ("1.67", "34.95"))                         # E!O314 (override)
        no_ov = E.quote(catalog(overrides=[]), self.cfg, E.SV, eye("+7.00"), eye("+7.00"), CLEAR)
        self.assertEqual(rec(no_ov, "premium"), ("1.67", "64.95"))                      # what the raw file says

    def test_non_rx(self):
        q = E.quote(self.cat, self.cfg, E.NON_RX, E.EyeRx(), E.EyeRx(), CLEAR)
        self.assertEqual(rec(q, "economic"), ("1.56", "4.95"))
        self.assertEqual(rec(q, "premium"), ("1.56", "14.95"))

    def test_max_cyl(self):
        q = self.q(E.SV, eye("-1.00", "-6.25"))
        self.assertEqual(q.blocked_reason, "Max CYL is 6.00D")

    def test_add_range_of_price_rows(self):
        q = self.q(E.BIFOCAL, eye("-1.00", add="0.75"))      # bifocal rows: 1.00 ≤ ADD ≤ 3.50
        self.assertEqual(q.cards, [])
        q = self.q(E.BIFOCAL, eye("-1.00", add="1.00"))
        self.assertEqual(rec(q, "economic"), ("1.56", "39.95"))

    def test_readers_both_lines(self):
        o = E.quote_reader(self.cat, self.cfg, "2.50")
        self.assertEqual([(x["line"], x["coating"], str(x["index"]), str(x["price"])) for x in o],
                         [("premium", "N", "1.60", "34.95"), ("premium", "BLUE", "1.60", "44.95"),
                          ("economic", "N", "1.60", "14.95"), ("economic", "BLUE", "1.60", "19.95")])
        o = E.quote_reader(self.cat, self.cfg, "4.50")
        self.assertEqual([(x["line"], str(x["index"])) for x in o if x["coating"] == "N"],
                         [("premium", "1.67"), ("economic", "1.67")])
        with self.assertRaises(E.SelectionError):
            E.quote_reader(self.cat, self.cfg, "5.00")

    def test_polarized_colors(self):
        q = self.q(E.SV, eye("-3.00"), sel=sun("black-gray", tint="POLARIZED"))
        self.assertEqual(rec(q, "economic"), ("1.60", "69.95"))                         # E!O158
        self.assertEqual(rec(q, "premium"), ("1.60", "149.95"))                         # P!O42
        q = self.q(E.SV, eye("-3.00"), sel=sun("rv-green", tint="MIRRORED"))
        self.assertEqual(rec(q, "economic"), ("1.60", "59.95"))                         # E!O139
        self.assertIsNone(q.card("premium"))

    def test_photochromic_colours(self):
        q = self.q(E.SV, eye("-3.00"), sel=E.Selection("PHOTOCHROMIC", color="pink"))
        self.assertEqual(rec(q, "economic"), ("1.60", "44.95"))                         # E!O72
        self.assertIsNone(q.card("premium"))
        q = self.q(E.SV, eye("-5.00"), sel=E.Selection("PHOTOCHROMIC", color="pink", coating="BLUE"))
        self.assertEqual(rec(q, "premium"), ("1.67", "99.95"))                          # P!O23 Gray, Brown, Pink


class StockRuleTests(SimpleTestCase):
    """25-degree rule on E!111-121 (boss 2026-11-29), R4-PREP §3."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cat = catalog()
        cls.cfg = C.defaults()

    def econ(self, od, os_=None, tint="SOLID", color="gray", **cfg):
        q = E.quote(self.cat, dict(self.cfg, **cfg), E.SV, od, os_ or od, sun(color, 80, tint=tint))
        r = q.card("economic").recommended
        return str(r.index), str(r.price), r.custom

    def test_r4prep_examples(self):
        self.assertEqual(self.econ(eye("-2.00", "-0.50")), ("1.60", "29.95", False))     # E!O115
        self.assertEqual(self.econ(eye("-2.00", "-0.25")), ("1.60", "49.95", True))      # E!P115
        self.assertEqual(self.econ(eye("-0.25")), ("1.56", "34.95", True))               # E!P111
        self.assertEqual(self.econ(eye("-1.00", "-0.50"), eye("-1.00", "-0.25")), ("1.56", "34.95", True))
        self.assertEqual(self.econ(eye("-1.25", "-0.75")), ("1.56", "19.95", False))     # exact 0.25 only; E!O111

    def test_after_transposition_and_plano(self):
        self.assertEqual(self.econ(eye("-0.50", "+0.25", 90)), ("1.56", "34.95", True))  # → -0.25 -0.25
        q = E.quote(self.cat, self.cfg, E.NON_RX, E.EyeRx(), E.EyeRx(), sun("gray", 80))
        self.assertEqual(rec(q, "economic"), ("1.56", "19.95"))                            # plano: stock E!O111

    def test_later_band_unchanged_and_other_rows_untouched(self):
        self.assertEqual(self.econ(eye("-0.25", "-2.50")), ("1.60", "49.95", False))     # band P already
        self.assertEqual(self.econ(eye("-5.00", "-0.25"), color="brown"), ("1.67", "54.95", False))  # E!O124
        self.assertEqual(self.econ(eye("-8.00", "-0.25")), ("1.74", "119.95", False))   # E!O128 not a stock row

    def test_rule_is_configurable(self):
        qs = {"enabled": True, "mode": "quarter_step", "trigger_abs": ["0.25"], "from_band": 0, "to_band": 1}
        self.assertEqual(self.econ(eye("-1.25", "-0.75"), stock_quarter_rule=qs), ("1.56", "34.95", True))
        off = dict(qs, enabled=False)
        self.assertEqual(self.econ(eye("-2.00", "-0.25"), stock_quarter_rule=off), ("1.60", "29.95", False))

    def test_gradient_same_as_solid_unless_configured(self):
        self.assertEqual(self.econ(eye("-2.00", "-0.50"), tint="GRADIENT"), ("1.60", "29.95", False))
        self.assertEqual(self.econ(eye("-2.00", "-0.50"), tint="GRADIENT", gradient_80gb_always_custom=True),
                         ("1.60", "49.95", True))

    def test_generic_block_never_sells_80_gray(self):
        q = E.quote(self.cat, self.cfg, E.SV, eye("-3.00"), eye("-3.00"), sun("green", 80))
        self.assertEqual(rec(q, "economic"), ("1.60", "39.95"))                            # E!O98 generic
        blocks = E.product_blocks(self.cat, self.cfg, "economic", "SV_NEAR", sun("gray", 80))
        self.assertTrue(all(not b.is_generic_color for b in blocks.values()))

    def test_add_ranges_per_category(self):
        cfg = C.defaults()
        self.assertIsNotNone(check_add(cfg, "BIFOCAL", "0.75", "0.75"))
        self.assertIsNone(check_add(cfg, "BIFOCAL", "1.00", "3.50"))
        self.assertIsNone(check_add(cfg, "PROGRESSIVE", "0.75", "0.75"))
        self.assertIsNotNone(check_add(cfg, "PROGRESSIVE", "0.50", "1.00"))
        self.assertIsNotNone(check_add(cfg, "PROGRESSIVE", "2.00", None))          # both eyes required
        self.assertIsNone(check_add(cfg, "SINGLE_VISION", None, None))
        cfg["add_max"] = "3.00"                                                     # typed setting narrows
        self.assertIsNotNone(check_add(cfg, "BIFOCAL", "3.25", "3.25"))


# ── database: import / versions ──────────────────────────────────────────────

def _v3_bytes(econ=None):
    return [econ if econ is not None else _read(ECON), _read(PREM)]


class _Imported(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.v1, cls.report1 = importer.import_file(_v3_bytes(), "economic_final.xlsx + premium_final.xlsx",
                                                   OV, label="price_v3")
        importer.activate(cls.v1, user="test")

    def setUp(self):
        store.clear_cache()


class ImporterTests(_Imported):
    def test_seed_lines(self):
        self.assertEqual(list(LensLine.objects.values_list("code", "display_name", "sheet_name")),
                         [("premium", "Digital Relax Elite", "Premium Final"), ("economic", "Digital Relax Core", "Economic Final")])

    def test_import_creates_active_version(self):
        self.v1.refresh_from_db()
        self.assertEqual(self.v1.status, "active")
        self.assertEqual(self.v1.blocks.count(), 180)
        self.assertEqual(self.report1["diff"]["summary"], {"added": 180})
        self.assertEqual(len(self.report1["overrides_applied"]), 18)
        self.assertEqual(len(self.report1["errors"]), 0)

    def test_db_round_trip_prices_like_parsed(self):
        cat = store.active_catalog()
        q = E.quote(cat, C.get_config(), E.SV, eye("-5.00", "-3.00"), eye("-5.00", "-3.00"), CLEAR)
        self.assertEqual((rec(q, "economic"), rec(q, "premium")), (("1.67", "44.95"), ("1.74", "179.95")))

    def test_dry_run_saves_nothing_and_diffs(self):
        n = PriceBlock.objects.count()
        result, report = importer.dry_run(_v3_bytes(_modified(ECON, {"Economic Final!O4": 5.95})), "x", OV)
        self.assertTrue(result.ok)
        self.assertEqual(PriceBlock.objects.count(), n)
        priced = [p for p in report["diff"]["products"] if p.get("cells_changed")]
        self.assertEqual(len(priced), 1)
        p = priced[0]
        self.assertEqual((p["old_prices"], p["new_prices"], p["max_increase"]), (["4.95"], ["5.95"], "1.00"))
        with tempfile.TemporaryDirectory() as tmp:
            importer.write_report(report, tmp)
            self.assertTrue({"report.json", "problems.csv", "summary.md"} <= set(os.listdir(tmp)))

    def test_activate_and_rollback(self):
        v2, _ = importer.import_file(_v3_bytes(_modified(ECON, {"Economic Final!O8": 15.95})), "x", OV)
        self.assertEqual(store.active_version(), self.v1)
        importer.activate(v2)
        q = E.quote(store.active_catalog(), C.get_config(), E.SV, eye("-3.00"), eye("-3.00"), CLEAR)
        self.assertEqual(rec(q, "economic"), ("1.60", "15.95"))
        self.assertEqual(importer.rollback().pk, self.v1.pk)
        q = E.quote(store.active_catalog(), C.get_config(), E.SV, eye("-3.00"), eye("-3.00"), CLEAR)
        self.assertEqual(rec(q, "economic"), ("1.60", "14.95"))

    def test_v2_version_still_prices_after_rollback(self):
        with self.assertRaises(importer.ImportRefused):        # no sheet matches the v3 lines
            importer.import_file(_read(V2_XLSX), "price_v2.xlsx", importer.load_overrides(V2_OVERRIDES_YAML))
        LensLine.objects.filter(code="economic").update(sheet_name="Economic Lens")
        LensLine.objects.filter(code="premium").update(sheet_name="Premium Lens")
        v2b, _ = importer.import_file(_read(V2_XLSX), "price_v2.xlsx", importer.load_overrides(V2_OVERRIDES_YAML))
        importer.activate(v2b)
        q = E.quote(store.active_catalog(), C.get_config(), E.SV, eye("-1.00"), eye("-1.00"), CLEAR)
        self.assertTrue(q.cards)

    def test_management_commands(self):
        out = io.StringIO()
        call_command("import_lens_prices_v2", V3_DIR, "--dry-run", "--quiet-warnings", stdout=out)
        self.assertIn("Dry run: nothing was saved.", out.getvalue())
        self.assertIn("overrides applied: 18", out.getvalue())
        call_command("import_lens_prices_v2", ECON, PREM, "--quiet-warnings", "--label", "cmd",
                     stdout=io.StringIO())
        vid = PriceTableVersion.objects.get(label="cmd").pk
        call_command("lens_price_version", "activate", str(vid), stdout=io.StringIO())
        self.assertEqual(store.active_version().pk, vid)
        call_command("lens_price_version", "rollback", stdout=io.StringIO())
        self.assertEqual(store.active_version().pk, self.v1.pk)

    def test_settings_row(self):
        s = LensPricingSettings.load()
        s.enforce_limitation = False
        s.overrides = {"gradient_80gb_always_custom": True,
                       "stock_quarter_rule": {"enabled": True, "mode": "quarter_step", "from_band": 0,
                                              "to_band": 1}}
        s.save()
        cfg = C.get_config()
        self.assertEqual((cfg["enforce_limitation"], cfg["gradient_80gb_always_custom"],
                          cfg["stock_quarter_rule"]["mode"]), (False, True, "quarter_step"))


# ── database: API ────────────────────────────────────────────────────────────

class ApiTests(_Imported):
    def setUp(self):
        super().setUp()
        self.c = APIClient()
        self.c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"

    def post(self, url, body):
        return self.c.post(f"/api/lens-workflow/v2/{url}/", body, format="json")

    def test_config(self):
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c["label"] for c in r.data["categories"]],
                         ["Single Vision", "Bifocal", "Progressive", "Readers", "Non-prescription"])
        self.assertEqual(r.data["add"]["min"], "0.75")
        self.assertEqual(r.data["add_ranges"], {"BIFOCAL": {"min": "1.00", "max": "3.50", "step": "0.25"},
                                                "PROGRESSIVE": {"min": "0.75", "max": "3.50", "step": "0.25"}})
        self.assertEqual([x["display_name"] for x in r.data["lines"]], ["Digital Relax Elite", "Digital Relax Core"])    # Elite first (deck slides 14-18)

    def test_quote_shape(self):
        rx = {"category": "SINGLE_VISION", "od": {"sph": "-3.00", "cyl": "-1.50"},
              "os": {"sph": "-3.00", "cyl": "-1.50"}, "selection": {"lens_type": "CLEAR", "coating": "N"}}
        r = self.post("quote", rx)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([c["line"] for c in r.data["cards"]], ["premium", "economic"])
        econ = r.data["cards"][1]
        self.assertEqual((econ["display_name"], econ["recommended"]["index"], econ["recommended"]["price"]),
                         ("Digital Relax Core", "1.67", "34.95"))
        self.assertTrue(econ["recommended"]["rationale"].startswith("Our ultra"))
        self.assertEqual([(f["index"], f["label"]) for f in econ["folded"]], [("1.60", "AVAILABLE"),
                                                                              ("1.74", "AVAILABLE")])
        self.assertEqual(econ["recommended"]["coating_deltas"], {"BLUE": "5.00"})
        self.assertEqual(len(econ["options"]), 3)            # old field kept: recommended + folded
        self.assertEqual(r.data["cards"][0]["folded"], [])    # Elite: one option only

    def test_add_validation(self):
        base = {"selection": {"lens_type": "CLEAR"}}
        bad = self.post("quote", dict(base, category="BIFOCAL", od={"sph": "-1", "add": "0.75"},
                                      os={"sph": "-1", "add": "0.75"}))
        self.assertEqual(bad.status_code, 400)
        self.assertIn("between +1.00 and +3.50 for bifocal", bad.data["detail"])
        ok = self.post("quote", dict(base, category="PROGRESSIVE", od={"sph": "-1", "add": "0.75"},
                                     os={"sph": "-1", "add": "0.75"}))
        self.assertEqual(ok.status_code, 200)
        bad = self.post("quote", dict(base, category="PROGRESSIVE", od={"sph": "-1", "add": "0.50"},
                                      os={"sph": "-1", "add": "0.50"}))
        self.assertEqual(bad.status_code, 400)

    def test_reader_quote_both_lines(self):
        r = self.post("reader-quote", {"power": "2.25"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([(o["display_name"], o["label"], o["index"], o["price"]) for o in r.data["options"]],
                         [("Digital Relax Elite", "Clear", "1.60", "34.95"),
                          ("Digital Relax Elite", "Blue Light Filtering", "1.60", "44.95"),
                          ("Digital Relax Core", "Clear", "1.60", "14.95"),
                          ("Digital Relax Core", "Blue Light Filtering", "1.60", "19.95")])

    def test_unavailable_and_max_cyl(self):
        r = self.post("quote", {"category": "BIFOCAL", "od": {"sph": "-4.50", "cyl": "-0.50", "add": "2"},
                                "os": {"sph": "-4.50", "cyl": "-0.50", "add": "2"},
                                "selection": {"lens_type": "CLEAR", "coating": "BLUE"}})
        self.assertEqual((r.data["cards"], r.data["unavailable_reason"]), ([], E.REASON_NO_RX))
        r = self.post("selections", {"category": "SINGLE_VISION", "od": {"sph": "-1", "cyl": "-6.50"},
                                     "os": {"sph": "-1"}})
        self.assertEqual(r.data["unavailable_reason"], "Max CYL is 6.00D")

    def test_sunglasses_api_only_allows_sun_lenses(self):
        from Order.tests import _frame
        sun_frame = _frame("API-SUN-1", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])

        # Optical / missing category returns CLEAR, PHOTOCHROMIC, SUN
        base_rx = {"category": "SINGLE_VISION", "od": {"sph": "-1.00"}, "os": {"sph": "-1.00"}}
        r_opt = self.post("selections", base_rx)
        self.assertEqual(r_opt.status_code, 200)
        self.assertEqual({s["lens_type"] for s in r_opt.data["selections"]}, {"CLEAR", "PHOTOCHROMIC", "SUN"})

        # Sunglasses by product_category or sku returns ONLY SUN
        for extra in ({"product_category": "sunglasses"}, {"sku": sun_frame.sku}):
            r_sun = self.post("selections", {**base_rx, **extra})
            self.assertEqual(r_sun.status_code, 200)
            self.assertTrue(r_sun.data["selections"])
            self.assertEqual({s["lens_type"] for s in r_sun.data["selections"]}, {"SUN"})

            # Quote rejects CLEAR and PHOTOCHROMIC
            r_clear = self.post("quote", {**base_rx, **extra, "selection": {"lens_type": "CLEAR", "coating": "N"}})
            self.assertEqual(r_clear.status_code, 400)
            self.assertIn("sun lenses", r_clear.data["detail"].lower())

            r_photo = self.post("quote", {
                **base_rx, **extra, "selection": {"lens_type": "PHOTOCHROMIC", "color": "gray", "coating": "N"},
            })
            self.assertEqual(r_photo.status_code, 400)

            # Quote allows SUN
            r_ok = self.post("quote", {
                **base_rx, **extra,
                "selection": {"lens_type": "SUN", "tint": "SOLID", "color": "gray", "depth": 80, "coating": "N"},
            })
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.data["cards"])

            # Reader quote rejected for sunglasses
            r_reader = self.post("reader-quote", {"power": "1.50", **extra})
            self.assertEqual(r_reader.status_code, 400)


# ── database: cart / order ───────────────────────────────────────────────────

class CartTests(_Imported):
    def setUp(self):
        super().setUp()
        from Order.tests import _frame
        self.frame = _frame("V3-TEST-1", "20.00")
        self.c = APIClient(enforce_csrf_checks=False)
        self.c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"

    def _rx(self, **kw):
        from Prescription.testing import rx_via_api
        base = dict(sphere_r=-3.0, sphere_l=-3.0, cylinder_r=0, cylinder_l=0, pd_l=31.5, pd_r=31.5)
        base.update(kw)
        return rx_via_api(self.c, **base)

    def _create(self, selection, rx=None):
        body = {"frame": {"sku": self.frame.sku}, "lens_selection": selection}
        if rx is not None:
            body["prescription"] = {"id": rx.id}
        return self.c.post("/api/order/createcompleteset", body, format="json")

    def test_cart_item_priced_and_named(self):
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "premium", "index": "1.60"}
        r = self._create(sel, self._rx())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["sub_total"], "44.95")                    # 20.00 + P!O5 24.95
        self.assertIn("Digital Relax Elite · Index 1.60", r.data["lens_summary"])

    def test_index_chosen_then_blue_coating(self):
        # The customer keeps 1.60 and adds Blue Light: 14.95 + 5.00
        rx = self._rx(sphere_r=-2.5, sphere_l=-2.5, cylinder_r=-1, cylinder_l=-1, axis_r=90, axis_l=90)
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "BLUE", "line": "economic",
               "index": "1.60"}
        r = self._create(sel, rx)
        self.assertEqual((r.status_code, r.data.get("sub_total")), (201, "39.95"), r.content)

    def test_premium_150_in_cart(self):
        rx = self._rx(sphere_r=-0.5, sphere_l=-0.5, add_r=2.0, add_l=2.0)
        sel = {"category": "BIFOCAL", "lens_type": "CLEAR", "coating": "N", "line": "premium", "index": "1.50"}
        r = self._create(sel, rx)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["sub_total"], "69.95")                    # 20 + P!O47 49.95
        self.assertIn("Digital Relax Elite · Index 1.50", r.data["lens_summary"])
        self.assertNotIn("free upgrade", r.data["lens_summary"].lower())
        from Order.models import CompleteSet
        snap = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot
        self.assertEqual((snap["index"], snap["charged_index"], snap["free_upgrade"], snap["material"]),
                         ("1.50", "1.50", False, "CR-39"))

    def test_sun_150_then_blue_in_cart(self):
        """Regression (R10): Premium SV sun -0.50, index 1.50 picked, then Blue
        Light — the cart used to answer 400 "no longer available"."""
        rx = self._rx(sphere_r=-0.5, sphere_l=-0.5)
        sel = {"category": "SINGLE_VISION", "lens_type": "SUN", "tint": "SOLID", "color": "gray", "depth": 50,
               "coating": "BLUE", "line": "premium", "index": "1.50"}
        r = self._create(sel, rx)
        self.assertEqual((r.status_code, r.data.get("sub_total")), (201, "99.95"), r.content)   # 20 + P!O34

    def test_stock_rule_in_cart(self):
        rx = self._rx(sphere_r=-2.0, sphere_l=-2.0, cylinder_r=-0.25, cylinder_l=-0.5, axis_r=90, axis_l=90)
        sel = {"category": "SINGLE_VISION", "lens_type": "SUN", "tint": "SOLID", "color": "gray", "depth": 80,
               "coating": "N", "line": "economic", "index": "1.60"}
        r = self._create(sel, rx)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["sub_total"], "69.95")                    # 20 + E!P115 49.95 (right eye 0.25)

    def test_readers_lines(self):
        r = self._create({"category": "READERS", "power": "2.25", "coating": "BLUE", "line": "premium"})
        self.assertEqual((r.status_code, r.data.get("sub_total")), (201, "64.95"), r.content)   # P!O107 44.95
        r = self._create({"category": "READERS", "power": "2.25", "coating": "BLUE"})        # old item: no line
        self.assertEqual((r.status_code, r.data.get("sub_total")), (201, "39.95"), r.content)   # 20 + E!O321 19.95

    def test_non_rx(self):
        r = self._create({"category": "NON_RX", "lens_type": "SUN", "tint": "POLARIZED",
                          "color": "night-vision-yellow", "coating": "N", "line": "economic", "index": "1.50"})
        self.assertEqual((r.status_code, r.data.get("sub_total")), (201, "59.95"), r.content)   # E!O151

    def test_add_checked_at_cart(self):
        sel = {"category": "BIFOCAL", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.56"}
        r = self._create(sel, self._rx(sphere_r=-1, sphere_l=-1, add_r=0.75, add_l=0.75))
        self.assertEqual(r.status_code, 400)
        self.assertIn("between +1.00 and +3.50", str(r.content))
        r = self._create(sel, self._rx(sphere_r=-1, sphere_l=-1, add_r=1.0, add_l=1.0))
        self.assertEqual(r.status_code, 201, r.content)

    def test_open_cart_reprices_after_new_version_but_paid_order_does_not(self):
        rx = self._rx(sphere_r=-1, sphere_l=-1)
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.56"}
        paid = self._create(sel, rx).data["id"]
        open_ = self._create(sel, rx).data["id"]
        from Order.models import CompleteSet, OrderInfo
        order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        cs = CompleteSet.objects.get(pk=paid)
        cs.order = order
        cs.save()
        self.assertEqual(str(cs.sub_total), "24.95")                       # 20 + E!O4 4.95
        v2, _ = importer.import_file(_v3_bytes(_modified(ECON, {"Economic Final!O4": 7.95})), "x", OV)
        importer.activate(v2)
        o = CompleteSet.objects.get(pk=open_)
        o.save()
        self.assertEqual(str(o.sub_total), "27.95")
        p = CompleteSet.objects.get(pk=paid)
        p.save()
        self.assertEqual(str(p.sub_total), "24.95")

    def test_option_no_longer_offered(self):
        r = self._create({"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N",
                          "line": "economic", "index": "1.74"}, self._rx(sphere_r=-0.25, sphere_l=-0.25))
        self.assertEqual(r.status_code, 400)                                # 1.74 starts at -1.00 (E!N18)

    def test_legacy_cart_items_unchanged(self):
        r = self.c.post("/api/order/createcompleteset", {"frame": {"sku": self.frame.sku}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["sub_total"], "20.00")

    def test_sunglasses_cart_rejects_clear_photochromic_readers_and_allows_sun(self):
        from Order.tests import _frame
        sun_frame = _frame("CART-SUN-1", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])
        sun_frame.online = True
        sun_frame.stock = 5
        sun_frame.save(update_fields=["online", "stock"])
        rx = self._rx(sphere_r=-1.5, sphere_l=-1.5)

        for bad_sel in (
            {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.56"},
            {"category": "SINGLE_VISION", "lens_type": "PHOTOCHROMIC", "color": "gray", "coating": "N",
             "line": "economic", "index": "1.56"},
            {"category": "READERS", "power": "1.50", "coating": "N", "line": "economic"},
        ):
            body = {"frame": {"sku": sun_frame.sku}, "lens_selection": bad_sel}
            if bad_sel["category"] != "READERS":
                body["prescription"] = {"id": rx.id}
            res = self.c.post("/api/order/createcompleteset", body, format="json")
            self.assertEqual(res.status_code, 400, (bad_sel, res.content))
            self.assertIn("sun lenses", str(res.content).lower())

        # Prescription SUN lens succeeds on sunglasses frame
        ok_sel = {
            "category": "SINGLE_VISION", "lens_type": "SUN", "tint": "SOLID",
            "color": "gray", "depth": 80, "coating": "N", "line": "economic", "index": "1.56",
        }
        res_ok = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": sun_frame.sku}, "lens_selection": ok_sel, "prescription": {"id": rx.id}},
            format="json",
        )
        self.assertEqual(res_ok.status_code, 201, res_ok.content)
        self.assertEqual(res_ok.data["sub_total"], "44.90")  # 24.95 frame + 19.95 SUN lens (PR #31 price table)

    def test_sunglasses_non_rx_direct_add_server_priced_and_enforces_stock_and_category(self):
        from Order.tests import _frame
        sun_frame = _frame("CART-SUN-NONRX", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])
        sun_frame.online = True
        sun_frame.stock = 3
        sun_frame.save(update_fields=["online", "stock"])

        sel = {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True}

        # Client tampered price ($0.01) is ignored; server prices at frame price + $0.00
        res = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_selection": sel,
                "sub_total": 0.01,
                "frontend_price_snapshot": {"frame": 0.01, "lens": 0, "coatings": {}},
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["sub_total"], "24.95")
        self.assertFalse(res.data["price_check"]["match"])
        self.assertEqual(res.data["price_check"]["backend_sub_total"], 24.95)
        self.assertIs(res.data["is_prescription_required"], False)
        self.assertEqual(res.data["lens_type"], "Non-prescription")
        self.assertIn("Sun Lenses (Included)", res.data["lens_summary"])

        # Rejects optical frame attempting to use $0 non_rx_sunglasses
        self.frame.online = True
        self.frame.stock = 5
        self.frame.save(update_fields=["online", "stock"])
        res_opt = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": self.frame.sku}, "lens_selection": sel},
            format="json",
        )
        self.assertEqual(res_opt.status_code, 400)

        # Rejects offline sunglasses frame (409 frame_unavailable at API edge + LensUnavailable in cart.price)
        from Order.models import CompleteSet
        from lens_workflow.pricing_v2 import cart as cart_v2
        from lens_workflow.pricing_v2.cart import LensUnavailable
        sun_frame.online = False
        sun_frame.save(update_fields=["online"])
        res_offline = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": sun_frame.sku}, "lens_selection": sel},
            format="json",
        )
        self.assertEqual(res_offline.status_code, 409)
        self.assertEqual(res_offline.data.get("code"), "frame_unavailable")
        with self.assertRaises(LensUnavailable):
            cart_v2.price(CompleteSet(frame=sun_frame, lens_selection=sel))

        # Rejects zero-stock sunglasses frame
        sun_frame.online = True
        sun_frame.stock = 0
        sun_frame.save(update_fields=["online", "stock"])
        res_oos = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": sun_frame.sku}, "lens_selection": sel},
            format="json",
        )
        self.assertEqual(res_oos.status_code, 409)
        self.assertEqual(res_oos.data.get("code"), "frame_unavailable")
        with self.assertRaises(LensUnavailable):
            cart_v2.price(CompleteSet(frame=sun_frame, lens_selection=sel))

    def test_sunglasses_legacy_lens_ids_enforce_sun_only_on_create_edit_and_preserve_paid_and_optical(self):
        from decimal import Decimal
        from Order.models import CompleteSet, OrderInfo
        from Order.tests import _frame
        from lens_workflow.models import (
            LensCoating,
            LensColorOption,
            LensFunctionPath,
            LensIndexOption,
            LensReaderStrength,
            LensType,
        )
        from lens_workflow.pricing import (
            lens_total_for_complete_set,
            line_items_for_complete_set,
        )

        sun_frame = _frame("CART-SUN-LEG", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])
        sun_frame.online = True
        sun_frame.stock = 5
        sun_frame.save(update_fields=["online", "stock"])

        svd = LensType.objects.create(code="LEG_SVD", label="Single Vision", is_prescription_required=True)
        reader_lt = LensType.objects.create(
            code="LEG_READER", label="Readers", is_prescription_required=False, is_reader=True,
        )
        clear_fp = LensFunctionPath.objects.create(
            lens_type=svd, function_code="CLEAR", function_label="Clear",
        )
        photo_fp = LensFunctionPath.objects.create(
            lens_type=svd, function_code="PHOTOCHROMIC", function_label="Photochromic",
        )
        blue_fp = LensFunctionPath.objects.create(
            lens_type=svd, function_code="BLUE_LIGHT_FILTERING", function_label="Blue Light",
        )
        sun_fp = LensFunctionPath.objects.create(
            lens_type=svd, function_code="SUN", function_label="Sun",
        )
        sun_solid = LensFunctionPath.objects.create(
            lens_type=svd, function_code="SUN", sun_type="SOLID", function_label="Solid Tint", extra_price=Decimal("10.00"),
        )
        photo_color = LensColorOption.objects.create(function_path=photo_fp, color_name="Photo Gray")
        sun_color = LensColorOption.objects.create(function_path=sun_solid, color_name="80% Gray")
        idx_156 = LensIndexOption.objects.create(
            lens_type=svd, tier="standard", option_label="1.56", index_value=Decimal("1.56"), price=Decimal("15.00"),
        )
        reader_str = LensReaderStrength.objects.create(
            strength_value=Decimal("1.50"), label="+1.50", price=Decimal("9.95"),
        )
        blue_coat, _ = LensCoating.objects.get_or_create(
            code=LensCoating.Code.BLUE_LIGHT_FILTERING,
            defaults={"label": "Blue Light", "price": Decimal("5.00")},
        )
        rx = self._rx(sphere_r=-1.5, sphere_l=-1.5)

        # Create: legacy non-SUN configurations on sunglasses are rejected (400, same SUN-only message)
        for bad_payload in (
            {"frame": {"sku": sun_frame.sku}, "lens_type": svd.id, "function_path": clear_fp.id,
             "index_option": idx_156.id, "prescription": {"id": rx.id}},
            {"frame": {"sku": sun_frame.sku}, "lens_type": svd.id, "function_path": photo_fp.id,
             "color_option": photo_color.id, "index_option": idx_156.id, "prescription": {"id": rx.id}},
            {"frame": {"sku": sun_frame.sku}, "lens_type": svd.id, "function_path": blue_fp.id,
             "index_option": idx_156.id, "prescription": {"id": rx.id}},
            {"frame": {"sku": sun_frame.sku}, "lens_type": reader_lt.id, "reader_strength": reader_str.id},
            {"frame": {"sku": sun_frame.sku}, "reader_strength": reader_str.id},
            {"frame": {"sku": sun_frame.sku}, "lens_type": svd.id, "index_option": idx_156.id,
             "prescription": {"id": rx.id}},
            {"frame": {"sku": sun_frame.sku}, "lens_type": svd.id, "function_path": sun_fp.id,
             "color_option": photo_color.id, "index_option": idx_156.id, "prescription": {"id": rx.id}},
            {"frame": {"sku": sun_frame.sku}, "coatings": [blue_coat.id]},
        ):
            res = self.c.post("/api/order/createcompleteset", bad_payload, format="json")
            self.assertEqual(res.status_code, 400, (bad_payload, res.content))
            self.assertIn("sun lenses", str(res.content).lower())

        # Create: valid legacy SUN configuration on sunglasses succeeds
        ok_legacy = {
            "frame": {"sku": sun_frame.sku},
            "lens_type": svd.id,
            "function_path": sun_fp.id,
            "tint_type": sun_solid.id,
            "color_option": sun_color.id,
            "index_option": idx_156.id,
            "prescription": {"id": rx.id},
        }
        res_ok = self.c.post("/api/order/createcompleteset", ok_legacy, format="json")
        self.assertEqual(res_ok.status_code, 201, res_ok.content)
        sun_set_id = res_ok.data["id"]

        # Edit (PATCH): switching a sunglasses set to legacy CLEAR or READER is rejected and DB stays intact
        for bad_patch in (
            {"function_path": clear_fp.id, "tint_type": None, "color_option": None},
            {"function_path": photo_fp.id, "tint_type": None, "color_option": photo_color.id},
            {"lens_type": reader_lt.id, "function_path": None, "tint_type": None,
             "color_option": None, "index_option": None, "reader_strength": reader_str.id},
        ):
            res_patch = self.c.patch(
                f"/api/order/updatecompleteset/{sun_set_id}", bad_patch, format="json",
            )
            self.assertEqual(res_patch.status_code, 400, (bad_patch, res_patch.content))
            self.assertIn("sun lenses", str(res_patch.content).lower())
        still_sun = CompleteSet.objects.get(pk=sun_set_id)
        self.assertEqual(still_sun.function_path_id, sun_fp.id)
        self.assertEqual(still_sun.tint_type_id, sun_solid.id)

        # Edit (PATCH): clearing v2 lens_selection and switching to legacy CLEAR is also rejected
        v2_sun = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_selection": {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True},
            },
            format="json",
        )
        self.assertEqual(v2_sun.status_code, 201, v2_sun.content)
        res_v2_to_clear = self.c.patch(
            f"/api/order/updatecompleteset/{v2_sun.data['id']}",
            {"lens_selection": None, "lens_type": svd.id, "function_path": clear_fp.id, "index_option": idx_156.id},
            format="json",
        )
        self.assertEqual(res_v2_to_clear.status_code, 400, res_v2_to_clear.content)
        self.assertIn("sun lenses", str(res_v2_to_clear.content).lower())

        # Optical frame with legacy CLEAR and READER still succeeds unchanged
        res_opt_clear = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": self.frame.sku}, "lens_type": svd.id, "function_path": clear_fp.id,
             "index_option": idx_156.id, "prescription": {"id": rx.id}},
            format="json",
        )
        self.assertEqual(res_opt_clear.status_code, 201, res_opt_clear.content)
        res_opt_reader = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": self.frame.sku}, "lens_type": reader_lt.id, "reader_strength": reader_str.id},
            format="json",
        )
        self.assertEqual(res_opt_reader.status_code, 201, res_opt_reader.content)

        # Paid/frozen order containing a pre-existing legacy sunglasses set does not break
        paid_order = OrderInfo.objects.create(email="paid@example.com", payment_status="PAID", refound_amount=0)
        frozen_set = CompleteSet(
            order=paid_order, frame=sun_frame, lens_type=svd, function_path=clear_fp,
            index_option=idx_156, prescription=rx,
        )
        self.assertEqual(lens_total_for_complete_set(frozen_set), Decimal("15.00"))
        self.assertIsNone(line_items_for_complete_set(frozen_set))

        # Open-cart pre-existing legacy non-SUN set on a frame recategorized to sunglasses
        # surfaces an unavailable line item instead of crashing cart GET
        open_bad = CompleteSet(
            frame=sun_frame, lens_type=svd, function_path=clear_fp, index_option=idx_156,
        )
        items = line_items_for_complete_set(open_bad)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["unavailable"])
        self.assertIn("sun lenses", items[0]["label"].lower())

    def test_sunglasses_non_rx_shortcut_rejects_conflicting_inputs(self):
        from decimal import Decimal
        from django.core.files.uploadedfile import SimpleUploadedFile
        from Order.tests import _frame
        from Prescription.models import PrescriptionPrism, PrescriptionUpload
        from lens_workflow.models import LensCoating, LensFunctionPath, LensType

        sun_frame = _frame("CART-SUN-CONFLICT", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])
        sun_frame.online = True
        sun_frame.stock = 5
        sun_frame.save(update_fields=["online", "stock"])

        base_sel = {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True}
        rx = self._rx(sphere_r=-1.5, sphere_l=-1.5)
        rx_prism = self._rx(sphere_r=-1.0, sphere_l=-1.0)
        PrescriptionPrism.objects.create(
            prescription=rx_prism,
            horizontal_value_r=Decimal("1.00"),
            horizontal_direction_r="IN",
        )

        # Create a session-owned prescription upload using this session's cart_owner_token
        seed = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": sun_frame.sku}, "lens_selection": base_sel},
            format="json",
        )
        self.assertEqual(seed.status_code, 201, seed.content)
        session_token = self.c.session["cart_owner_token"]
        upload = PrescriptionUpload.objects.create(
            guest_token=session_token,
            file=SimpleUploadedFile("rx.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            original_name="rx.pdf",
            content_type="application/pdf",
            size=9,
        )

        svd = LensType.objects.create(code="CONF_SVD", label="Single Vision", is_prescription_required=True)
        sun_fp = LensFunctionPath.objects.create(lens_type=svd, function_code="SUN", function_label="Sun")
        blue_coat, _ = LensCoating.objects.get_or_create(
            code=LensCoating.Code.BLUE_LIGHT_FILTERING,
            defaults={"label": "Blue Light", "price": Decimal("5.00")},
        )

        # 1. Attached prescription (with and without prism) rejected
        for bad_rx in (rx, rx_prism):
            res = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": sun_frame.sku}, "lens_selection": base_sel, "prescription": {"id": bad_rx.id}},
                format="json",
            )
            self.assertEqual(res.status_code, 400, res.content)
            self.assertIn("cannot include", str(res.content).lower())

        # 2. Attached prescription upload rejected
        res_up = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_selection": base_sel,
                "prescription_upload": str(upload.id),
            },
            format="json",
        )
        self.assertEqual(res_up.status_code, 400, res_up.content)
        self.assertIn("cannot include", str(res_up.content).lower())

        # 3. Additional incompatible lens_selection configuration rejected
        for bad_sel in (
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "tint": "POLARIZED"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "color": "gray"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "depth": 80},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "coating": "BLUE"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "line": "economic"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "index": "1.60"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "power": "1.50"},
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True, "prism": True},
            {"category": "SINGLE_VISION", "lens_type": "SUN", "non_rx_sunglasses": True},
        ):
            res = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": sun_frame.sku}, "lens_selection": bad_sel},
                format="json",
            )
            self.assertEqual(res.status_code, 400, (bad_sel, res.content))

        # 4. Additional legacy lens configuration alongside non_rx_sunglasses rejected
        for extra_fields in (
            {"lens_type": svd.id},
            {"function_path": sun_fp.id},
            {"density": "80%"},
            {"coatings": [blue_coat.id]},
        ):
            payload = {"frame": {"sku": sun_frame.sku}, "lens_selection": base_sel}
            payload.update(extra_fields)
            res = self.c.post("/api/order/createcompleteset", payload, format="json")
            self.assertEqual(res.status_code, 400, (extra_fields, res.content))

        # 5. PATCH from an Rx sunglasses set to non_rx_sunglasses without clearing Rx/upload fails,
        #    and succeeds once Rx & upload are explicitly cleared.
        rx_sun = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_selection": {
                    "category": "SINGLE_VISION", "lens_type": "SUN", "tint": "SOLID",
                    "color": "gray", "depth": 80, "coating": "N", "line": "economic", "index": "1.56",
                },
                "prescription": {"id": rx.id},
                "prescription_upload": str(upload.id),
            },
            format="json",
        )
        self.assertEqual(rx_sun.status_code, 201, rx_sun.content)
        rx_set_id = rx_sun.data["id"]

        res_patch_conflict = self.c.patch(
            f"/api/order/updatecompleteset/{rx_set_id}",
            {"lens_selection": base_sel},
            format="json",
        )
        self.assertEqual(res_patch_conflict.status_code, 400, res_patch_conflict.content)

        res_patch_clean = self.c.patch(
            f"/api/order/updatecompleteset/{rx_set_id}",
            {"lens_selection": base_sel, "prescription": None, "prescription_upload": None},
            format="json",
        )
        self.assertEqual(res_patch_clean.status_code, 200, res_patch_clean.content)
        self.assertEqual(res_patch_clean.data["sub_total"], "24.95")

        # 6. Coatings PATCH P2: switching a coated Rx sunglasses set to non_rx_sunglasses
        #    in ONE PATCH with coatings: [] succeeds atomically; omitted/nonempty coatings
        #    and direct ORM saves remain rejected; failed PATCH rolls back coatings & Rx.
        from Order.models import CompleteSet
        from lens_workflow.pricing import LensNotOffered
        oleo_coat, _ = LensCoating.objects.get_or_create(
            code="oleo_p2", defaults={"label": "Oleophobic", "price": Decimal("15.00")},
        )
        coated_rx = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_selection": {
                    "category": "SINGLE_VISION", "lens_type": "SUN", "tint": "SOLID",
                    "color": "gray", "depth": 80, "coating": "N", "line": "economic", "index": "1.56",
                },
                "prescription": {"id": rx.id},
                "prescription_upload": str(upload.id),
            },
            format="json",
        )
        self.assertEqual(coated_rx.status_code, 201, coated_rx.content)
        coated_id = coated_rx.data["id"]
        # Legacy coatings can no longer be sent next to a v2 selection through
        # the API (PR #31), so seed the stale legacy-coated v2 row directly.
        CompleteSet.objects.get(pk=coated_id).coatings.add(blue_coat)
        orig_obj = CompleteSet.objects.get(pk=coated_id)
        orig_subtotal = orig_obj.sub_total
        self.assertEqual(list(orig_obj.coatings.values_list("id", flat=True)), [blue_coat.id])

        # Omitted coatings → 400
        res_omit = self.c.patch(
            f"/api/order/updatecompleteset/{coated_id}",
            {"lens_selection": base_sel, "prescription": None, "prescription_upload": None},
            format="json",
        )
        self.assertEqual(res_omit.status_code, 400, res_omit.content)

        # Nonempty coatings → 400
        res_nonempty = self.c.patch(
            f"/api/order/updatecompleteset/{coated_id}",
            {
                "lens_selection": base_sel,
                "prescription": None,
                "prescription_upload": None,
                "coatings": [blue_coat.id],
            },
            format="json",
        )
        self.assertEqual(res_nonempty.status_code, 400, res_nonempty.content)

        # Invalid selection / un-cleared Rx alongside coatings: [] → 400 and rolls back coatings, Rx, subtotal
        res_rollback = self.c.patch(
            f"/api/order/updatecompleteset/{coated_id}",
            {
                "lens_selection": base_sel,
                "prescription_upload": None,
                "coatings": [],
            },
            format="json",
        )
        self.assertEqual(res_rollback.status_code, 400, res_rollback.content)
        after_rb = CompleteSet.objects.get(pk=coated_id)
        self.assertEqual(list(after_rb.coatings.values_list("id", flat=True)), [blue_coat.id])
        self.assertEqual(after_rb.prescription_id, rx.id)
        self.assertEqual(after_rb.prescription_upload_id, upload.id)
        self.assertEqual(after_rb.sub_total, orig_subtotal)

        # Direct ORM save with coatings still attached → rejected
        direct_cs = CompleteSet.objects.get(pk=coated_id)
        direct_cs.lens_selection = base_sel
        direct_cs.prescription = None
        direct_cs.prescription_upload = None
        with self.assertRaises(LensNotOffered):
            direct_cs.save()

        # Normal nonempty coating replacement still works (on v2 set: M2M updated; on legacy set: M2M + subtotal updated)
        res_replace = self.c.patch(
            f"/api/order/updatecompleteset/{coated_id}",
            {"coatings": [oleo_coat.id]},
            format="json",
        )
        # PR #31: legacy coatings next to a v2 selection are refused.
        self.assertEqual(res_replace.status_code, 400, res_replace.content)
        replaced = CompleteSet.objects.get(pk=coated_id)
        self.assertEqual(list(replaced.coatings.values_list("id", flat=True)), [blue_coat.id])
        self.assertEqual(replaced.sub_total, orig_subtotal)

        # One PATCH clearing Rx, upload, and coatings: [] → 200, empty M2M, frame-only $24.95
        res_clear = self.c.patch(
            f"/api/order/updatecompleteset/{coated_id}",
            {
                "lens_selection": base_sel,
                "prescription": None,
                "prescription_upload": None,
                "coatings": [],
            },
            format="json",
        )
        self.assertEqual(res_clear.status_code, 200, res_clear.content)
        self.assertEqual(res_clear.data["sub_total"], "24.95")
        self.assertEqual(res_clear.data["coatings"], [])
        cleared = CompleteSet.objects.get(pk=coated_id)
        self.assertEqual(list(cleared.coatings.all()), [])
        self.assertIsNone(cleared.prescription_id)
        self.assertIsNone(cleared.prescription_upload_id)
        self.assertEqual(cleared.sub_total, Decimal("24.95"))

        # Legacy coated sunglasses set: normal coating replacement updates subtotal,
        # and switching to non_rx_sunglasses in ONE PATCH with coatings: [] succeeds.
        legacy_coated = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": sun_frame.sku},
                "lens_type": svd.id,
                "function_path": sun_fp.id,
                "coatings": [blue_coat.id],
            },
            format="json",
        )
        self.assertEqual(legacy_coated.status_code, 201, legacy_coated.content)
        legacy_id = legacy_coated.data["id"]
        legacy_orig_total = CompleteSet.objects.get(pk=legacy_id).sub_total

        res_leg_rep = self.c.patch(
            f"/api/order/updatecompleteset/{legacy_id}",
            {"coatings": [oleo_coat.id]},
            format="json",
        )
        self.assertEqual(res_leg_rep.status_code, 200, res_leg_rep.content)
        leg_after_rep = CompleteSet.objects.get(pk=legacy_id)
        self.assertEqual(list(leg_after_rep.coatings.values_list("id", flat=True)), [oleo_coat.id])
        self.assertEqual(leg_after_rep.sub_total, legacy_orig_total - blue_coat.price + oleo_coat.price)

        res_leg_to_nonrx = self.c.patch(
            f"/api/order/updatecompleteset/{legacy_id}",
            {
                "lens_selection": base_sel,
                "lens_type": None,
                "function_path": None,
                "coatings": [],
            },
            format="json",
        )
        self.assertEqual(res_leg_to_nonrx.status_code, 200, res_leg_to_nonrx.content)
        self.assertEqual(res_leg_to_nonrx.data["sub_total"], "24.95")
        self.assertEqual(res_leg_to_nonrx.data["coatings"], [])
        self.assertEqual(list(CompleteSet.objects.get(pk=legacy_id).coatings.all()), [])

    def test_equal_price_coating_replacement_preserves_subtotal(self):
        """Replacing one coating with a different equal-price coating must not
        leave the intermediate post_remove subtotal persisted in the DB."""
        from decimal import Decimal
        from Order.models import CompleteSet
        from lens_workflow.models import LensCoating, LensFunctionPath, LensType

        svd = LensType.objects.create(code="EQ_SVD", label="Single Vision", is_prescription_required=False)
        clear_fp = LensFunctionPath.objects.create(lens_type=svd, function_code="CLEAR", function_label="Clear")
        coat_a, _ = LensCoating.objects.get_or_create(
            code="eq_coat_a", defaults={"label": "Coating A", "price": Decimal("15.00")},
        )
        coat_b, _ = LensCoating.objects.get_or_create(
            code="eq_coat_b", defaults={"label": "Coating B", "price": Decimal("15.00")},
        )

        created = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": self.frame.sku},
                "lens_type": svd.id,
                "function_path": clear_fp.id,
                "coatings": [coat_a.id],
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        cs_id = created.data["id"]
        expected_total = Decimal(str(self.frame.price)) + Decimal("15.00")
        self.assertEqual(Decimal(created.data["sub_total"]), expected_total)
        self.assertEqual(CompleteSet.objects.get(pk=cs_id).sub_total, expected_total)

        # Equal-price coating replacement via PATCH
        patched = self.c.patch(
            f"/api/order/updatecompleteset/{cs_id}",
            {"coatings": [coat_b.id]},
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.content)
        self.assertEqual(patched.data["coatings"], [coat_b.label])
        self.assertEqual(Decimal(patched.data["sub_total"]), expected_total)
        refreshed = CompleteSet.objects.get(pk=cs_id)
        self.assertEqual(list(refreshed.coatings.values_list("id", flat=True)), [coat_b.id])
        self.assertEqual(refreshed.sub_total, expected_total)

        # Equal-price coating replacement via direct ORM .set()
        refreshed.coatings.set([coat_a])
        self.assertEqual(refreshed.sub_total, expected_total)
        self.assertEqual(CompleteSet.objects.get(pk=cs_id).sub_total, expected_total)

    def test_clipon_non_rx_direct_add_priced_as_normal_clear_and_guards(self):
        from decimal import Decimal
        from Order.models import CompleteSet, OrderInfo
        from Order.tests import _frame
        from Prescription.models import PrescriptionUpload
        from lens_workflow.models import LensCoating, LensFunctionPath, LensType
        from lens_workflow.pricing_v2 import cart as cart_v2
        from lens_workflow.pricing_v2.cart import LensUnavailable, REASON_NO_TABLE

        clip_frame = _frame("CART-CLIP-NONRX", "29.95")
        clip_frame.product.category = "clipon"
        clip_frame.product.save(update_fields=["category"])
        clip_frame.online = True
        clip_frame.stock = 4
        clip_frame.save(update_fields=["online", "stock"])

        sun_frame = _frame("CART-CLIP-VS-SUN", "24.95")
        sun_frame.product.category = "sunglasses"
        sun_frame.product.save(update_fields=["category"])
        sun_frame.online = True
        sun_frame.stock = 4
        sun_frame.save(update_fields=["online", "stock"])

        self.frame.online = True
        self.frame.stock = 5
        self.frame.save(update_fields=["online", "stock"])

        clip_sel = {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True}
        sun_sel = {"category": "NON_RX", "lens_type": "SUN", "non_rx_sunglasses": True}

        # 1. Server prices clip-on direct buy identically to normal NON_RX CLEAR (standard coating N)
        #    using the lens flow's top-ordered recommended card (premium / Conant Lens 1.56 = $14.95).
        normal_res = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": clip_frame.sku},
                "lens_selection": {
                    "category": "NON_RX", "lens_type": "CLEAR", "coating": "N",
                    "line": "premium", "index": "1.56",
                },
            },
            format="json",
        )
        self.assertEqual(normal_res.status_code, 201, normal_res.content)
        self.assertEqual(normal_res.data["sub_total"], "44.90")  # 29.95 + 14.95

        # Tampered client price ($0.01 / $0 lens) is ignored; server charges $44.90 (NOT $0 lens fee)
        res = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": clip_frame.sku},
                "lens_selection": clip_sel,
                "sub_total": 0.01,
                "frontend_price_snapshot": {"frame": 0.01, "lens": 0, "coatings": {}},
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["sub_total"], normal_res.data["sub_total"])
        self.assertEqual(res.data["sub_total"], "44.90")
        self.assertFalse(res.data["price_check"]["match"])
        self.assertEqual(res.data["price_check"]["backend_sub_total"], 44.90)
        self.assertIs(res.data["is_prescription_required"], False)
        self.assertEqual(res.data["lens_type"], "Non-prescription")
        self.assertEqual(res.data["function_path"], "Clear")
        self.assertIn("Digital Relax Elite · Index 1.57", res.data["lens_summary"])
        cs_open = CompleteSet.objects.get(pk=res.data["id"])
        self.assertEqual(cs_open.lens_line, "premium")
        self.assertEqual(cs_open.price_snapshot["unit_price"], "14.95")
        self.assertTrue(cs_open.price_snapshot["non_rx_clipon"])

        # Admin CompleteSetAdmin and CompleteSetInline pass price_snapshot so shortcut labels match serializer
        from django.contrib.admin.sites import AdminSite
        from Order.admin import CompleteSetAdmin, CompleteSetInline
        site = AdminSite()
        cs_admin = CompleteSetAdmin(CompleteSet, site)
        cs_inline = CompleteSetInline(OrderInfo, site)
        self.assertEqual(cs_admin.lens_summary(cs_open), res.data["lens_summary"])
        self.assertEqual(cs_inline.lens_summary(cs_open), res.data["lens_summary"])
        self.assertIn("Digital Relax Elite · Index 1.57", cs_admin.lens_summary(cs_open))
        self.assertIn("Digital Relax Elite · Index 1.57", cs_inline.lens_summary(cs_open))

        # Accurate frontend snapshot matches cleanly (no bogus Price Updated prompt)
        res_match = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": clip_frame.sku},
                "lens_selection": clip_sel,
                "sub_total": 44.90,
                "frontend_price_snapshot": {"frame": 29.95, "lens": 14.95, "coatings": {}},
            },
            format="json",
        )
        self.assertEqual(res_match.status_code, 201, res_match.content)
        self.assertTrue(res_match.data["price_check"]["match"])

        # 2. Category isolation:
        #    - non_rx_clipon rejected for optical and sunglasses
        for wrong_sku in (self.frame.sku, sun_frame.sku):
            bad_cat = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": wrong_sku}, "lens_selection": clip_sel},
                format="json",
            )
            self.assertEqual(bad_cat.status_code, 400, (wrong_sku, bad_cat.content))
        #    - sunglasses $0 shortcut STILL rejected for clip-on
        bad_sun_on_clip = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": clip_frame.sku}, "lens_selection": sun_sel},
            format="json",
        )
        self.assertEqual(bad_sun_on_clip.status_code, 400, bad_sun_on_clip.content)

        # 3. Conflicting inputs rejected (payload keys/values, Rx, prism, upload, legacy lens config)
        from django.core.files.uploadedfile import SimpleUploadedFile
        from Prescription.models import PrescriptionPrism
        rx = self._rx(sphere_r=-1.5, sphere_l=-1.5)
        rx_prism = self._rx(sphere_r=-1.0, sphere_l=-1.0)
        PrescriptionPrism.objects.create(
            prescription=rx_prism,
            horizontal_value_r=Decimal("1.00"),
            horizontal_direction_r="IN",
        )
        session_token = self.c.session["cart_owner_token"]
        upload = PrescriptionUpload.objects.create(
            guest_token=session_token,
            file=SimpleUploadedFile("rx.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            original_name="rx.pdf",
            content_type="application/pdf",
            size=9,
        )
        for bad_rx in (rx, rx_prism):
            res_with_rx = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel, "prescription": {"id": bad_rx.id}},
                format="json",
            )
            self.assertEqual(res_with_rx.status_code, 400)
        res_with_upload = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel, "prescription_upload": str(upload.id)},
            format="json",
        )
        self.assertEqual(res_with_upload.status_code, 400)

        for bad_sel in (
            {"category": "NON_RX", "lens_type": "SUN", "non_rx_clipon": True},
            {"category": "NON_RX", "lens_type": "PHOTOCHROMIC", "non_rx_clipon": True},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "coating": "BLUE"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "tint": "SOLID"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "color": "gray"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "depth": 80},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "line": "economic"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "index": "1.56"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "power": "1.50"},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "non_rx_sunglasses": True},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": True, "prism": True},
            {"category": "SINGLE_VISION", "lens_type": "CLEAR", "non_rx_clipon": True},
            {"category": "NON_RX", "lens_type": "CLEAR", "non_rx_clipon": "true"},
        ):
            r_bad = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": clip_frame.sku}, "lens_selection": bad_sel},
                format="json",
            )
            self.assertEqual(r_bad.status_code, 400, (bad_sel, r_bad.content))

        svd = LensType.objects.create(code="CLIP_SVD", label="Single Vision", is_prescription_required=False)
        clear_fp = LensFunctionPath.objects.create(lens_type=svd, function_code="CLEAR", function_label="Clear")
        blue_coat, _ = LensCoating.objects.get_or_create(
            code="clip_blue_coat", defaults={"label": "Blue", "price": Decimal("10.00")},
        )
        r_legacy_conflict = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel, "lens_type": svd.id},
            format="json",
        )
        self.assertEqual(r_legacy_conflict.status_code, 400)

        # 4. PATCH from Rx + coated clip-on set: fails without clearing conflicts, succeeds when cleared
        rx_clip = self.c.post(
            "/api/order/createcompleteset",
            {
                "frame": {"sku": clip_frame.sku},
                "lens_selection": {
                    "category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "BLUE",
                    "line": "economic", "index": "1.56",
                },
                "prescription": {"id": rx.id},
            },
            format="json",
        )
        self.assertEqual(rx_clip.status_code, 201, rx_clip.content)
        rx_clip_id = rx_clip.data["id"]
        # PR #31 refuses legacy coatings next to a v2 selection over the API,
        # so seed the stale coated row directly.
        CompleteSet.objects.get(pk=rx_clip_id).coatings.add(blue_coat)

        patch_fail = self.c.patch(
            f"/api/order/updatecompleteset/{rx_clip_id}",
            {"lens_selection": clip_sel},
            format="json",
        )
        self.assertEqual(patch_fail.status_code, 400)

        patch_ok = self.c.patch(
            f"/api/order/updatecompleteset/{rx_clip_id}",
            {"lens_selection": clip_sel, "prescription": None, "coatings": []},
            format="json",
        )
        self.assertEqual(patch_ok.status_code, 200, patch_ok.content)
        self.assertEqual(patch_ok.data["sub_total"], "44.90")
        self.assertEqual(patch_ok.data["coatings"], [])

        # 5. Open-cart re-pricing follows active catalog/line ordering dynamically
        prem_line = LensLine.objects.get(code="premium")
        prem_line.is_active = False
        prem_line.save(update_fields=["is_active"])
        store.clear_cache()
        try:
            get_reprice = self.c.get(f"/api/order/completeset/{cs_open.pk}")
            self.assertEqual(get_reprice.status_code, 200, get_reprice.content)
            # Falls back to economic Value Lens 1.56 ($4.95) → 29.95 + 4.95 = 34.90
            self.assertEqual(get_reprice.data["sub_total"], "34.90")
            self.assertIn("Digital Relax Core · Index 1.57", get_reprice.data["lens_summary"])
        finally:
            prem_line.is_active = True
            prem_line.save(update_fields=["is_active"])
            store.clear_cache()

        # 6. Stock & offline guard (API 409 + cart.price LensUnavailable)
        clip_frame.online = False
        clip_frame.save(update_fields=["online"])
        r_off = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel},
            format="json",
        )
        self.assertEqual(r_off.status_code, 409)
        self.assertEqual(r_off.data.get("code"), "frame_unavailable")
        with self.assertRaises(LensUnavailable):
            cart_v2.price(CompleteSet(frame=clip_frame, lens_selection=clip_sel))

        clip_frame.online = True
        clip_frame.stock = 0
        clip_frame.save(update_fields=["online", "stock"])
        r_oos = self.c.post(
            "/api/order/createcompleteset",
            {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel},
            format="json",
        )
        self.assertEqual(r_oos.status_code, 409)
        self.assertEqual(r_oos.data.get("code"), "frame_unavailable")
        with self.assertRaises(LensUnavailable):
            cart_v2.price(CompleteSet(frame=clip_frame, lens_selection=clip_sel))

        clip_frame.online = True
        clip_frame.stock = 4
        clip_frame.save(update_fields=["online", "stock"])

        # 7. Paid/frozen order keeps snapshot intact even when price table is missing or frame goes offline
        paid_order = OrderInfo.objects.create(payment_status="PAID", refound_amount=Decimal("0.00"))
        paid_cs = CompleteSet.objects.get(pk=res_match.data["id"])
        paid_cs.order = paid_order
        paid_cs.save(update_fields=["order"])

        # 8. Missing active price table: clean 400 error (no crash) on create & open cart, paid stays frozen
        active_ver = store.active_version()
        PriceTableVersion.objects.filter(pk=active_ver.pk).update(status=PriceTableVersion.Status.DRAFT)
        store.clear_cache()
        try:
            r_no_table = self.c.post(
                "/api/order/createcompleteset",
                {"frame": {"sku": clip_frame.sku}, "lens_selection": clip_sel},
                format="json",
            )
            self.assertEqual(r_no_table.status_code, 400, r_no_table.content)
            self.assertIn(REASON_NO_TABLE, str(r_no_table.data))

            get_open_no_table = self.c.get(f"/api/order/completeset/{cs_open.pk}")
            self.assertEqual(get_open_no_table.status_code, 200, get_open_no_table.content)
            self.assertEqual(get_open_no_table.data["lens_unavailable"], REASON_NO_TABLE)
            self.assertIsNone(get_open_no_table.data["sub_total"])

            # Paid/frozen snapshot still returns frozen price even with no active table and offline frame
            clip_frame.online = False
            clip_frame.stock = 0
            clip_frame.save(update_fields=["online", "stock"])
            paid_cs.refresh_from_db()
            frozen_res = cart_v2.price(paid_cs)
            self.assertTrue(frozen_res["frozen"])
            self.assertEqual(frozen_res["lens_price"], Decimal("14.95"))
        finally:
            PriceTableVersion.objects.filter(pk=active_ver.pk).update(status=PriceTableVersion.Status.ACTIVE)
            store.clear_cache()
            clip_frame.online = True
            clip_frame.stock = 4
            clip_frame.save(update_fields=["online", "stock"])
        # Silence unused local warning check
        self.assertIsNotNone(clear_fp)
