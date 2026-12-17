"""Coatings & Add-ons step (SHIELDCOAT / HYDROPHOBIC / OLEOPHOBIC / ANTIFOG_CLOTH)."""
from decimal import Decimal

from rest_framework.test import APIClient

from lens_workflow.models import LensCoating, LensPricingSettings
from lens_workflow.pricing_v2 import addons as A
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
            self.assertEqual((row.price, row.is_active, row.is_included), (Decimal(price), True, False), code)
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
        LensCoating.objects.filter(code="HYDROPHOBIC").update(price=Decimal("5.50"))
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
        LensCoating.objects.filter(code="SHIELDCOAT").update(price=Decimal("19.95"), label="Renamed")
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

    def test_open_cart_reprices_with_new_addon_price(self):
        cid = self.create(self.sel(addon_coatings=["HYDROPHOBIC"]), self.rx()).data["id"]
        LensCoating.objects.filter(code="HYDROPHOBIC").update(price=Decimal("6.00"))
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
