"""Coatings & Add-ons step (SHIELDCOAT / HYDROPHOBIC / OLEOPHOBIC / ANTIFOG_CLOTH)."""
from decimal import Decimal

from django.test import TestCase, TransactionTestCase

from rest_framework.test import APIClient

from lens_workflow.models import LensCoating, LensPricingSettings
from lens_workflow.pricing_v2 import addons as A
from lens_workflow.pricing_v2 import config as C
from lens_workflow.pricing_v2 import engine as E
from lens_workflow.pricing_v2.cart import selection_from_json
from lens_workflow.test_pricing_v2 import _Imported

SHIELD = ("Our all-in-one lens coating bundle: premium anti-reflective treatment to cut distracting "
          "glare, built-in UV protection, and a durable scratch-resistant top coat for everyday wear.")
PRICES = {"SHIELDCOAT": "9.95", "HYDROPHOBIC": "4.95", "OLEOPHOBIC": "9.95", "ANTIFOG_CLOTH": "7.95"}
BASE = {"category": "SINGLE_VISION", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.60"}


class _Api(_Imported):
    def setUp(self):
        super().setUp()
        from Order.tests import _frame
        self.frame = _frame("ADDON-1", "20.00")
        self.c = APIClient(enforce_csrf_checks=False)
        self.c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"

    def cfg(self, **kw):
        s = LensPricingSettings.load()
        s.overrides = dict(s.overrides or {}, **kw)
        s.save()

    def rx(self, **kw):
        from Prescription.testing import rx_via_api
        base = dict(sphere_r=-3.0, sphere_l=-3.0, cylinder_r=0, cylinder_l=0, pd_l=31.5, pd_r=31.5)
        base.update(kw)
        return rx_via_api(self.c, **base)

    def create(self, selection, rx=None):
        body = {"frame": {"sku": self.frame.sku}, "lens_selection": selection}
        if rx is not None:
            body["prescription"] = {"id": rx.id}
        return self.c.post("/api/order/createcompleteset", body, format="json")

    def quote(self, url, body):
        return self.c.post(f"/api/lens-workflow/v2/{url}/", body, format="json")


class AddonConfigTests(_Api):
    def test_seeded_rows(self):
        for code, price in PRICES.items():
            row = LensCoating.objects.get(code=code)
            self.assertEqual((row.v2_price, row.is_active, row.is_included), (Decimal(price), True, False), code)
        self.assertEqual(LensCoating.objects.get(code="SHIELDCOAT").description, SHIELD)
        self.assertEqual(LensCoating.objects.get(code="HYDROPHOBIC").exclusive_group, "OLEO_HYDRO")
        self.assertEqual(LensCoating.objects.get(code="OLEOPHOBIC").exclusive_group, "OLEO_HYDRO")
        cloth = LensCoating.objects.get(code="ANTIFOG_CLOTH")
        self.assertEqual((cloth.kind, cloth.exclusive_group), ("accessory", ""))
        self.assertEqual(LensCoating.objects.get(code="SHIELDCOAT").kind, "coating")
        for code in ("ANTI_SCRATCH", "ANTI_GLARE", "UV_PROTECTION"):
            row = LensCoating.objects.get(code=code)
            self.assertEqual((row.is_included, row.price), (True, 0), code)

    def test_config_endpoint(self):
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["addon_coatings_enabled"] and r.data["show_included_coatings"])
        self.assertEqual([(a["code"], a["price"], a["kind"], a["is_included"]) for a in r.data["addon_coatings"]],
                         [("SHIELDCOAT", "9.95", "coating", False), ("HYDROPHOBIC", "4.95", "coating", False),
                          ("OLEOPHOBIC", "9.95", "coating", False), ("ANTIFOG_CLOTH", "7.95", "accessory", False)])
        self.assertEqual({a["code"] for a in r.data["included_coatings"]},
                         {"ANTI_SCRATCH", "ANTI_GLARE", "UV_PROTECTION"})
        self.assertNotIn("BLUE", {a["code"] for a in r.data["addon_coatings"]})

    def test_flags(self):
        self.cfg(show_included_coatings=False)
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual((r.data["show_included_coatings"], r.data["included_coatings"], len(r.data["addon_coatings"])),
                         (False, [], 4))
        self.cfg(addon_coatings_enabled=False)
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual((r.data["addon_coatings_enabled"], r.data["addon_coatings"]), (False, []))

    def test_configured_subset_and_inactive_filtered(self):
        self.cfg(addon_coatings=["ANTIFOG_CLOTH", "SHIELDCOAT", "BLUE_LIGHT_FILTERING", "ANTI_GLARE"])
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual([a["code"] for a in r.data["addon_coatings"]], ["ANTIFOG_CLOTH", "SHIELDCOAT"])
        LensCoating.objects.filter(code="SHIELDCOAT").update(is_active=False)
        r = self.c.get("/api/lens-workflow/v2/config/")
        self.assertEqual([a["code"] for a in r.data["addon_coatings"]], ["ANTIFOG_CLOTH"])

    def test_admin_price_change_is_used(self):
        LensCoating.objects.filter(code="HYDROPHOBIC").update(addon_price=Decimal("5.50"))
        r = self.quote("quote", {"category": "NON_RX", "selection": {"lens_type": "CLEAR"},
                                 "addon_coatings": ["HYDROPHOBIC"]})
        self.assertEqual(r.data["addon_total"], "5.50")


class AddonSelectionTests(_Api):
    def sel(self, **kw):
        return dict(BASE, **kw)

    def test_missing_empty_and_duplicates(self):
        self.assertEqual(selection_from_json(self.sel())[2]["addon_coatings"], [])
        self.assertEqual(selection_from_json(self.sel(addon_coatings=[]))[2]["addon_coatings"], [])
        got = selection_from_json(self.sel(addon_coatings=["ANTIFOG_CLOTH", "SHIELDCOAT", "SHIELDCOAT"]))[2]
        self.assertEqual(got["addon_coatings"], ["SHIELDCOAT", "ANTIFOG_CLOTH"])      # canonical order, deduped

    def test_rejections(self):
        for bad in (["NOPE"], ["BLUE"], ["BLUE_LIGHT_FILTERING"], ["ANTI_GLARE"], ["UV_PROTECTION"],
                    ["ANTI_SCRATCH"], "SHIELDCOAT", [1], [None], {"a": 1},
                    ["HYDROPHOBIC", "OLEOPHOBIC"], ["OLEOPHOBIC", "SHIELDCOAT", "HYDROPHOBIC"]):
            with self.assertRaises(E.SelectionError, msg=bad):
                selection_from_json(self.sel(addon_coatings=bad))

    def test_negative_effective_price_unavailable_zero_valid(self):
        from django.core.exceptions import ValidationError
        # override negative
        LensCoating.objects.filter(code="SHIELDCOAT").update(addon_price=Decimal("-9.95"))
        with self.assertRaises(E.SelectionError):
            selection_from_json(self.sel(addon_coatings=["SHIELDCOAT"]))
        self.assertNotIn("SHIELDCOAT", [a["code"] for a in A.addon_catalog(C.get_config())[0]])
        # fallback negative (no override)
        LensCoating.objects.filter(code="SHIELDCOAT").update(addon_price=None, price=Decimal("-1.00"))
        with self.assertRaises(E.SelectionError):
            selection_from_json(self.sel(addon_coatings=["SHIELDCOAT"]))
        # $0.00 stays valid
        LensCoating.objects.filter(code="SHIELDCOAT").update(addon_price=Decimal("0.00"))
        self.assertEqual(selection_from_json(self.sel(addon_coatings=["SHIELDCOAT"]))[2]["addon_coatings"],
                         ["SHIELDCOAT"])
        # model validation rejects a negative override
        row = LensCoating.objects.get(code="SHIELDCOAT")
        row.addon_price = Decimal("-0.01")
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_inactive_and_disabled(self):
        LensCoating.objects.filter(code="ANTIFOG_CLOTH").update(is_active=False)
        with self.assertRaises(E.SelectionError):
            selection_from_json(self.sel(addon_coatings=["ANTIFOG_CLOTH"]))
        LensCoating.objects.filter(code="ANTIFOG_CLOTH").update(is_active=True)
        self.cfg(addon_coatings_enabled=False)
        with self.assertRaises(E.SelectionError):
            selection_from_json(self.sel(addon_coatings=["SHIELDCOAT"]))
        self.assertEqual(selection_from_json(self.sel(addon_coatings=[]))[2]["addon_coatings"], [])

    def test_category_flags(self):
        self.cfg(addon_coatings_readers=False, addon_coatings_non_rx=False)
        with self.assertRaises(E.SelectionError):
            selection_from_json({"category": "READERS", "power": "2.25", "coating": "N",
                                 "addon_coatings": ["SHIELDCOAT"]})
        with self.assertRaises(E.SelectionError):
            selection_from_json(dict(self.sel(category="NON_RX"), addon_coatings=["SHIELDCOAT"]))
        selection_from_json(self.sel(addon_coatings=["SHIELDCOAT"]))                  # Rx still fine

    def test_cloth_combines_with_everything(self):
        for combo in (["SHIELDCOAT", "ANTIFOG_CLOTH"], ["HYDROPHOBIC", "ANTIFOG_CLOTH"],
                      ["OLEOPHOBIC", "ANTIFOG_CLOTH"], ["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"]):
            self.assertEqual(selection_from_json(self.sel(addon_coatings=combo))[2]["addon_coatings"], combo)

    def test_serializer_rejects_and_normalizes(self):
        rx = self.rx()
        r = self.create(self.sel(addon_coatings=["HYDROPHOBIC", "OLEOPHOBIC"]), rx)
        self.assertEqual(r.status_code, 400)
        r = self.create(self.sel(addon_coatings=["NOPE"]), rx)
        self.assertEqual(r.status_code, 400)
        r = self.create(self.sel(addon_coatings=["ANTIFOG_CLOTH", "SHIELDCOAT", "ANTIFOG_CLOTH"]), rx)
        self.assertEqual(r.status_code, 201, r.content)
        from Order.models import CompleteSet
        self.assertEqual(CompleteSet.objects.get(pk=r.data["id"]).lens_selection["addon_coatings"],
                         ["SHIELDCOAT", "ANTIFOG_CLOTH"])


class AddonQuoteTests(_Api):
    RX = {"category": "SINGLE_VISION", "od": {"sph": "-3.00"}, "os": {"sph": "-3.00"},
          "selection": {"lens_type": "CLEAR"}}

    def test_each_price_and_grand_total(self):
        plain = self.quote("quote", self.RX).data
        for code, price in PRICES.items():
            r = self.quote("quote", dict(self.RX, addon_coatings=[code]))
            self.assertEqual((r.status_code, r.data["addon_total"], r.data["addon_coatings"]), (200, price, [code]))
            for card, base in zip(r.data["cards"], plain["cards"]):
                rec, brec = card["recommended"], base["recommended"]
                self.assertEqual((rec["price"], rec["index"]), (brec["price"], brec["index"]))    # sheet unchanged
                self.assertEqual(Decimal(rec["grand_total"]), Decimal(rec["price"]) + Decimal(price))
                for o in card["folded"]:
                    self.assertEqual(Decimal(o["grand_total"]), Decimal(o["price"]) + Decimal(price))

    def test_no_addons_total_zero(self):
        r = self.quote("quote", self.RX)
        self.assertEqual((r.data["addon_total"], r.data["addon_coatings"]), ("0.00", []))
        self.assertEqual(r.data["cards"][1]["recommended"]["grand_total"], r.data["cards"][1]["recommended"]["price"])

    def test_addons_never_change_recommendation(self):
        a = self.quote("quote", self.RX).data
        b = self.quote("quote", dict(self.RX, addon_coatings=["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"])).data
        for ca, cb in zip(a["cards"], b["cards"]):
            self.assertEqual((ca["recommended_index"], ca["recommended"]["price"], ca["recommended"]["charged_index"]),
                             (cb["recommended_index"], cb["recommended"]["price"], cb["recommended"]["charged_index"]))

    def test_quote_rejects(self):
        for bad in (["HYDROPHOBIC", "OLEOPHOBIC"], ["NOPE"], ["BLUE"], "SHIELDCOAT"):
            self.assertEqual(self.quote("quote", dict(self.RX, addon_coatings=bad)).status_code, 400, bad)
            self.assertEqual(self.quote("reader-quote", {"power": "2.25", "addon_coatings": bad}).status_code, 400, bad)
        self.cfg(addon_coatings_enabled=False)
        self.assertEqual(self.quote("quote", dict(self.RX, addon_coatings=["SHIELDCOAT"])).status_code, 400)

    def test_every_category_and_reader_quote(self):
        shapes = {
            "SINGLE_VISION": {"od": {"sph": "-3.00"}, "os": {"sph": "-3.00"}},
            "BIFOCAL": {"od": {"sph": "-1.00", "add": "2.00"}, "os": {"sph": "-1.00", "add": "2.00"}},
            "PROGRESSIVE": {"od": {"sph": "-1.00", "add": "2.00"}, "os": {"sph": "-1.00", "add": "2.00"}},
            "NON_RX": {},
        }
        for cat, rx in shapes.items():
            r = self.quote("quote", dict(rx, category=cat, selection={"lens_type": "CLEAR"},
                                         addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]))
            self.assertEqual((cat, r.status_code, r.data["addon_total"]), (cat, 200, "17.90"), r.data)
        r = self.quote("reader-quote", {"power": "2.25", "addon_coatings": ["OLEOPHOBIC", "ANTIFOG_CLOTH"]})
        self.assertEqual((r.status_code, r.data["addon_total"]), (200, "17.90"))
        self.assertEqual([(o["price"], o["grand_total"]) for o in r.data["options"]],
                         [("34.95", "52.85"), ("44.95", "62.85"), ("14.95", "32.85"), ("19.95", "37.85")])

    def test_elite_and_core_both_priced(self):
        r = self.quote("quote", dict(self.RX, addon_coatings=["HYDROPHOBIC"]))
        self.assertEqual({c["line"] for c in r.data["cards"]}, {"premium", "economic"})


class AddonCartTests(_Api):
    def sel(self, **kw):
        return dict(BASE, **kw)

    def test_old_selection_unchanged(self):
        r = self.create(self.sel(), self.rx())
        self.assertEqual((r.status_code, r.data["sub_total"]), (201, "34.95"), r.content)
        self.assertEqual(r.data["accessories"], [])
        from Order.models import CompleteSet
        self.assertNotIn("addon_total", CompleteSet.objects.get(pk=r.data["id"]).price_snapshot)

    def test_combo_shield_oil_cloth(self):
        r = self.create(self.sel(addon_coatings=["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"]), self.rx())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["sub_total"], "62.80")                       # 20 + 14.95 + 27.85
        self.assertEqual(r.data["coatings"], ["ShieldCoat Protection Package", "Oil-Resistant Coating"])
        self.assertEqual(r.data["accessories"], ["Anti-Fog Lens Cloth"])
        self.assertIn("Anti-Fog Lens Cloth", r.data["lens_summary"])
        items = r.data["price_breakdown"]
        self.assertEqual([(i["component"], i["price"]) for i in items if i["component"] != "frame"],
                         [("lens", 14.95), ("coating_SHIELDCOAT", 9.95), ("coating_OLEOPHOBIC", 9.95),
                          ("accessory_ANTIFOG_CLOTH", 7.95)])
        self.assertEqual(sum(Decimal(str(i["price"])) for i in items) + Decimal("20.00"), Decimal(r.data["sub_total"]))
        from Order.models import CompleteSet
        snap = CompleteSet.objects.get(pk=r.data["id"]).price_snapshot
        self.assertEqual((snap["base_unit_price"], snap["addon_total"], snap["unit_price"]),
                         ("14.95", "27.85", "42.80"))
        self.assertEqual([a["code"] for a in snap["addon_coatings"]], ["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"])

    def test_shield_plus_water(self):
        r = self.create(self.sel(addon_coatings=["SHIELDCOAT", "HYDROPHOBIC"]), self.rx())
        self.assertEqual(r.data["sub_total"], "49.85")                       # 20 + 14.95 + 9.95 + 4.95

    def test_blue_not_charged_twice(self):
        rx = self.rx()
        blue = self.create(self.sel(coating="BLUE"), rx).data["sub_total"]
        both = self.create(self.sel(coating="BLUE", addon_coatings=["SHIELDCOAT"]), rx)
        self.assertEqual(Decimal(both.data["sub_total"]), Decimal(blue) + Decimal("9.95"))
        self.assertEqual(both.data["coatings"], ["Blue Light Filtering", "ShieldCoat Protection Package"])

    def test_every_category_incl_readers_non_rx(self):
        cases = [
            (self.sel(line="premium", index="1.60"), self.rx()),
            (self.sel(), self.rx()),
            ({"category": "NON_RX", "lens_type": "CLEAR", "coating": "N", "line": "economic", "index": "1.60"}, None),
            ({"category": "READERS", "power": "2.25", "coating": "N", "line": "premium"}, None),
            ({"category": "READERS", "power": "2.25", "coating": "BLUE", "line": "economic"}, None),
        ]
        for sel, rx in cases:
            plain = self.create(sel, rx)
            self.assertEqual(plain.status_code, 201, (sel, plain.content))
            withs = self.create(dict(sel, addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]), rx)
            self.assertEqual(withs.status_code, 201, (sel, withs.content))
            self.assertEqual(Decimal(withs.data["sub_total"]) - Decimal(plain.data["sub_total"]), Decimal("17.90"), sel)
            self.assertEqual(withs.data["accessories"], ["Anti-Fog Lens Cloth"])

    def test_patch_and_clear_all(self):
        rx = self.rx()
        cid = self.create(self.sel(addon_coatings=["SHIELDCOAT"]), rx).data["id"]
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}", {"lens_selection": self.sel(
            addon_coatings=["ANTIFOG_CLOTH"])}, format="json")
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertEqual(r.data["sub_total"], "42.90")
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}", {"lens_selection": self.sel(addon_coatings=[])},
                         format="json")
        self.assertEqual((r.status_code, r.data["sub_total"], r.data["accessories"]), (200, "34.95", []), r.content)

    def test_flag_off_after_save_makes_the_cart_line_unavailable(self):
        r = self.create(self.sel(addon_coatings=["SHIELDCOAT"]), self.rx())
        self.cfg(addon_coatings_enabled=False)
        from Order.models import CompleteSet
        from lens_workflow.pricing import LensNotOffered, lens_total_for_complete_set
        with self.assertRaises(LensNotOffered):
            lens_total_for_complete_set(CompleteSet.objects.get(pk=r.data["id"]))

    def test_paid_snapshot_is_frozen(self):
        from Order.models import CompleteSet, OrderInfo
        rx = self.rx()
        cid = self.create(self.sel(addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]), rx).data["id"]
        open_id = self.create(self.sel(addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]), rx).data["id"]
        order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        cs = CompleteSet.objects.get(pk=cid)
        cs.order = order
        cs.save()
        self.assertEqual(str(cs.sub_total), "52.85")
        LensCoating.objects.filter(code="SHIELDCOAT").update(price=Decimal("19.95"), label="Renamed", addon_label="Renamed")
        LensCoating.objects.filter(code="ANTIFOG_CLOTH").update(is_active=False)
        self.cfg(addon_coatings_enabled=False)
        before = dict(CompleteSet.objects.get(pk=cid).price_snapshot)
        cs = CompleteSet.objects.get(pk=cid)
        cs.save()
        self.assertEqual(str(cs.sub_total), "52.85")
        self.assertEqual(cs.price_snapshot, before)
        from lens_workflow.pricing_v2.labels import selection_labels
        lab = selection_labels(cs.lens_selection, snapshot=cs.price_snapshot)
        self.assertEqual((lab["coatings"], lab["accessories"]), (["ShieldCoat Protection Package"], ["Anti-Fog Lens Cloth"]))
        # the open twin is no longer sellable with the flag off
        from lens_workflow.pricing import LensNotOffered, lens_total_for_complete_set
        with self.assertRaises(LensNotOffered):
            lens_total_for_complete_set(CompleteSet.objects.get(pk=open_id))

    def test_confirmation_email_lists_v2_addons_and_keeps_legacy_rendering(self):
        from django.core import mail
        from Order.email_service import send_order_confirmation
        from Order.models import CompleteSet, OrderInfo
        sel = self.sel(addon_coatings=["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"])
        cid = self.create(sel, self.rx()).data["id"]
        order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        cs = CompleteSet.objects.get(pk=cid)
        cs.order = order
        cs.save()
        LensCoating.objects.filter(code="SHIELDCOAT").update(addon_label="Renamed later")
        send_order_confirmation(order)
        html = mail.outbox[-1].alternatives[0][0]
        self.assertIn("<strong>Coatings:</strong> ShieldCoat Protection Package, Oil-Resistant", html.replace("Oil Resistant", "Oil-Resistant"))
        self.assertIn("<strong>Accessories:</strong> Anti-Fog Lens Cloth", html)
        self.assertNotIn("Renamed later", html)
        self.assertNotIn("Lens Type:", html)
        # legacy order still renders the legacy lines
        from Order.tests import _frame
        legacy = OrderInfo.objects.create(email="b@example.com", payment_status="PAID", refound_amount=0)
        from lens_workflow.models import LensReaderStrength
        rs = LensReaderStrength.objects.create(strength_value=Decimal("1.50"), label="+1.50", price=0)
        CompleteSet.objects.create(frame=self.frame, order=legacy, reader_strength=rs)
        send_order_confirmation(legacy)
        html = mail.outbox[-1].alternatives[0][0]
        self.assertIn("<strong>Reader Strength:</strong> +1.50", html)
        self.assertNotIn("Accessories:", html)

    def test_open_cart_reprices_with_new_addon_price(self):
        cid = self.create(self.sel(addon_coatings=["HYDROPHOBIC"]), self.rx()).data["id"]
        LensCoating.objects.filter(code="HYDROPHOBIC").update(addon_price=Decimal("6.00"))
        from Order.models import CompleteSet
        cs = CompleteSet.objects.get(pk=cid)
        cs.save()
        self.assertEqual(str(cs.sub_total), "40.95")

    def test_idempotency_fingerprint(self):
        from Order.add_key import _canon_selection
        a = _canon_selection(self.sel(addon_coatings=["ANTIFOG_CLOTH", "SHIELDCOAT", "SHIELDCOAT"]))
        b = _canon_selection(self.sel(addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]))
        c = _canon_selection(self.sel(addon_coatings=["SHIELDCOAT"]))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(_canon_selection(self.sel()), _canon_selection(self.sel(addon_coatings=[])))
        self.assertNotEqual(_canon_selection(self.sel()), c)

    def test_legacy_workflow_does_not_offer_v2_only_rows(self):
        from lens_workflow.models import LensCoating as LC
        self.assertEqual(set(LC.V2_ONLY_CODES), {"SHIELDCOAT", "ANTIFOG_CLOTH"})


class AddonOrderTotalsTests(_Api):
    """BOGO / coupon rules unchanged; the add-on amount is part of the pair's lens subtotal."""

    def test_bogo_keeps_addons_on_both_pairs(self):
        from Order.test_bogo import _bogo_promo, _frame
        from Order.models import CompleteSet
        from Order.service.order_service import OrderService, bogo_discount_for_sets
        promo = _bogo_promo()
        rx = self.rx()
        sets = []
        for sku, price in (("BG-A-1", "30.00"), ("BG-B-1", "50.00")):
            f = _frame(sku, Decimal(price))
            promo.productInstance.add(f)
            cs = CompleteSet.objects.create(frame=f, lens_selection=dict(BASE, addon_coatings=["SHIELDCOAT", "ANTIFOG_CLOTH"]),
                                            prescription_id=rx.id)
            sets.append(cs)
        totals = [OrderService.calculate_complete_set_sub_total(cs) for cs in sets]
        self.assertEqual(totals, [Decimal("62.85"), Decimal("82.85")])        # frame + 14.95 + 17.90
        self.assertEqual(bogo_discount_for_sets(sets), Decimal("30.00"))      # the cheaper FRAME only

    def test_lens_percentage_coupon_and_order_discount_see_the_addon_amount(self):
        from types import SimpleNamespace
        from General.models import Coupon
        from Order.models import CompleteSet
        from Order.service.order_service import OrderService
        rx = self.rx()
        cs = CompleteSet.objects.get(pk=self.create(
            dict(BASE, addon_coatings=["SHIELDCOAT", "OLEOPHOBIC", "ANTIFOG_CLOTH"]), rx).data["id"])
        coupon = Coupon.objects.create(code="LENS10", online=True, lens_discount_type="Percentage",
                                       lens_discount_amount=Decimal("10"),
                                       frame_discount_type="Percentage", frame_discount_amount=Decimal("0"))
        order = SimpleNamespace(coupon_used=coupon, customer=None)
        self.assertEqual(OrderService.calculate_complete_set_sub_total(cs), Decimal("62.80"))
        self.assertEqual(OrderService.calculate_lens_discount(order, cs), Decimal("4.28"))     # 10% of 14.95 + 27.85
        self.assertEqual(OrderService.calculate_frame_discount(order, cs), Decimal("0.00"))


LEGACY = {"HYDROPHOBIC": ("Hydrophobic", "9.95", "Repels water, fingerprints, and oil \u2014 includes Oleophobic's benefit."),
          "OLEOPHOBIC": ("Oleophobic", "4.95", "Repels oil and fingerprints \u2014 smudges wipe off more easily.")}


class LegacyRowsUnchangedTests(_Api):
    """The v2 add-on prices live in addon_*; legacy rows / carts / order breakdowns keep v1 values."""

    def test_legacy_rows_keep_v1_label_price_description(self):
        for code, (label, price, desc) in LEGACY.items():
            row = LensCoating.objects.get(code=code)
            self.assertEqual((row.label, str(row.price), row.description), (label, price, desc), code)
        self.assertEqual(LensCoating.objects.get(code="OLEOPHOBIC").v2_label, "Oil-Resistant Coating")

    def test_paid_v1_order_breakdown_is_unchanged(self):
        from Order.models import CompleteSet, OrderInfo
        from Order.service.order_service import get_complete_set_line_items
        from lens_workflow.models import LensReaderStrength
        strength = LensReaderStrength.objects.create(strength_value=Decimal("1.00"), label="+1.00", price=0)
        cs = CompleteSet.objects.create(frame=self.frame, reader_strength=strength)
        cs.coatings.add(LensCoating.objects.get(code="OLEOPHOBIC"))
        cs.order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        cs.save()
        rows = [r for r in get_complete_set_line_items(cs) if str(r.get("component", "")).startswith("coating_")]
        self.assertEqual([(r["label"], r["price"]) for r in rows], [("Oleophobic", 4.95)])


class LegacyV1CartPriceTests(TestCase):
    """No price table active: the old v1 stack, which sums the legacy coating prices."""

    def test_each_coating_keeps_its_price(self):
        from Order.models import CompleteSet
        from Order.tests import _frame
        from lens_workflow.models import LensReaderStrength
        frame = _frame("LEG-1", "20.00")
        strength = LensReaderStrength.objects.create(strength_value=Decimal("1.00"), label="+1.00", price=0)
        for code, (_l, price, _d) in LEGACY.items():
            cs = CompleteSet.objects.create(frame=frame, reader_strength=strength)
            cs.coatings.add(LensCoating.objects.get(code=code))
            cs.refresh_from_db()
            self.assertEqual(cs.sub_total, Decimal("20.00") + Decimal(price), code)


class LegacyCartWriteTests(_Api):
    def post(self, coatings, **extra):
        body = {"frame": {"sku": self.frame.sku}, "coatings": coatings}
        if "lens_selection" not in extra:
            body["reader_strength"] = self.strength.pk
        return self.c.post("/api/order/createcompleteset", dict(body, **extra), format="json")

    def setUp(self):
        super().setUp()
        from lens_workflow.models import LensReaderStrength
        self.strength = LensReaderStrength.objects.create(strength_value=Decimal("1.00"), label="+1.00", price=0)
        LensCoating.objects.get_or_create(code="BLUE_LIGHT_FILTERING", defaults=dict(
            label="Blue Light Filtering", price=Decimal("9.95")))

    def ids(self, *codes):
        return [LensCoating.objects.get(code=c).pk for c in codes]

    def test_v2_only_inactive_and_unknown_rows_rejected(self):
        for codes in (("SHIELDCOAT",), ("ANTIFOG_CLOTH",), ("BLUE_LIGHT_FILTERING", "ANTIFOG_CLOTH")):
            self.assertEqual(self.post(self.ids(*codes)).status_code, 400, codes)
        LensCoating.objects.filter(code="BLUE_LIGHT_FILTERING").update(is_active=False)
        self.assertEqual(self.post(self.ids("BLUE_LIGHT_FILTERING")).status_code, 400)
        self.assertEqual(self.post([999999]).status_code, 400)

    def test_exclusive_group_rejected_on_create_and_update(self):
        self.assertEqual(self.post(self.ids("HYDROPHOBIC", "OLEOPHOBIC")).status_code, 400)
        r = self.post(self.ids("HYDROPHOBIC"))
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.data["id"]
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}", {"coatings": self.ids("HYDROPHOBIC", "OLEOPHOBIC")}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}", {"coatings": self.ids("OLEOPHOBIC")}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_legacy_coatings_with_v2_selection_rejected(self):
        sel = dict(BASE)
        self.assertEqual(self.post(self.ids("OLEOPHOBIC"), lens_selection=sel).status_code, 400)
        r = self.create(sel, self.rx())
        self.assertEqual(r.status_code, 201, r.content)
        r = self.c.patch(f"/api/order/updatecompleteset/{r.data['id']}", {"coatings": self.ids("OLEOPHOBIC")}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        # a legacy cart that already has coatings cannot be given a v2 selection either
        legacy = self.post(self.ids("OLEOPHOBIC"))
        self.assertEqual(legacy.status_code, 201, legacy.content)
        r = self.c.patch(f"/api/order/updatecompleteset/{legacy.data['id']}", {"lens_selection": sel}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_valid_legacy_coatings_still_work(self):
        r = self.post(self.ids("BLUE_LIGHT_FILTERING", "OLEOPHOBIC"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(sorted(r.data["coatings"]), ["Blue Light Filtering", "Oleophobic"])


    def test_paid_legacy_coatings_need_a_lens_configuration(self):
        from Order.models import CompleteSet
        free = self.c.post("/api/order/createcompleteset",
                           {"frame": {"sku": self.frame.sku}, "coatings": []}, format="json")
        self.assertEqual(free.status_code, 201, free.content)
        body = {"frame": {"sku": self.frame.sku}, "coatings": self.ids("OLEOPHOBIC")}
        self.assertEqual(self.c.post("/api/order/createcompleteset", body, format="json").status_code, 400)
        cid = free.data["id"]
        url = f"/api/order/updatecompleteset/{cid}"
        self.assertEqual(self.c.patch(url, {"coatings": self.ids("OLEOPHOBIC")}, format="json").status_code, 400)
        self.assertEqual(CompleteSet.objects.get(pk=cid).sub_total, Decimal("20.00"))   # nothing slipped in
        # adding the lens in the same PATCH is fine, and the coating is charged
        r = self.c.patch(url, {"coatings": self.ids("OLEOPHOBIC"), "reader_strength": self.strength.pk}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(CompleteSet.objects.get(pk=cid).sub_total, Decimal("24.95"))
        # removing the lens while the paid coating stays is refused
        r = self.c.patch(url, {"reader_strength": None}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(CompleteSet.objects.get(pk=cid).sub_total, Decimal("24.95"))

    def test_cart_and_checkout_subtotals_after_rejected_frame_only_coating(self):
        from Order.models import CompleteSet
        from Order.service.order_service import OrderService
        r = self.c.post("/api/order/createcompleteset",
                        {"frame": {"sku": self.frame.sku}, "coatings": self.ids("OLEOPHOBIC")}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(CompleteSet.objects.count(), 0)
        ok = self.post(self.ids("OLEOPHOBIC"))
        cs = CompleteSet.objects.get(pk=ok.data["id"])
        self.assertEqual(cs.sub_total, Decimal("24.95"))
        self.assertEqual(OrderService.calculate_complete_set_sub_total(cs), Decimal("24.95"))

    def test_paid_legacy_coatings_without_priceable_lens_are_not_purchasable(self):
        from Order.models import CompleteSet
        from Order.service.order_service import OrderService
        from lens_workflow.models import LensType
        from lens_workflow.pricing import LensNotOffered, lens_total_for_complete_set
        lt = LensType.objects.create(code="SVX", label="SV", is_prescription_required=True,
                                     index_recommendation_category="SINGLE_VISION", is_active=True)
        oleo = LensCoating.objects.get(code="OLEOPHOBIC")
        # incomplete legacy config (lens type only), empty legacy price table
        cs = CompleteSet.objects.create(frame=self.frame, lens_type=lt)
        cs.coatings.add(oleo)
        with self.assertRaises(LensNotOffered):
            lens_total_for_complete_set(cs)
        with self.assertRaises(LensNotOffered):
            OrderService.calculate_complete_set_sub_total(cs)
        # previously saved frame-only cart with a paid coating (bypasses the serializer)
        old = CompleteSet.objects.create(frame=self.frame)
        old.coatings.add(oleo)
        with self.assertRaises(LensNotOffered):
            OrderService.calculate_complete_set_sub_total(old)
        # legitimate zero-priced lens and included-only coatings are unchanged
        ok = CompleteSet.objects.create(frame=self.frame, reader_strength=self.strength)
        self.assertEqual(lens_total_for_complete_set(ok), Decimal("0.00"))
        ok.coatings.add(LensCoating.objects.get(code="ANTI_GLARE"))
        self.assertEqual(lens_total_for_complete_set(ok), Decimal("0.00"))
        plain = CompleteSet.objects.create(frame=self.frame, lens_type=lt)
        self.assertEqual(lens_total_for_complete_set(plain), Decimal("0.00"))

    def test_invalid_legacy_create_is_rejected_and_rolled_back(self):
        from Order.models import CompleteSet
        from lens_workflow.models import LensType
        lt = LensType.objects.create(code="SVW", label="SV", is_prescription_required=True,
                                     index_recommendation_category="SINGLE_VISION", is_active=True)
        body = {"frame": {"sku": self.frame.sku}, "lens_type": lt.pk, "coatings": self.ids("OLEOPHOBIC")}
        r = self.c.post("/api/order/createcompleteset", body, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_patch_removing_reader_strength_and_paid_coatings_together(self):
        from Order.models import CompleteSet
        r = self.post(self.ids("OLEOPHOBIC"))
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.data["id"]
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}",
                         {"reader_strength": None, "coatings": []}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        cs = CompleteSet.objects.get(pk=cid)
        self.assertEqual(cs.sub_total, Decimal("20.00"))
        self.assertEqual(cs.coatings.count(), 0)
        self.assertIsNone(cs.reader_strength_id)

    def test_invalid_patch_rolls_back_coatings_too(self):
        from Order.models import CompleteSet
        free = self.c.post("/api/order/createcompleteset",
                           {"frame": {"sku": self.frame.sku}, "coatings": []}, format="json")
        cid = free.data["id"]
        r = self.c.patch(f"/api/order/updatecompleteset/{cid}", {"coatings": self.ids("OLEOPHOBIC")}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(CompleteSet.objects.get(pk=cid).coatings.count(), 0)

    def test_unpaid_legacy_cart_refuses_deactivated_coating_paid_keeps_it(self):
        from Order.models import CompleteSet, OrderInfo
        from lens_workflow.pricing import LensNotOffered, lens_total_for_complete_set
        ok = self.post(self.ids("OLEOPHOBIC"))
        cs = CompleteSet.objects.get(pk=ok.data["id"])
        self.assertEqual(lens_total_for_complete_set(cs), Decimal("4.95"))
        LensCoating.objects.filter(code="OLEOPHOBIC").update(is_active=False)
        cs = CompleteSet.objects.get(pk=cs.pk)
        with self.assertRaises(LensNotOffered):
            lens_total_for_complete_set(cs)
        order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        CompleteSet.objects.filter(pk=cs.pk).update(order=order)
        cs = CompleteSet.objects.get(pk=cs.pk)
        lens_total_for_complete_set(cs)   # paid: no refusal

    def _legacy_pair_with_coatings(self, *codes):
        """Non-reader legacy pair created through the API, then given coatings behind the serializer's back."""
        from Order.models import CompleteSet
        from lens_workflow.models import LensType
        lt = LensType.objects.get_or_create(code="SVQ", defaults=dict(
            label="SV", is_prescription_required=True,
            index_recommendation_category="SINGLE_VISION", is_active=True))[0]
        r = self.c.post("/api/order/createcompleteset",
                        {"frame": {"sku": self.frame.sku}, "lens_type": lt.pk}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        CompleteSet.objects.get(pk=r.data["id"]).coatings.add(*self.ids(*codes))
        return r.data["id"]

    def _guest_checkout(self, ids):
        return self.c.post("/api/order/create_pending_guest", {
            "complete_set_ids": ids, "email": "guest@example.com",
            "address_data": {"full_name": "A B", "phone": "5555550100", "address": "1 Main St",
                             "city": "Austin", "province_state": "TX", "country": "United States",
                             "post_code": "78701"},
            "shipping_method": "Priority Shipping", "country": "United States"}, format="json")

    def test_cart_get_survives_deactivated_legacy_coating_and_checkout_refuses(self):
        good = self.post([]).data["id"]
        bad = self._legacy_pair_with_coatings("OLEOPHOBIC")
        for cid in (good, bad):
            self.assertEqual(self.c.post("/api/order/guest_cart", {"action": "add", "complete_set_id": cid},
                                         format="json").status_code, 200)
        LensCoating.objects.filter(code="OLEOPHOBIC").update(is_active=False)
        cart = self.c.post("/api/order/guest_cart", {"action": "get"}, format="json")
        self.assertEqual(cart.status_code, 200, cart.content)
        by_id = {s["id"]: s for s in cart.data["eyeglasses_set"]}
        self.assertTrue(any(i.get("unavailable") for i in by_id[bad]["price_breakdown"]))
        self.assertIn("no longer available", by_id[bad]["lens_unavailable"])
        self.assertFalse(any(i.get("unavailable") for i in by_id[good]["price_breakdown"]))
        self.assertIsNone(by_id[good]["lens_unavailable"])
        r = self._guest_checkout([good, bad])
        self.assertGreaterEqual(r.status_code, 400, r.content)
        from Order.models import OrderInfo
        self.assertEqual(OrderInfo.objects.count(), 0)
        gone = self.c.post("/api/order/guest_cart", {"action": "remove", "complete_set_id": bad}, format="json")
        self.assertEqual(gone.status_code, 200, gone.content)
        self.assertEqual([s["id"] for s in gone.data["eyeglasses_set"]], [good])
        self.assertEqual(self._guest_checkout([good]).status_code, 201)

    def test_persisted_exclusive_or_v2_only_legacy_coatings_refused_at_checkout(self):
        from Order.models import CompleteSet, OrderInfo
        from lens_workflow.pricing import LensNotOffered, lens_total_for_complete_set
        cases = [("HYDROPHOBIC", "OLEOPHOBIC"), ("SHIELDCOAT",), ("ANTIFOG_CLOTH",)]
        for codes in cases:
            cid = self._legacy_pair_with_coatings(*codes)
            with self.assertRaises(LensNotOffered, msg=codes):
                lens_total_for_complete_set(CompleteSet.objects.get(pk=cid))
            self.assertGreaterEqual(self._guest_checkout([cid]).status_code, 400, codes)
        # exclusive group changed by an admin after both were saved
        LensCoating.objects.filter(code__in=("BLUE_LIGHT_FILTERING", "ANTI_GLARE")).update(exclusive_group="G")
        cid = self._legacy_pair_with_coatings("BLUE_LIGHT_FILTERING", "ANTI_GLARE")
        with self.assertRaises(LensNotOffered):
            lens_total_for_complete_set(CompleteSet.objects.get(pk=cid))
        self.assertEqual(OrderInfo.objects.count(), 0)
        # paid orders keep what was bought
        order = OrderInfo.objects.create(email="a@example.com", payment_status="PAID", refound_amount=0)
        CompleteSet.objects.filter(pk=cid).update(order=order)
        from lens_workflow.pricing import _coatings_of
        self.assertEqual(len(_coatings_of(CompleteSet.objects.get(pk=cid))), 2)

    def test_water_oil_exclusive_by_code_even_with_blank_or_different_groups(self):
        for water, oil in (("", ""), ("A", "B"), ("", "OLEO_HYDRO")):
            LensCoating.objects.filter(code="HYDROPHOBIC").update(exclusive_group=water)
            LensCoating.objects.filter(code="OLEOPHOBIC").update(exclusive_group=oil)
            self.assertEqual(self.post(self.ids("HYDROPHOBIC", "OLEOPHOBIC")).status_code, 400, (water, oil))
            with self.assertRaises(E.SelectionError):
                A.resolve_addons(["HYDROPHOBIC", "OLEOPHOBIC"], {"addon_coatings_enabled": True,
                                 "addon_coatings": list(PRICES)}, E.READERS)

    def test_legacy_summary_and_quote_use_the_same_coating_rules(self):
        from lens_workflow.models import LensType, LensFunctionPath, LensIndexOption
        lt = LensType.objects.create(code="SVD", label="SV", is_prescription_required=True,
                                     index_recommendation_category="SINGLE_VISION", is_active=True)
        fp = LensFunctionPath.objects.create(lens_type=lt, function_code="CLEAR", function_label="Classic",
                                             extra_price=Decimal("0"), is_active=True)
        ix = LensIndexOption.objects.create(lens_type=lt, index_value=Decimal("1.60"), tier="Core",
                                            option_label="1.60", price=Decimal("10"), is_active=True)

        def summary(*codes):
            ids = ",".join(str(i) for i in self.ids(*codes))
            return self.c.get("/api/lens-workflow/summary/", {
                "lens_type_id": lt.id, "function_path_id": fp.id, "index_option_id": ix.id, "coating_ids": ids})

        def rxquote(**kw):
            return self.c.post("/api/lens-workflow/rx-quote/", dict({
                "od": {"sph": "-3.00", "cyl": "0"}, "os": {"sph": "-3.00", "cyl": "0"},
                "lens_type_id": lt.id, "function_path_id": fp.id, "index_option_id": ix.id}, **kw), format="json")

        self.assertEqual(summary("OLEOPHOBIC").status_code, 200)
        self.assertEqual(summary("SHIELDCOAT").status_code, 404)
        self.assertEqual(summary("HYDROPHOBIC", "OLEOPHOBIC").status_code, 400)
        LensCoating.objects.filter(code="BLUE_LIGHT_FILTERING").update(is_active=False)
        self.assertEqual(summary("BLUE_LIGHT_FILTERING").status_code, 404)
        LensCoating.objects.filter(code="BLUE_LIGHT_FILTERING").update(is_active=True)
        LensCoating.objects.filter(code="OLEOPHOBIC").update(is_active=False)
        self.assertEqual(summary("OLEOPHOBIC").status_code, 404)
        self.assertEqual(rxquote(coating_ids=self.ids("OLEOPHOBIC")).status_code, 400)
        self.assertEqual(rxquote(coating_codes=["OLEOPHOBIC"]).status_code, 400)
        LensCoating.objects.filter(code="BLUE_LIGHT_FILTERING").update(is_active=False)
        self.assertEqual(rxquote(coating_codes=["BLUE_LIGHT_FILTERING"]).status_code, 400)
        LensCoating.objects.filter(code="BLUE_LIGHT_FILTERING").update(is_active=True)
        self.assertEqual(rxquote(coating_ids=self.ids("SHIELDCOAT")).status_code, 400)
        LensCoating.objects.filter(code="OLEOPHOBIC").update(is_active=True)
        self.assertEqual(rxquote(coating_ids=self.ids("OLEOPHOBIC")).status_code, 200)


class Migration0022Tests(_Api):
    def mod(self):
        import importlib
        return importlib.import_module("lens_workflow.migrations.0022_lenscoating_kind_and_addons")

    def run_fn(self, fn):
        from django.apps import apps
        fn(apps, None)

    def test_forward_touches_only_what_it_creates_and_keeps_admin_edits(self):
        m = self.mod()
        LensCoating.objects.filter(code="SHIELDCOAT").update(price=Decimal("12.00"), is_active=False)
        LensCoating.objects.filter(code="ANTI_GLARE").update(price=Decimal("1.00"), is_active=False, label="AG")
        LensCoating.objects.filter(code="HYDROPHOBIC").update(price=Decimal("8.00"), label="My water")
        self.run_fn(m.seed)                                    # re-apply
        s = LensCoating.objects.get(code="SHIELDCOAT")
        self.assertEqual((s.price, s.is_active), (Decimal("12.00"), False))
        g = LensCoating.objects.get(code="ANTI_GLARE")
        self.assertEqual((g.price, g.is_active, g.label), (Decimal("1.00"), False, "AG"))
        h = LensCoating.objects.get(code="HYDROPHOBIC")
        self.assertEqual((h.price, h.label, h.v2_price), (Decimal("8.00"), "My water", Decimal("4.95")))

    def test_reverse_is_a_data_noop(self):
        m = self.mod()
        LensCoating.objects.filter(code="SHIELDCOAT").update(price=Decimal("12.00"))
        before = list(LensCoating.objects.order_by("id").values())
        self.run_fn(m.unseed)
        self.assertEqual(list(LensCoating.objects.order_by("id").values()), before)

    def test_forward_fixes_kind_but_keeps_active_text_and_price(self):
        m = self.mod()
        LensCoating.objects.filter(code="ANTIFOG_CLOTH").update(
            kind="coating", is_active=False, price=Decimal("3.00"), description="mine")
        LensCoating.objects.filter(code="SHIELDCOAT").update(kind="accessory", price=Decimal("12.00"))
        self.run_fn(m.seed)
        c = LensCoating.objects.get(code="ANTIFOG_CLOTH")
        self.assertEqual((c.kind, c.is_active, c.price, c.description), ("accessory", False, Decimal("3.00"), "mine"))
        s = LensCoating.objects.get(code="SHIELDCOAT")
        self.assertEqual((s.kind, s.price), ("coating", Decimal("12.00")))


class MigrationRoundTripTests(TransactionTestCase):
    """Real MigrationExecutor 0021 -> 0022 -> 0021 -> 0022 on populated rows."""

    def test_round_trip_keeps_rows(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        app = "lens_workflow"
        old, new = [(app, "0021_premium_line_description_empty")], [(app, "0022_lenscoating_kind_and_addons")]

        def go(target):
            ex = MigrationExecutor(connection)
            ex.migrate(target)
            return ex.loader.project_state(target).apps

        try:
            apps = go(old)
            C = apps.get_model(app, "LensCoating")
            C.objects.update_or_create(code="SHIELDCOAT", defaults=dict(
                label="Mine", price=Decimal("12.00"), sort_order=1, is_active=True))
            C.objects.update_or_create(code="ANTIFOG_CLOTH", defaults=dict(
                label="Cloth", price=Decimal("3.00"), is_active=False))
            hydro_price = Decimal("9.95")
            C.objects.update_or_create(code="HYDROPHOBIC", defaults=dict(label="Hydrophobic", price=hydro_price))
            apps = go(new)
            C = apps.get_model(app, "LensCoating")
            s, c = C.objects.get(code="SHIELDCOAT"), C.objects.get(code="ANTIFOG_CLOTH")
            self.assertEqual((s.label, s.price, s.kind), ("Mine", Decimal("12.00"), "coating"))
            self.assertEqual((c.price, c.kind, c.is_active), (Decimal("3.00"), "accessory", False))
            self.assertEqual(C.objects.get(code="HYDROPHOBIC").price, hydro_price)
            C.objects.filter(code="SHIELDCOAT").update(price=Decimal("13.00"))
            apps = go(old)                      # reverse: rows stay, columns go
            C = apps.get_model(app, "LensCoating")
            self.assertEqual(C.objects.get(code="SHIELDCOAT").price, Decimal("13.00"))
            self.assertTrue(C.objects.filter(code="ANTIFOG_CLOTH").exists())
            apps = go(new)                      # reapply
            C = apps.get_model(app, "LensCoating")
            self.assertEqual(C.objects.get(code="SHIELDCOAT").price, Decimal("13.00"))
            self.assertEqual(C.objects.get(code="ANTIFOG_CLOTH").kind, "accessory")
        finally:
            go(MigrationExecutor(connection).loader.graph.leaf_nodes())
