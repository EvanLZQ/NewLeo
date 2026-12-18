"""Index recommendation + line names, Leon's decisions of 2026-12-17.

* RecommendationTests: engine on the real 2026-12-16/17 price files (no DB).
* PdBumpTests: the optional "large frame + narrow PD -> one index up" switch.
* NamingAndApiTests: Digital Relax Elite / Core, optional pd / product on the
  quote API, orders already placed keep their stored names.

Every expected price comes from the delivered xlsx (E! = Economic Final,
P! = Premium Final).
"""
import io
from decimal import Decimal
from decimal import Decimal as D
from types import SimpleNamespace

from django.test import SimpleTestCase
from rest_framework.test import APIClient

from lens_workflow.pricing_v2 import config as C
from lens_workflow.pricing_v2 import engine as E
from lens_workflow.pricing_v2 import importer, sheet
from lens_workflow.test_pricing_v2 import (
    BLUE, CLEAR, ECON, OV, PREM, SHEETS, _Imported, _modified, _read, catalog, eye, opts, rec, sun,
)

TRANSMISSION = {"recommendation_strategy": "transmission"}
PRICE = {"recommendation_strategy": "price"}


from django.db import migrations  # noqa: E402


class _Base(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cat = catalog()
        cls.cfg = C.defaults()

    def q(self, cat, od, os_=None, sel=CLEAR, cat_=None, **cfg):
        return E.quote(cat_ or self.cat, dict(self.cfg, **cfg), cat, od, os_ if os_ is not None else od, sel)


class RecommendationTests(_Base):
    def test_defaults(self):
        self.assertEqual(self.cfg["recommendation_strategy"], "transmission")
        self.assertEqual(self.cfg["transmission_order"], ["1.50", "1.60", "1.56", "1.67", "1.74"])
        self.assertEqual(self.cfg["pd_bump"]["enabled"], False)
        self.assertEqual(self.cfg["pd_bump"]["max_pd_mm"], "53")
        self.assertNotIn("large_frame_min_mm", self.cfg["pd_bump"])

    # 1-3: absolute steep meridian, not SE ─────────────────────────────────────

    def test_steepest_meridian_not_spherical_equivalent(self):
        e = E.pricing_eye(eye("-3.00", "-2.00", 90), E.SV)
        self.assertEqual(e.m, D("5.00"))                     # max(|-3|, |-5|); SE would be 4.00
        q = self.q(E.SV, eye("-3.00", "-2.00", 90))
        self.assertEqual(rec(q, "economic")[0], "1.67")      # m 5.00 sits in 4.25 ~ 6.00 (SE 4.00 would say 1.60)

    def test_plus_cylinder_is_transposed_before_the_meridian(self):
        mixed = E.pricing_eye(eye("+2.00", "-5.00", 90), E.SV)
        self.assertEqual((mixed.m, mixed.rx_type), (D("3.00"), "SV_FAR"))        # max(|2|, |2-5|)
        plus = E.pricing_eye(eye("-3.00", "+5.00", 90), E.SV)                   # same lens in plus cylinder
        self.assertEqual((plus.sph, plus.cyl, plus.m), (D("2.00"), D("-5.00"), D("3.00")))

    def test_range_boundaries(self):
        want = {"-2.00": "1.56", "-2.25": "1.60", "-4.00": "1.60", "-4.25": "1.67", "-6.00": "1.67",
                "-6.25": "1.74"}
        for sph, index in want.items():
            q = self.q(E.SV, eye(sph))
            self.assertEqual(str(q.eyes["od"].m), sph.lstrip("-"), sph)
            self.assertEqual((rec(q, "economic")[0], q.card("economic").fallback), (index, ""), sph)

    # 4: cylinder limit ────────────────────────────────────────────────────────

    def test_cylinder_six_is_quotable_six_quarter_is_not(self):
        ok = self.q(E.SV, eye("-1.00", "-6.00", 90))
        self.assertTrue(ok.available, ok.blocked_reason)
        bad = self.q(E.SV, eye("-1.00", "-6.25", 90))
        self.assertEqual((bad.available, bad.blocked_reason), (False, "Max CYL is 6.00D"))

    # 5: N price → excluded, go up ─────────────────────────────────────────────

    def test_price_n_is_excluded_and_the_next_index_up_is_recommended(self):
        q = self.q(E.SV, eye("-5.00", "-3.00", 90))          # m 8.00, band -2.25~-4.00: E!P19 (1.74) = N
        self.assertEqual(opts(q, "economic"), [("1.67", "44.95", "RECOMMENDED")])     # E!P15
        self.assertEqual(rec(q, "premium"), ("1.74", "179.95"))                       # P!P7: this line has it

    # 6-8: Available indexes are not promoted ───────────────────────────────────

    def test_low_power_stays_1_56_although_1_60_is_available(self):
        q = self.q(E.SV, eye("-1.00"))
        self.assertEqual(opts(q, "economic"), [("1.56", "4.95", "RECOMMENDED"), ("1.60", "14.95", "AVAILABLE")])

    def test_minus_five_one_is_1_67_not_1_60(self):
        q = self.q(E.SV, eye("-5.00", "-1.00", 90))          # m 6.00
        self.assertEqual(rec(q, "economic"), ("1.67", "34.95"))
        self.assertIn("1.60", [o[0] for o in opts(q, "economic")])                    # on offer, not promoted

    def test_minus_seven_one_is_1_74(self):
        q = self.q(E.SV, eye("-7.00", "-1.00", 90))
        self.assertEqual(rec(q, "economic"), ("1.74", "89.95"))

    # 9-10: transmission order among Recommended ───────────────────────────────

    def test_progressive_both_recommended_picks_1_50(self):
        q = self.q(E.PROGRESSIVE, eye("-1.00", add="2.00"))
        card = q.card("economic")
        labels = {o.index: o for o in card.priced.values()}
        self.assertEqual(rec(q, "economic"), ("1.50", "34.95"))                       # E!O204
        self.assertEqual(self.q(E.PROGRESSIVE, eye("-1.00", add="2.00"), **PRICE).card("economic").recommended.index,
                         D("1.50"))
        # the table marks 1.56 Recommended too (E!F207); it is shown as Available once 1.50 is chosen
        self.assertEqual(opts(q, "economic")[1], ("1.56", "39.95", "AVAILABLE"))
        self.assertEqual(sum(1 for o in card.options if o.recommended), 1)
        self.assertTrue(labels)

    def _both_recommended(self):
        """Economic SV nearsighted 1.60 0~2.00 D marked Recommended too (E!F7):
        1.56 (4.95) and 1.60 (14.95) both Recommended at m <= 2.00."""
        data = _modified(ECON, {"Economic Final!F7": "Recommended"})
        parsed = sheet.parse_workbook([io.BytesIO(data), io.BytesIO(_read(PREM))], SHEETS, C.defaults(), OV)
        self.assertTrue(parsed.ok, [str(p) for p in parsed.errors])
        return E.Catalog([E.block_from_parsed(b, i) for i, b in enumerate(parsed.blocks)],
                         [E.Line("premium", "Digital Relax Elite", 10), E.Line("economic", "Digital Relax Core", 20)])

    def test_two_recommended_transmission_beats_price(self):
        cat = self._both_recommended()
        t = self.q(E.SV, eye("-1.00"), cat_=cat, **TRANSMISSION)
        self.assertEqual(rec(t, "economic"), ("1.60", "14.95"))                       # dearer, but higher transmission
        p = self.q(E.SV, eye("-1.00"), cat_=cat, **PRICE)
        self.assertEqual(rec(p, "economic"), ("1.56", "4.95"))                        # the earlier rule
        self.assertEqual(sum(1 for o in t.card("economic").options if o.recommended), 1)

    def _opt(self, index, price, delivered=None, label=C.LABEL_RECOMMENDED):
        block = SimpleNamespace(delivered_index=D(delivered or index))
        return E.EyeOption(D(index), D(price), label, None, block)

    def test_eye_recommendation_order_unit(self):
        opts_ = {D("1.56"): self._opt("1.56", "5"), D("1.60"): self._opt("1.60", "15"),
                 D("1.67"): self._opt("1.67", "1")}
        eye_ = E.pricing_eye(eye("-1.00"), E.SV)
        cfg = dict(self.cfg)
        self.assertEqual(E.eye_recommendation({}, opts_, eye_, cfg), (D("1.60"), "table"))   # 1.60 > 1.56 > 1.67
        self.assertEqual(E.eye_recommendation({}, opts_, eye_, dict(cfg, **PRICE)), (D("1.67"), "table"))
        # equal transmission rank (same delivered index) -> cheaper, then lower index
        same = {D("1.50"): self._opt("1.50", "9", delivered="1.56"), D("1.56"): self._opt("1.56", "7")}
        self.assertEqual(E.eye_recommendation({}, same, eye_, cfg)[0], D("1.56"))
        same = {D("1.50"): self._opt("1.50", "7", delivered="1.56"), D("1.56"): self._opt("1.56", "7")}
        self.assertEqual(E.eye_recommendation({}, same, eye_, cfg)[0], D("1.50"))
        # Available-only options are never candidates
        only = {D("1.50"): self._opt("1.50", "1", label=C.LABEL_AVAILABLE), D("1.74"): self._opt("1.74", "99")}
        self.assertEqual(E.eye_recommendation({}, only, eye_, cfg)[0], D("1.74"))

    # 11-12: R4.2 fallback and "Recommended when 1.74 not available" ───────────

    def test_fallback_unchanged_by_the_strategy(self):
        od = eye("-3.50", "-3.00", 90)                       # m 6.50: no Recommended row holds it in this band
        for strategy in ("transmission", "price"):
            q = self.q(E.SV, od, recommendation_strategy=strategy)
            c = q.card("economic")
            self.assertEqual((str(c.recommended.index), c.fallback), ("1.67", "fallback"), strategy)
        # progressive sun above every Recommended range: no Core lens, Elite keeps 1.74
        q = self.q(E.PROGRESSIVE, eye("-8.00", "-1.00", 90, add="2.00"), sel=sun("green", 30))
        self.assertIsNone(q.card("economic"))
        self.assertEqual(rec(q, "premium")[0], "1.74")

    def test_photochromic_high_power_without_1_74_is_1_67(self):
        sel = E.Selection("PHOTOCHROMIC", color="gray")
        q = self.q(E.SV, eye("-8.00"), sel=sel)
        self.assertEqual(rec(q, "economic"), ("1.67", "59.95"))
        self.assertNotIn("1.74", [o[0] for o in opts(q, "economic")])
        self.assertEqual(q.card("economic").fallback, "")

    # 13-14: 1.50 and eye pairs ─────────────────────────────────────────────────

    def test_150_is_sold_and_made_as_150(self):
        for q, line in ((self.q(E.PROGRESSIVE, eye("-1.00", add="2.00")), "economic"),
                        (self.q(E.BIFOCAL, eye("-0.50", add="2.00")), "premium")):
            r = q.card(line).recommended
            self.assertEqual((str(r.index), str(r.charged_index), r.free_upgrade, r.label),
                             ("1.50", "1.50", False, "RECOMMENDED"), line)
            self.assertEqual(r.material, "CR-39")
        # no Free Upgrade label survives anywhere in the new tables
        self.assertFalse([b for b in self.cat.blocks if b.delivered_index != b.lens_index])
        self.assertFalse([r for b in self.cat.blocks for r in b.rows if r.label == C.LABEL_FREE_UPGRADE])

    def test_eyes_1_60_and_1_67_take_1_67(self):
        q = self.q(E.SV, eye("-3.00"), eye("-5.00"))
        self.assertEqual(rec(q, "economic"), ("1.67", "34.95"))
        self.assertEqual({k: str(v) for k, v in q.card("economic").recommended.eye_prices.items()},
                         {"od": "34.95", "os": "34.95"})

    def test_elite_never_folded_even_if_an_admin_adds_it(self):
        q = self.q(E.SV, eye("-3.00", "-1.50", 90), folded_lines=["economic", "premium"])
        self.assertEqual(q.card("premium").folded, [])
        self.assertEqual(len(q.card("premium").options), 1)
        self.assertTrue(q.card("economic").folded)

    # 17-18: cards ───────────────────────────────────────────────────────────────

    def test_elite_shows_no_alternates_core_does(self):
        self.assertEqual(self.cfg["folded_lines"], ["economic"])
        q = self.q(E.SV, eye("-3.00", "-1.50", 90))
        self.assertEqual(len(q.card("premium").options), 1)
        self.assertEqual(q.card("premium").folded, [])
        self.assertEqual([str(o.index) for o in q.card("economic").folded], ["1.60", "1.74"])
        for sel in (CLEAR, BLUE, sun("gray", 50), E.Selection("PHOTOCHROMIC", color="gray")):
            for sph in ("-8.00", "-3.00", "-1.00", "2.00"):
                got = self.q(E.SV, eye(sph), sel=sel)
                if got.card("premium"):
                    self.assertEqual(got.card("premium").folded, [], (sel, sph))

    def test_picking_a_folded_option_prices_it_and_keeps_the_recommendation(self):
        q = self.q(E.SV, eye("-3.00", "-1.50", 90))
        card = q.card("economic")
        self.assertEqual((str(card.recommended.index), card.recommended.label), ("1.67", "RECOMMENDED"))
        picked = card.option("1.60")
        self.assertEqual((str(picked.index), str(picked.price), picked.recommended), ("1.60", "14.95", False))
        self.assertEqual(sum(1 for o in card.options if o.label == "RECOMMENDED"), 1)
        # and the card is unchanged when the customer's pick is asked for
        self.assertEqual(str(card.recommended_index), "1.67")


def _large(frame, size="L"):
    """Give the frame's product a size label (Order.tests._frame makes it M)."""
    type(frame.product).objects.filter(pk=frame.product_id).update(letter_size=size)
    return frame


class PdBumpTests(_Base):
    BUMP = {"enabled": True, "max_pd_mm": "53"}

    def qb(self, cat, od, os_=None, sel=CLEAR, pd="52.5", size="L", bump=None, **kw):
        cfg = dict(self.cfg, pd_bump=dict(self.BUMP, **(bump or {})))
        ctx = E.FrameCtx(pd=D(pd) if pd is not None else None, letter_size=size)
        return E.quote(self.cat, cfg, cat, od, os_ if os_ is not None else od, sel, ctx=ctx, **kw)

    def idx(self, q, line="economic"):
        return str(q.card(line).recommended.index)

    def test_switch_off_changes_nothing_whatever_the_pd(self):
        base = self.q(E.SV, eye("-3.00"))
        for pd in ("40", "52.5", "53", "70", None):
            ctx = E.FrameCtx(pd=D(pd) if pd else None, letter_size="L")
            got = E.quote(self.cat, self.cfg, E.SV, eye("-3.00"), eye("-3.00"), CLEAR, ctx=ctx)
            self.assertEqual(got.as_dict(), base.as_dict(), pd)
        self.assertNotIn("pd_bumped", base.card("economic").as_dict())

    def test_small_pd_and_large_frame_goes_one_index_up(self):
        self.assertEqual(self.idx(self.q(E.SV, eye("-3.00"))), "1.60")
        q = self.qb(E.SV, eye("-3.00"))
        self.assertEqual(self.idx(q), "1.67")
        c = q.card("economic")
        self.assertTrue(c.pd_bumped)
        self.assertTrue(c.as_dict()["pd_bumped"])
        self.assertEqual(sum(1 for o in c.options if o.recommended), 1)
        self.assertEqual(c.recommended.label, "RECOMMENDED")
        self.assertEqual(str(c.recommended.price), "34.95")                          # priced as that index
        self.assertEqual(self.idx(q, "premium"), "1.67")                             # Elite too: 1.60 -> 1.67
        self.assertNotIn("1.67", [str(o.index) for o in c.folded])                   # no duplicate card

    def test_pd_boundary_53_is_inclusive(self):
        for pd, want in (("52.99", "1.67"), ("53.00", "1.67"), ("53.01", "1.60")):
            self.assertEqual(self.idx(self.qb(E.SV, eye("-3.00"), pd=pd)), want, pd)

    def test_size_label_rule(self):
        for size, want in (("L", "1.67"), (" l ", "1.67"), ("M", "1.60"), ("S", "1.60"), ("XS", "1.60"),
                           ("XL", "1.60"), ("xl", "1.60"), ("", "1.67"), (None, "1.67"), ("  ", "1.67")):
            self.assertEqual(self.idx(self.qb(E.SV, eye("-3.00"), size=size)), want, repr(size))
            # unlabelled follows the PD alone
            if not (size or "").strip():
                self.assertEqual(self.idx(self.qb(E.SV, eye("-3.00"), size=size, pd="53.01")), "1.60")

    def test_no_pd_no_bump(self):
        for size in ("L", "", None):
            self.assertEqual(self.idx(self.qb(E.SV, eye("-3.00"), pd=None, size=size)), "1.60")

    def test_old_large_frame_min_mm_override_is_harmless(self):
        q = self.qb(E.SV, eye("-3.00"), bump={"large_frame_min_mm": "65"})
        self.assertEqual(self.idx(q), "1.67")
        q = self.qb(E.SV, eye("-3.00"), size="M", bump={"large_frame_min_mm": None})
        self.assertEqual(self.idx(q), "1.60")

    def test_1_74_stays(self):
        q = self.qb(E.SV, eye("-8.00", "-1.00", 90))
        self.assertEqual((self.idx(q), self.idx(q, "premium")), ("1.74", "1.74"))
        self.assertFalse(q.card("economic").pd_bumped)

    def test_next_index_not_makeable_for_both_eyes_keeps_the_target(self):
        # Core -5.00/-3.00: 1.67 is the only index (1.74 is N in this band): nothing above to bump to.
        q = self.qb(E.SV, eye("-5.00", "-3.00", 90))
        self.assertEqual(self.idx(q), "1.67")
        self.assertFalse(q.card("economic").pd_bumped)
        # one eye cannot have the next index: right -3.00 (1.67 ok) / left -5.00 -3.00 (no 1.74)
        q = self.qb(E.SV, eye("-5.00", "-1.00", 90), eye("-5.00", "-3.00", 90))
        self.assertEqual(self.idx(q), "1.67")

    def test_order_by_index_size_not_by_transmission(self):
        # 1.56 -> 1.60 (size order), even though 1.60 transmits better than 1.56
        q = self.qb(E.SV, eye("-1.00"), sel=CLEAR)
        self.assertEqual(self.idx(q), "1.60")                                        # was 1.56
        q = self.qb(E.PROGRESSIVE, eye("-1.00", add="2.00"))
        self.assertEqual(self.idx(q), "1.56")                                        # was 1.50

    def test_bifocal_progressive_bump_non_rx_and_readers_never(self):
        for cat in (E.BIFOCAL, E.PROGRESSIVE):
            base = self.q(cat, eye("-2.50", add="2.00"))
            got = self.qb(cat, eye("-2.50", add="2.00"))
            self.assertGreater(got.card("economic").recommended.index, base.card("economic").recommended.index, cat)
        base = E.quote(self.cat, self.cfg, E.NON_RX, E.EyeRx(), E.EyeRx(), CLEAR)
        cfg = dict(self.cfg, pd_bump=self.BUMP)
        ctx = E.FrameCtx(pd=D("45"), letter_size="L")
        got = E.quote(self.cat, cfg, E.NON_RX, E.EyeRx(), E.EyeRx(), CLEAR, ctx=ctx)
        self.assertEqual(got.as_dict(), base.as_dict())
        self.assertEqual(E.quote_reader(self.cat, cfg, "2.50"), E.quote_reader(self.cat, self.cfg, "2.50"))

    def test_partial_pd_bump_config_keeps_the_other_defaults(self):
        cfg = dict(self.cfg, pd_bump={"enabled": True, "large_frame_min_mm": "60"})
        ctx = E.FrameCtx(pd=D("52"), letter_size="L")
        q = E.quote(self.cat, cfg, E.SV, eye("-3.00"), eye("-3.00"), CLEAR, ctx=ctx)
        self.assertEqual(self.idx(q), "1.67")                                        # max_pd_mm 53 from DEFAULTS


class PricesTests(SimpleTestCase):
    """Spot checks straight from the delivered files."""

    def _block(self, sheet_name, row):
        return next(b for b in importer_parsed().blocks if (b.sheet, b.source_row) == (sheet_name, row))

    def test_q261_q262_typo_fixed(self):
        r = importer_parsed()
        self.assertIn("Economic Final!Q261", [o["cell"] for o in r.overrides_applied])
        rows = {x.row: x for b in r.blocks if b.sheet == "Economic Final" for x in b.rows}
        for row in (261, 262):
            self.assertEqual([str(p) for _, _, p in rows[row].bands], ["64.95", "69.95", "69.95"], row)

    def test_changed_price_cells(self):
        by_row = {(b.sheet, x.row): (b, x) for b in importer_parsed().blocks for x in b.rows}
        _, x = by_row[("Premium Final", 96)]                                   # progressive Sun/Tint 1.67
        self.assertEqual([str(p) for _, _, p in x.bands], ["139.95"] * 3)
        b, x = by_row[("Premium Final", 96)]
        self.assertEqual((b.rx_type, b.lens_type, str(b.lens_index)), ("PROGRESSIVE", "SUN", "1.67"))

    def test_bifocal_photochromic_160(self):
        got = {}
        for b in importer_parsed().blocks:
            if b.rx_type == "BIFOCAL" and b.lens_type == "PHOTOCHROMIC" and b.lens_index == D("1.60") \
                    and b.coating == "N":
                got.setdefault(b.line, set()).add(tuple(str(p) for _, _, p in b.rows[0].bands))
        self.assertEqual(got["economic"], {("109.95", "129.95", "149.95")})
        self.assertEqual({p for t in got["premium"] for p in t[:1]}, {"194.95"})


_PARSED = {}


def importer_parsed():
    if "r" not in _PARSED:
        r = sheet.parse_workbook([io.BytesIO(_read(ECON)), io.BytesIO(_read(PREM))], SHEETS, C.defaults(), OV)
        assert r.ok, [str(p) for p in r.errors]
        _PARSED["r"] = r
    return _PARSED["r"]


class NamingAndApiTests(_Imported):
    """Names on the API and the optional pd / product of the quote request (imported DB)."""

    def setUp(self):
        super().setUp()
        self.c = APIClient()
        self.c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"

    def post(self, url, body):
        return self.c.post(f"/api/lens-workflow/v2/{url}/", body, format="json")

    def test_line_names_on_cards_and_config(self):
        r = self.post("quote", {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                                "selection": {"lens_type": "CLEAR"}})
        self.assertEqual([(c["line"], c["display_name"]) for c in r.data["cards"]],
                         [("premium", "Digital Relax Elite"), ("economic", "Digital Relax Core")])
        self.assertEqual([x["display_name"] for x in self.c.get("/api/lens-workflow/v2/config/").data["lines"]],
                         ["Digital Relax Elite", "Digital Relax Core"])

    def test_readers_named_for_all_lens_types(self):
        r = self.post("reader-quote", {"power": "1.50"})
        self.assertEqual({o["display_name"] for o in r.data["options"]},
                         {"Digital Relax Elite", "Digital Relax Core"})

    def test_quote_without_pd_or_product_is_what_it_was(self):
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}}
        plain = self.post("quote", body).data
        with_pd = self.post("quote", dict(body, pd="52", product_id=999999)).data      # switch off
        self.assertEqual(plain, with_pd)

    def test_quote_api_pd_bump_when_switched_on(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        frame = _large(_frame("PD-BIG-1", "20.00"))                                  # letter_size L
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}}
        idx = lambda r: r.data["cards"][1]["recommended"]["index"]                  # noqa: E731
        self.assertEqual(idx(self.post("quote", body)), "1.60")                     # no PD / frame: as before
        self.assertEqual(idx(self.post("quote", dict(body, pd="52.5", product_id=frame.product_id))), "1.67")
        self.assertEqual(idx(self.post("quote", dict(body, pd=52.5, model_number="PD-BIG-1"))), "1.67")
        self.assertEqual(idx(self.post("quote", dict(body, pd="53", product_id=frame.product_id))), "1.67")   # 53.00 is inclusive
        self.assertEqual(idx(self.post("quote", dict(body, pd="53.01", product_id=frame.product_id))), "1.60")
        self.assertEqual(idx(self.post("quote", dict(body, pd="52.5"))), "1.67")    # no frame = no size label: PD alone
        self.assertEqual(idx(self.post("quote", dict(body, product_id=frame.product_id))), "1.60")   # no PD
        self.assertEqual(idx(self.post("quote", dict(body, pd="abc", product_id=frame.product_id))), "1.60")
        self.assertEqual(idx(self.post("quote", dict(body, pd="52.5", product_id="x"))), "1.67")   # bad id = no frame
        dual = dict(body, od={"sph": "-3.00", "pd": "26.0"}, os={"sph": "-3.00", "pd": "26.0"},
                    product_id=frame.product_id)
        self.assertEqual(idx(self.post("quote", dual)), "1.67")                     # 26.0 + 26.0 = 52.0
        wide = dict(dual, od={"sph": "-3.00", "pd": "27.0"}, os={"sph": "-3.00", "pd": "27.0"})
        self.assertEqual(idx(self.post("quote", wide)), "1.60")                     # 54.0
        self.assertTrue(self.post("quote", dict(body, pd="52.5", product_id=frame.product_id)).data["cards"][1]
                        .get("pd_bumped"))

    def test_quote_api_size_labels_and_boundary(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True, "large_frame_min_mm": 65}}   # old key: harmless
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}}
        idx = lambda r: r.data["cards"][1]["recommended"]["index"]                  # noqa: E731
        for size, want in (("L", "1.67"), ("M", "1.60"), ("S", "1.60"), ("XL", "1.60"), ("XS", "1.60"),
                           ("", "1.67")):
            f = _large(_frame("PD-SZ-" + (size or "NONE"), "20.00"), size)
            self.assertEqual(idx(self.post("quote", dict(body, pd="52", product_id=f.product_id))), want, size)
            self.assertEqual(idx(self.post("quote", dict(body, pd="52", sku=f.sku))), want, size)
            self.assertEqual(idx(self.post("quote", dict(body, pd="52", model_number=f.product.model_number))),
                             want, size)
            self.assertEqual(idx(self.post("quote", dict(body, product_id=f.product_id))), "1.60", size)   # no PD
        f = _large(_frame("PD-SZ-B", "20.00"))
        for pd, want in (("52.99", "1.67"), ("53.00", "1.67"), ("53.01", "1.60")):
            self.assertEqual(idx(self.post("quote", dict(body, pd=pd, product_id=f.product_id))), want, pd)
        # unknown frame = no label: PD alone
        self.assertEqual(idx(self.post("quote", dict(body, pd="53", product_id=999999))), "1.67")
        self.assertEqual(idx(self.post("quote", dict(body, pd="53.01", product_id=999999))), "1.60")

    def test_incomplete_dual_pd_is_no_pd(self):
        from lens_workflow.pricing_v2 import api
        D_ = D
        self.assertIsNone(api._total_pd({"od": {"pd": "31"}, "os": {}}))
        self.assertIsNone(api._total_pd({"od": {"pd": "31"}, "os": {"pd": "x"}}))
        self.assertIsNone(api._total_pd({"os": {"pd": "31"}}))
        self.assertEqual(api._total_pd({"od": {"pd": "26"}, "os": {"pd": "26.5"}}), D_("52.5"))
        self.assertEqual(api._total_pd({"pd": "52", "od": {"pd": "31"}}), D_("52"))

    def test_extreme_pd_is_no_pd_not_a_500(self):
        from lens_workflow.models import LensPricingSettings
        from lens_workflow.pricing_v2 import api
        self.assertIsNone(api._total_pd({"pd": "1e1000000"}))
        self.assertIsNone(api._total_pd({"od": {"pd": "1e1000000"}, "os": {"pd": "30"}}))
        self.assertIsNone(api._pd_value("201"))
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00", "pd": "1e1000000"},
                "os": {"sph": "-3.00", "pd": "30"}, "selection": {"lens_type": "CLEAR"}}
        r = self.post("quote", body)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["cards"][1]["recommended"]["index"], "1.60")
        r = self.post("quote", dict(body, pd="1e1000000"))
        self.assertEqual(r.status_code, 200)

    def test_sku_resolves_the_same_frame_as_the_cart(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        old = _large(_frame("PD-SKU-1", "20.00"))                       # L, later reused model number
        new = _large(_frame("PD-SKU-2", "20.00"), "M")
        new.product.__class__.objects.filter(pk=new.product_id).update(model_number="PD-SKU-1")
        old.product.__class__.objects.filter(pk=old.product_id).update(model_number="PD-SKU-1")
        type(old).objects.filter(pk=old.pk).update(online=False)
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52", "model_number": "PD-SKU-1"}
        idx = lambda r: r.data["cards"][1]["recommended"]["index"]                  # noqa: E731
        self.assertEqual(idx(self.post("quote", body)), "1.60")                     # current product: M
        self.assertEqual(idx(self.post("quote", dict(body, sku=old.sku))), "1.67")  # the SKU's own product: L

    def test_stale_product_id_falls_back_to_sku_then_model_number(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52"}
        idx = lambda r: r.data["cards"][1]["recommended"]["index"]                  # noqa: E731
        m = _large(_frame("PD-STALE-M", "20.00"), "M")
        l = _large(_frame("PD-STALE-L", "20.00"), "L")
        self.assertEqual(idx(self.post("quote", dict(body, product_id=99999999, sku=m.sku))), "1.60")   # M: no bump
        self.assertEqual(idx(self.post("quote", dict(body, product_id=99999999, sku=l.sku))), "1.67")
        self.assertEqual(idx(self.post("quote", dict(body, product_id=99999999, sku="NOPE",
                                                     model_number="PD-STALE-M"))), "1.60")
        self.assertEqual(idx(self.post("quote", dict(body, sku="NOPE", model_number="PD-STALE-M"))), "1.60")
        self.assertEqual(idx(self.post("quote", dict(body, product_id=99999999, sku="NOPE"))), "1.67")  # unknown

    def test_conflicting_valid_product_id_and_sku_use_the_sku_frame(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52"}
        idx = lambda r: r.data["cards"][1]["recommended"]["index"]                  # noqa: E731
        m = _large(_frame("PD-CONF-M", "20.00"), "M")
        l = _large(_frame("PD-CONF-L", "20.00"), "L")
        self.assertEqual(idx(self.post("quote", dict(body, product_id=l.product_id, sku=m.sku))), "1.60")  # no bump
        self.assertEqual(idx(self.post("quote", dict(body, product_id=m.product_id, sku=l.sku))), "1.67")  # bump
        self.assertEqual(idx(self.post("quote", dict(body, product_id=l.product_id, sku="NOPE"))), "1.67")  # id used
        self.assertEqual(idx(self.post("quote", dict(body, product_id=m.product_id, sku="NOPE"))), "1.60")

    def test_existing_sku_without_product_does_not_fall_back_to_product_id_or_model(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52"}
        card = lambda r: r.data["cards"][1]["recommended"]                          # noqa: E731
        m = _large(_frame("PD-NOPROD-M", "20.00"), "M")
        orphan = _frame("PD-NOPROD-O", "20.00")
        type(orphan).objects.filter(pk=orphan.pk).update(product=None)
        r = self.post("quote", dict(body, sku=orphan.sku, product_id=m.product_id, model_number=m.product.model_number))
        self.assertEqual(card(r)["index"], "1.67")                      # unlabelled + PD 52: bump
        self.assertEqual(card(r)["rationale"], E.PD_BUMP_RATIONALE_PD_ONLY)
        # parity with the cart (frame without product)
        from lens_workflow.pricing_v2 import cart
        rx = type("Rx", (), {"pd_r": "26", "pd_l": "26"})()
        orphan.refresh_from_db()
        cs = type("CS", (), {"frame": orphan})()
        from lens_workflow.pricing_v2 import config as C
        ctx = cart._frame_ctx(cs, C.get_config(), rx, "SINGLE_VISION")
        self.assertIsNone(ctx.letter_size)

    def test_bump_rationale_names_the_frame_only_when_it_is_labelled_l(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52"}
        why = lambda r: r.data["cards"][1]["recommended"]["rationale"]              # noqa: E731
        l = _large(_frame("PD-RAT-L", "20.00"), "L")
        u = _large(_frame("PD-RAT-U", "20.00"), "")
        self.assertEqual(why(self.post("quote", dict(body, sku=l.sku))), E.PD_BUMP_RATIONALE)
        self.assertEqual(why(self.post("quote", dict(body, sku=u.sku))), E.PD_BUMP_RATIONALE_PD_ONLY)
        self.assertEqual(why(self.post("quote", body)), E.PD_BUMP_RATIONALE_PD_ONLY)
        self.assertNotIn("large frame", E.PD_BUMP_RATIONALE_PD_ONLY)

    def test_product_id_must_be_a_positive_whole_number(self):
        from lens_workflow.pricing_v2 import api
        for bad in (True, False, 12.9, "12.9", 0, -3, "-1", "abc", float("nan"), "1e400000", [1], {}):
            self.assertIsNone(api._product_id(bad), bad)
        for good in (12, "12", 12.0, " 7 "):
            self.assertIsNotNone(api._product_id(good), good)

    def test_bad_product_id_is_ignored_not_an_error(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        frame = _large(_frame("PD-BIG-2", "20.00"))
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52"}
        for bad in (True, float(frame.product_id) + 0.9, 0, -1):
            r = self.post("quote", dict(body, product_id=bad))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["cards"][1]["recommended"]["index"], "1.67", bad)   # no frame: PD alone

    def test_model_number_uses_the_current_product(self):
        from lens_workflow.models import LensPricingSettings
        from Order.tests import _frame
        old = _large(_frame("PD-DUP-1", "20.00"), "M")       # current one is the newer, online record
        ProductInstance = type(old)
        ProductInstance.objects.filter(pk=old.pk).update(online=False)
        new = _large(_frame("PD-DUP-1-B", "20.00"))
        new.product.__class__.objects.filter(pk=new.product_id).update(model_number="PD-DUP-1")   # L
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52", "model_number": "PD-DUP-1"}
        self.assertEqual(self.post("quote", body).data["cards"][1]["recommended"]["index"], "1.67")

    def test_cart_snapshot_matches_the_quote_with_the_switch_on(self):
        from lens_workflow.models import LensPricingSettings
        from Order.models import CompleteSet
        from Order.tests import _frame
        frame = _large(_frame("PD-CART-1", "20.00"))
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52", "product_id": frame.product_id}
        rec = self.post("quote", body).data["cards"][1]["recommended"]
        self.assertEqual(rec["index"], "1.67")
        c = APIClient(enforce_csrf_checks=False)
        c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
        from Prescription.testing import rx_via_api
        rx = rx_via_api(c, sphere_r=-3.0, sphere_l=-3.0, cylinder_r=0, cylinder_l=0, pd_l=26, pd_r=26)
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic",
               "index": rec["index"]}
        r = c.post("/api/order/createcompleteset", {"frame": {"sku": frame.sku}, "lens_selection": sel,
                                                    "prescription": {"id": rx.id}}, format="json")
        snap = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot
        self.assertEqual(snap["recommended_index"], rec["index"])
        self.assertEqual(snap["index"], rec["index"])
        self.assertEqual(Decimal(snap["unit_price"]), D(str(rec["price"])))

    def test_cart_uses_the_same_size_rule(self):
        from lens_workflow.models import LensPricingSettings
        from Order.models import CompleteSet
        from Order.tests import _frame
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        from Prescription.testing import rx_via_api
        for size, pd_half, want in (("M", 26, "1.60"), ("L", 26, "1.67"), ("L", 26.5, "1.67"),
                                    ("L", 26.51, "1.60"), ("", 26.5, "1.67"), ("XL", 26, "1.60")):
            frame = _large(_frame("PD-CS-%s-%s" % (size or "N", pd_half), "20.00"), size)
            c = APIClient(enforce_csrf_checks=False)
            c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
            rx = rx_via_api(c, sphere_r=-3.0, sphere_l=-3.0, cylinder_r=0, cylinder_l=0,
                            pd_l=pd_half, pd_r=pd_half)
            sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic",
                   "index": want}
            r = c.post("/api/order/createcompleteset", {"frame": {"sku": frame.sku}, "lens_selection": sel,
                                                        "prescription": {"id": rx.id}}, format="json")
            snap = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot
            self.assertEqual(snap["recommended_index"], want, (size, pd_half))
            body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                    "selection": {"lens_type": "CLEAR"}, "pd": str(Decimal(str(pd_half)) * 2),
                    "product_id": frame.product_id}
            self.assertEqual(self.post("quote", body).data["cards"][1]["recommended"]["index"], want)

    def test_cart_keeps_the_customers_pick_when_the_recommendation_is_bumped(self):
        from lens_workflow.models import LensPricingSettings
        from Order.models import CompleteSet
        from Order.tests import _frame
        frame = _large(_frame("PD-CART-2", "20.00"))
        s = LensPricingSettings.load()
        s.overrides = {"pd_bump": {"enabled": True}}
        s.save()
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}, "pd": "52", "product_id": frame.product_id}
        card = self.post("quote", body).data["cards"][1]
        self.assertEqual(card["recommended"]["index"], "1.67")
        picked = next(o for o in [card["recommended"]] + list(card.get("folded") or [])
                      if o["index"] == "1.60")
        c = APIClient(enforce_csrf_checks=False)
        c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
        from Prescription.testing import rx_via_api
        rx = rx_via_api(c, sphere_r=-3.0, sphere_l=-3.0, cylinder_r=0, cylinder_l=0, pd_l=26, pd_r=26)
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.60"}
        r = c.post("/api/order/createcompleteset", {"frame": {"sku": frame.sku}, "lens_selection": sel,
                                                    "prescription": {"id": rx.id}}, format="json")
        snap = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot
        self.assertEqual(snap["recommended_index"], "1.67")
        self.assertEqual(snap["index"], "1.60")
        self.assertEqual(Decimal(snap["unit_price"]), D(str(picked["price"])))


class OrdersKeepTheirNamesTests(_Imported):
    def setUp(self):
        super().setUp()
        from Order.tests import _frame
        self.frame = _frame("V3-NAME-1", "20.00")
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

    def test_cart_lines_and_readers_use_the_new_names(self):
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.60"}
        r = self._create(sel, self._rx())
        self.assertIn("Digital Relax Core · Index 1.60", r.data["lens_summary"])
        r = self._create({"category": "READERS", "power": "2.25", "coating": "N", "line": "premium"})
        self.assertIn("Digital Relax Elite", r.data["lens_summary"])
        r = self._create({"category": "READERS", "power": "0.50", "coating": "N", "line": "economic"})
        self.assertIn("Digital Relax Core", r.data["lens_summary"])
        from Order.models import CompleteSet
        label = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot["items"][0]["label"]
        self.assertIn("Digital Relax Core · Index 1.57", label)             # internal 1.56 is shown as 1.57

    def test_a_placed_order_keeps_the_name_it_was_placed_with(self):
        import importlib
        from lens_workflow.models import LensLine
        from Order.models import CompleteSet, OrderInfo
        LensLine.objects.filter(code="premium").update(display_name="Conant Lens")     # as before the rename
        sel = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "premium", "index": "1.60"}
        paid = self._create(sel, self._rx()).data["id"]
        cs = CompleteSet.objects.get(pk=paid)
        cs.order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        cs.save()
        before = CompleteSet.objects.get(pk=paid)
        self.assertIn("Conant Lens · Index 1.60", before.price_snapshot["items"][0]["label"])
        # the data migration renames the lines; the stored snapshot is not rewritten
        mig = importlib.import_module("lens_workflow.migrations.0019_digital_relax_line_names")
        from django.apps import apps
        mig._set(mig.NEW)(apps, None)
        self.assertEqual(LensLine.objects.get(code="premium").display_name, "Digital Relax Elite")
        after = CompleteSet.objects.get(pk=paid)
        after.save()
        self.assertIn("Conant Lens · Index 1.60", after.price_snapshot["items"][0]["label"])
        # an unpaid item placed now carries the new name
        new = self._create(sel, self._rx())
        self.assertIn("Digital Relax Elite · Index 1.60", new.data["lens_summary"])
        # the migration is reversible
        mig._set(mig.OLD)(apps, None)
        self.assertEqual(LensLine.objects.get(code="premium").display_name, "Conant Lens")
        self.assertEqual(LensLine.objects.get(code="economic").display_name, "Value Lens")


class OneRecommendedPerLineGridTests(_Base):
    """Leon 2026-12-17: the recommended product is exactly ONE Elite and ONE Core
    (at most one each; none when the line cannot make the lens). Other indexes are
    only selectable options, Core's folded list; Elite has none.
    Grid: every category x every selection the tables describe x sampled powers."""

    SPH = ["-12.00", "-8.00", "-5.00", "-3.00", "-1.00", "0.00", "0.25", "1.50", "3.50", "6.00"]
    CYL = ["0.00", "-0.75", "-2.00", "-4.25", "-6.00"]
    ADD = "2.00"

    def pairs(self, cat):
        add = self.ADD if cat in (E.BIFOCAL, E.PROGRESSIVE) else None
        out = []
        for s in self.SPH:
            for c in self.CYL:
                out.append((eye(s, c, 90 if c != "0.00" else None, add),) * 2)
        # mixed eyes: plano + strong, cylinder + none, high power + low power
        for a, b in (("0.00", "-8.00"), ("-1.00", "-6.00"), ("3.00", "-3.00"), ("-4.00", "-1.00")):
            out.append((eye(a, "0.00", None, add), eye(b, "-2.00", 90, add)))
        return out

    def check_quote(self, q, where):
        lines = [c.line for c in q.cards]
        self.assertEqual(len(lines), len(set(lines)), where)            # one card per line
        for card in q.cards:
            ctx = (where, card.line)
            flagged = [o for o in card.options if o.recommended or o.label in ("RECOMMENDED", "FREE_UPGRADE")]
            self.assertEqual(len(flagged), 1, ctx)                      # exactly one recommended
            self.assertIs(card.options[0], flagged[0], ctx)
            self.assertEqual(card.recommended.label, "RECOMMENDED", ctx)
            self.assertEqual(card.recommended.index, card.recommended_index, ctx)
            for o in card.folded:
                self.assertFalse(o.recommended, ctx)
                self.assertNotEqual(o.label, "RECOMMENDED", ctx)
                self.assertNotEqual(o.index, card.recommended.index, ctx)
            if card.line != "economic":
                self.assertEqual(card.folded, [], ctx)                  # Elite: no other indexes
                self.assertEqual(len(card.options), 1, ctx)
            d = card.as_dict()
            self.assertEqual(sum(1 for o in d["options"] if o["recommended"]), 1, ctx)
            self.assertFalse(any(o["recommended"] for o in d["folded"]), ctx)
            self.assertEqual(len(d["options"]), 1 + len(d["folded"]), ctx)

    def run_grid(self, **cfg):
        n = 0
        for cat in (E.SV, E.BIFOCAL, E.PROGRESSIVE, E.NON_RX):
            sels = sorted(E.selections_for(self.cat, self.cfg, cat), key=repr)
            self.assertTrue(sels, cat)
            pairs = [(E.EyeRx(), E.EyeRx())] if cat == E.NON_RX else self.pairs(cat)
            for sel in sels:
                for od, os_ in pairs:
                    q = self.q(cat, od, os_, sel=sel, **cfg)
                    self.check_quote(q, (cat, sel, od, os_))
                    n += 1
        return n

    def test_grid_transmission_strategy(self):
        self.assertGreater(self.run_grid(), 5000)

    def test_grid_price_strategy(self):
        self.run_grid(recommendation_strategy="price")

    def test_grid_with_the_pd_bump_switched_on(self):
        cfg = dict(self.cfg, pd_bump={"enabled": True, "max_pd_mm": "53"})
        ctx = E.FrameCtx(pd=D("50"), letter_size="L")
        bumped = 0
        for cat in (E.SV, E.BIFOCAL, E.PROGRESSIVE):
            for sel in sorted(E.selections_for(self.cat, cfg, cat), key=repr)[::3]:
                for od, os_ in self.pairs(cat)[::2]:
                    q = E.quote(self.cat, cfg, cat, od, os_, sel, ctx=ctx)
                    self.check_quote(q, ("bump", cat, sel, od, os_))
                    bumped += sum(1 for c in q.cards if c.pd_bumped)
        self.assertGreater(bumped, 0)

    def test_a_line_that_cannot_make_the_lens_has_no_card_not_a_second_one(self):
        # Core has no card for progressive Sun above its range: Elite alone, one card
        found = 0
        for sel in E.selections_for(self.cat, self.cfg, E.PROGRESSIVE):
            for sph in self.SPH:
                q = self.q(E.PROGRESSIVE, eye(sph, "-4.25", 90, "2.00"), sel=sel)
                if q.card("economic") is None and q.card("premium") is not None:
                    found += 1
                    self.assertEqual([c.line for c in q.cards], ["premium"])
        self.assertGreater(found, 0)

    def test_readers_one_recommended_per_line_and_coating(self):
        for power in E.reader_powers(self.cfg):
            seen = [(o["line"], o["coating"]) for o in E.quote_reader(self.cat, self.cfg, power)]
            self.assertEqual(len(seen), len(set(seen)), power)
            self.assertLessEqual({l for l, _ in seen}, {"premium", "economic"})


class EliteDescriptionTests(_Imported):
    """Leon 2026-12-17 ("不写了"): the Elite card has no description."""
    OLD = ("Conant® branded lenses feature premium hard multi-coating, strict quality checks "
           "and more reliable optical performance for long-term use.")

    def setUp(self):
        super().setUp()
        self.c = APIClient()
        self.c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"

    def post(self, url, body):
        return self.c.post(f"/api/lens-workflow/v2/{url}/", body, format="json")

    def get(self, url):
        return self.c.get(f"/api/lens-workflow/v2/{url}/")

    def _mig(self):
        import importlib
        return importlib.import_module("lens_workflow.migrations.0021_premium_line_description_empty")

    def _run(self, fn):
        from django.apps import apps
        fn(apps, None)

    def test_migration_clears_only_the_old_text_and_reverses(self):
        from lens_workflow.models import LensLine
        m = self._mig()
        LensLine.objects.filter(code="premium").update(description=self.OLD)
        self._run(m._clear)
        self.assertEqual(LensLine.objects.get(code="premium").description, "")
        # reverse is a no-op: a description cleared on purpose stays empty
        self.assertIs(m.Migration.operations[0].reverse_code, migrations.RunPython.noop)
        self.assertEqual(LensLine.objects.get(code="premium").description, "")
        LensLine.objects.filter(code="premium").update(description="Admin wrote this")
        self._run(m._clear)
        self.assertEqual(LensLine.objects.get(code="premium").description, "Admin wrote this")

    def test_migration_invalidates_a_warm_catalog_cache(self):
        from lens_workflow.models import LensLine
        from lens_workflow.pricing_v2 import store
        m = self._mig()
        LensLine.objects.filter(code="premium").update(description=self.OLD)
        v = store.active_version()
        self.assertEqual(next(x for x in store.catalog_for(v).lines if x.code == "premium").description, self.OLD)
        self._run(m._clear)                                 # cache is warm
        self.assertEqual(next(x for x in store.catalog_for(v).lines if x.code == "premium").description, "")

    def test_core_description_untouched_and_api_shows_empty_elite(self):
        from lens_workflow.models import LensLine
        self.assertEqual(LensLine.objects.get(code="premium").description, "")        # after the migrations
        core = LensLine.objects.get(code="economic").description
        self.assertTrue(core)
        cfg = self.get("config").data
        self.assertEqual({x["code"]: x["description"] for x in cfg["lines"]},
                         {"premium": "", "economic": core})
        body = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
                "selection": {"lens_type": "CLEAR"}}
        cards = {c["line"]: c for c in self.post("quote", body).data["cards"]}
        self.assertEqual(cards["premium"]["description"], "")
        self.assertEqual(cards["economic"]["description"], core)
        self.assertNotIn("Conant®", str(self.post("quote", body).data))
        self.assertNotIn("Conant®", str(self.post("reader-quote", {"power": "1.50"}).data))
        self.assertNotIn("Conant®", str(cfg))
