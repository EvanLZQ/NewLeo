"""P1-3: a prescription on a placed order is never edited in place."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order.test_audit_fixes import FETCH, paypal_order
from Order.tests import _address_fields, _frame
from Prescription.models import PrescriptionInfo, PrescriptionPrism
from Prescription.testing import rx_via_api

User = get_user_model()
RX = dict(sphere_r="-2.00", sphere_l="-2.25", cylinder_r="-0.50", cylinder_l="0",
          axis_r="90", pd_r="31.5", pd_l="31.5", nickname="Mine")


class CopyOnWriteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='rx@example.com', password='test-pass-123')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.client.force_login(self.user)
        self.address = Address.objects.create(customer=self.user, **_address_fields())
        self.rx = rx_via_api(self.client, **RX)
        PrescriptionPrism.objects.create(prescription=self.rx, horizontal_value_r=Decimal('1.00'),
                                         horizontal_direction_r='In')
        self.n = 0

    def item(self, rx=None):
        self.n += 1
        cs = CompleteSet.objects.create(frame=_frame('RXCOW-%d' % self.n, Decimal('80.10')),
                                        prescription=rx or self.rx)
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def pending(self, cs):
        return self.client.post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping', 'country': 'United States'}, format='json')

    def pay(self, res):
        with mock.patch(FETCH, return_value=paypal_order(
                res.data['total_amount'], custom_id=res.data['order_number'])):
            return self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-RX-1'}, format='json')

    def patch(self, rx, **body):
        return self.client.patch('/api/prescriptions/%d' % rx.id, body, format='json')

    def test_unplaced_prescription_is_still_edited_in_place(self):
        cart_item = self.item()
        out = self.patch(self.rx, sphere_r='-3.00')
        self.assertEqual(out.status_code, 200, out.data)
        self.assertEqual(out.data['id'], self.rx.id)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.sphere_r, Decimal('-3.00'))
        self.assertIsNone(self.rx.archived_at)
        self.assertEqual(CompleteSet.objects.get(pk=cart_item.pk).prescription_id, self.rx.id)

    def test_prescription_on_a_paid_order_is_copied_not_changed(self):
        placed = self.item()
        paid = self.pay(self.pending(placed))
        self.assertEqual(paid.status_code, 200, paid.data)
        cart_item = self.item()          # a later cart item using the same Rx

        out = self.patch(self.rx, sphere_r='-9.00', nickname='Updated')
        self.assertEqual(out.status_code, 200, out.data)
        self.assertNotEqual(out.data['id'], self.rx.id)             # a new row
        self.assertEqual(Decimal(out.data['sphere_r']), Decimal('-9.00'))
        self.assertEqual(out.data['nickname'], 'Updated')
        self.assertEqual(Decimal(out.data['sphere_l']), Decimal('-2.25'))   # untouched fields carried over
        self.assertEqual(len(out.data['prism']), 1)                         # prism copied

        self.rx.refresh_from_db()
        self.assertEqual(self.rx.sphere_r, Decimal('-2.00'))        # original untouched
        self.assertEqual(self.rx.nickname, 'Mine')
        self.assertIsNotNone(self.rx.archived_at)                   # hidden, kept for the order
        self.assertEqual(CompleteSet.objects.get(pk=placed.pk).prescription_id, self.rx.id)
        self.assertEqual(CompleteSet.objects.get(pk=cart_item.pk).prescription_id, out.data['id'])

        # The customer's list shows the edited one once, so the 9-cap is unaffected.
        listed = self.client.get('/api/prescriptions/').data
        self.assertEqual([r['id'] for r in listed], [out.data['id']])

    def test_a_second_edit_after_the_copy_is_in_place_on_the_new_row(self):
        self.pay(self.pending(self.item()))
        first = self.patch(self.rx, sphere_r='-9.00').data
        second = self.client.patch('/api/prescriptions/%d' % first['id'], {'sphere_r': '-8.00'},
                                   format='json')
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data['id'], first['id'])
        self.assertEqual(PrescriptionInfo.objects.filter(customer=self.user).count(), 2)

    def test_the_archived_original_cannot_be_edited_again(self):
        self.pay(self.pending(self.item()))
        self.patch(self.rx, sphere_r='-9.00')
        self.assertEqual(self.patch(self.rx, sphere_r='-1.00').status_code, 404)

    def test_invalid_edit_creates_no_copy(self):
        self.pay(self.pending(self.item()))
        before = PrescriptionInfo.objects.count()
        self.assertEqual(self.patch(self.rx, sphere_r='not-a-number').status_code, 400)
        self.assertEqual(PrescriptionInfo.objects.count(), before)
        self.rx.refresh_from_db()
        self.assertIsNone(self.rx.archived_at)

    def test_prescription_on_an_abandoned_pending_checkout_ends_that_checkout(self):
        cs = self.item()
        res = self.pending(cs)
        out = self.patch(self.rx, sphere_r='-3.00')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.data['id'], self.rx.id)                # not placed: in place
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).order_status, 'CANCELED')

    def test_edit_is_refused_while_a_payment_may_be_in_flight(self):
        cs = self.item()
        res = self.pending(cs)
        self.client.post('/api/order/attach_paypal_order', {
            'order_id': res.data['order_id'], 'paypal_order_id': 'PP-RX-1'}, format='json')
        with mock.patch(FETCH, return_value={'status': 'COMPLETED'}):
            out = self.patch(self.rx, sphere_r='-3.00')
        self.assertEqual(out.status_code, 409)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.sphere_r, Decimal('-2.00'))

    def test_guest_prescription_on_a_guest_order_is_copied_too(self):
        guest = APIClient()
        guest.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        rx = rx_via_api(guest, **RX)
        frame = _frame('RXCOW-GUEST', Decimal('80.10'))
        cs = guest.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00', 'prescription': {'id': rx.id}},
            format='json').data['id']
        guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')
        res = guest.post('/api/order/create_pending_guest', {
            'complete_set_ids': [cs], 'email': 'g@example.com', 'address_data': _address_fields(),
            'shipping_method': 'Priority Shipping', 'country': 'United States'}, format='json')
        with mock.patch(FETCH, return_value=paypal_order(
                res.data['total_amount'], custom_id=res.data['order_number'])):
            done = guest.post('/api/order/confirm_payment_guest', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-RX-G'}, format='json')
        self.assertEqual(done.status_code, 200, done.content)
        out = guest.patch('/api/prescriptions/%d' % rx.id, {'sphere_r': '-9.00'}, format='json')
        self.assertEqual(out.status_code, 200, out.content)
        self.assertNotEqual(out.data['id'], rx.id)
        rx.refresh_from_db()
        self.assertEqual(rx.sphere_r, Decimal('-2.00'))
        clone = PrescriptionInfo.objects.get(pk=out.data['id'])
        self.assertEqual(clone.guest_token, rx.guest_token)          # same owner
