"""Deleting a saved prescription must never blank it on an order or cart item
(CompleteSet.prescription is SET_NULL): used rows are archived instead."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order.serializer import CompleteSetSerializer
from Order.tests import _address_fields, _frame
from Prescription.limits import MAX_SAVED_PRESCRIPTIONS
from Prescription.models import PrescriptionInfo

User = get_user_model()


def _client(user=None):
    c = APIClient()
    c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
    if user:
        c.force_login(user)
    return c


class ArchiveOnDeleteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="a@example.com", email="a@example.com", password="pw-Test-2026")
        self.c = _client(self.user)
        self.frame = _frame("ARCH-1", "20.00")
        self.rx = PrescriptionInfo.objects.create(
            customer=self.user, nickname="Mine", sphere_r=D("-2.50"), sphere_l=D("-3.00"),
            cylinder_r=D("-0.75"), axis_r=90, pd_r=D("31.5"), pd_l=D("31.5"))
        addr = Address.objects.create(customer=self.user, **_address_fields())
        self.order = OrderInfo.objects.create(
            customer=self.user, email="a@example.com", order_number="ELW-T-ARCH1", order_status="PROCESSING",
            payment_status="PAID", address=addr, sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, refound_status="", comment="")
        self.cs = CompleteSet.objects.create(frame=self.frame, prescription=self.rx, order=self.order)

    def test_delete_rx_on_placed_order_keeps_full_rx_on_order(self):
        self.assertEqual(self.c.delete(f"/api/prescriptions/{self.rx.id}").status_code, 204)
        self.cs.refresh_from_db()
        self.assertEqual(self.cs.prescription_id, self.rx.id)
        rx = PrescriptionInfo.objects.get(id=self.rx.id)
        self.assertIsNotNone(rx.archived_at)
        self.assertEqual((rx.sphere_r, rx.sphere_l, rx.cylinder_r, rx.axis_r, rx.pd_r),
                         (D("-2.50"), D("-3.00"), D("-0.75"), 90, D("31.50")))
        data = CompleteSetSerializer(self.cs, context={"request": None}).data
        self.assertEqual(data["prescription"]["nickname"], "Mine")
        self.assertEqual(D(str(data["prescription"]["sphere_r"])), D("-2.50"))

    def test_order_detail_still_shows_archived_rx(self):
        self.c.delete(f"/api/prescriptions/{self.rx.id}")
        res = self.c.get(f"/api/order/{self.order.id}")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Mine", res.content.decode())

    def test_delete_rx_on_cart_item_keeps_the_item_intact(self):
        cart_rx = PrescriptionInfo.objects.create(customer=self.user, nickname="Cart")
        item = CompleteSet.objects.create(frame=self.frame, prescription=cart_rx)
        self.user.refresh_from_db()
        self.user.shopping_cart.eyeglasses_set.add(item)
        self.assertEqual(self.c.delete(f"/api/prescriptions/{cart_rx.id}").status_code, 204)
        item.refresh_from_db()
        self.assertEqual(item.prescription_id, cart_rx.id)

    def test_unreferenced_rx_is_really_deleted(self):
        free = PrescriptionInfo.objects.create(customer=self.user, nickname="Free")
        self.assertEqual(self.c.delete(f"/api/prescriptions/{free.id}").status_code, 204)
        self.assertFalse(PrescriptionInfo.objects.filter(id=free.id).exists())

    def test_archived_rows_are_hidden_from_lists_but_admin_manager_sees_them(self):
        self.c.delete(f"/api/prescriptions/{self.rx.id}")
        ids = [r["id"] for r in self.c.get("/api/prescriptions/").json()]
        self.assertNotIn(self.rx.id, ids)
        ids = [r["id"] for r in self.c.get("/api/user/get_prescription").json()]
        self.assertNotIn(self.rx.id, ids)
        self.assertEqual(self.c.post("/api/prescriptions/batch", {"ids": [self.rx.id]}, format="json").json(), [])
        self.assertTrue(PrescriptionInfo.objects.filter(id=self.rx.id).exists())  # admin / default manager

    def test_archived_rows_do_not_count_toward_the_cap(self):
        for i in range(8):
            PrescriptionInfo.objects.create(customer=self.user, nickname=f"x{i}")
        # 9 rows incl. self.rx -> full; archive one used row -> room for a new one
        self.assertEqual(self.c.post("/api/prescriptions/", {"nickname": "n"}, format="json").status_code, 400)
        self.c.delete(f"/api/prescriptions/{self.rx.id}")
        self.assertEqual(PrescriptionInfo.objects.filter(customer=self.user).count(), 9)
        self.assertEqual(self.c.post("/api/prescriptions/", {"nickname": "n"}, format="json").status_code, 201)
        self.assertEqual(self.c.post("/api/user/add_prescription", {"nickname": "m"}, format="json").status_code, 400)
        live = PrescriptionInfo.objects.filter(customer=self.user, archived_at__isnull=True).count()
        self.assertEqual(live, MAX_SAVED_PRESCRIPTIONS)

    def test_archived_cannot_be_edited_deleted_again_or_attached_to_new_items(self):
        self.c.delete(f"/api/prescriptions/{self.rx.id}")
        self.assertEqual(self.c.patch(f"/api/prescriptions/{self.rx.id}", {"nickname": "z"}, format="json").status_code, 404)
        self.assertEqual(self.c.delete(f"/api/prescriptions/{self.rx.id}").status_code, 404)
        # still readable by id (the cart item that uses it)
        self.assertEqual(self.c.get(f"/api/prescriptions/{self.rx.id}").status_code, 200)
        from Order.serializer import _attachable_prescription
        from rest_framework.request import Request
        from django.test import RequestFactory
        req = RequestFactory().get("/")
        req.user = self.user
        req.COOKIES = {}
        req.session = self.client.session
        with self.assertRaises(PrescriptionInfo.DoesNotExist):
            _attachable_prescription(req, self.rx.id)

    def test_guest_archive_and_merge_skip_archived(self):
        g = _client()
        g.cookies["elw_guest"] = "G" * 43
        a = g.post("/api/prescriptions/", {"nickname": "ga"}, format="json").json()["id"]
        b = g.post("/api/prescriptions/", {"nickname": "gb"}, format="json").json()["id"]
        item = CompleteSet.objects.create(frame=self.frame, prescription_id=a)
        self.assertEqual(g.delete(f"/api/prescriptions/{a}").status_code, 204)
        self.assertEqual(PrescriptionInfo.objects.get(id=a).archived_at is not None, True)
        item.refresh_from_db()
        self.assertEqual(item.prescription_id, a)
        g.force_login(self.user)
        listed = [r["id"] for r in g.get("/api/prescriptions/").json()]
        self.assertIn(b, listed)
        self.assertNotIn(a, listed)
        self.assertIsNone(PrescriptionInfo.objects.get(id=a).customer)  # archived guest row not merged
