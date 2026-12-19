"""Signed-in checkout freezes an immutable, unowned address snapshot; guest
account conversion saves a SEPARATE address-book copy."""
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.contrib.auth import get_user_model

from General.models import Address
from Order.models import OrderInfo
from Order.paypal_testkit import CheckoutBase, pp_order
from Order.tests import _address_fields

User = get_user_model()


class AddressSnapshotTests(CheckoutBase):
    def saved_count(self):
        return Address.objects.filter(customer=self.user).count()

    def test_pending_order_gets_an_unowned_copy(self):
        before = self.saved_count()
        data = self.pending()
        order = self.order(data['order_id'])
        self.assertNotEqual(order.address_id, self.address.id)
        self.assertIsNone(order.address.customer_id)
        self.assertFalse(order.address.default_address)
        for field in ('full_name', 'phone', 'address', 'city', 'province_state',
                      'country', 'post_code', 'instruction'):
            self.assertEqual(getattr(order.address, field), getattr(self.address, field))
        self.assertEqual(self.saved_count(), before)

    def test_instruction_is_copied(self):
        Address.objects.filter(pk=self.address.pk).update(instruction='Leave at door')
        order = self.order(self.pending()['order_id'])
        self.assertEqual(order.address.instruction, 'Leave at door')

    def test_editing_or_deleting_the_saved_address_does_not_change_the_order(self):
        data = self.pending()
        order = self.order(data['order_id'])
        snapshot_id = order.address_id
        Address.objects.filter(pk=self.address.pk).update(country='Canada', city='Toronto')
        order.refresh_from_db()
        self.assertEqual(order.address.country, 'United States')
        self.assertEqual(order.address.city, 'Austin')
        self.address.delete()
        order.refresh_from_db()
        self.assertEqual(order.address_id, snapshot_id)
        self.assertEqual(order.address.city, 'Austin')
        self.assertEqual(order.total_amount, Decimal(data['total_amount']))

    def test_posted_new_address_saves_one_row_and_one_snapshot(self):
        before = self.saved_count()
        cs = self.make_set()
        fields = _address_fields(full_name='New Person', address='9 Elm St')
        body = {'complete_set_ids': [cs.id], 'address_data': fields,
                'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 2}
        res = self.client.post('/api/order/create_pending', body, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.saved_count(), before + 1)
        order = self.order(res.data['order_id'])
        self.assertIsNone(order.address.customer_id)
        self.assertEqual(order.address.full_name, 'New Person')

    def test_repeating_payment_does_not_duplicate_saved_rows(self):
        before = self.saved_count()
        cs = self.make_set()
        first = self.pending(cs)
        self.client.delete('/api/order/cancel_pending/%d' % first['order_id'])
        second = self.pending(cs)
        self.assertEqual(self.saved_count(), before)
        a1, a2 = (self.order(first['order_id']).address_id,
                  self.order(second['order_id']).address_id)
        self.assertNotEqual(a1, a2)           # separate historical snapshots

    def test_snapshots_never_become_default_or_touch_other_unowned_rows(self):
        guest_addr = Address.objects.create(customer=None, **_address_fields())
        self.assertFalse(guest_addr.default_address)
        self.pending()
        guest_addr.refresh_from_db()
        self.assertFalse(guest_addr.default_address)
        self.assertEqual(Address.objects.filter(customer=None, default_address=True).count(), 0)
        self.address.refresh_from_db()
        self.assertTrue(self.address.default_address)

    def test_failed_checkout_rolls_the_snapshot_back(self):
        cs = self.make_set()
        before = Address.objects.count()
        with mock.patch('Order.views._coupon_quote', return_value=(
                None, __import__('rest_framework.response', fromlist=['Response']).Response(
                    {'error': 'x'}, status=400))):
            res = self.client.post('/api/order/create_pending', {
                'complete_set_ids': [cs.id], 'address_id': self.address.id,
                'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 2},
                format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Address.objects.count(), before)

    def test_unsupported_country_rolls_back_too(self):
        Address.objects.filter(pk=self.address.pk).update(country='France')
        before = Address.objects.count()
        cs = self.make_set()
        res = self.client.post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 2},
            format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Address.objects.count(), before)

    def test_settlement_reuses_the_snapshot_for_v2_and_detaches_legacy(self):
        v2 = self.pending()
        before = self.order(v2['order_id']).address_id
        self.confirm(v2['order_id'], 'PP-V2-AAAA', pp_order(
            v2['total_amount'], v2['order_number'], pid='PP-V2-AAAA', status='COMPLETED'))
        self.assertEqual(self.order(v2['order_id']).address_id, before)
        # A legacy order that still points at the saved row is copied at payment.
        legacy = self.pending(version=None)
        OrderInfo.objects.filter(pk=legacy['order_id']).update(address=self.address)
        self.confirm(legacy['order_id'], 'PP-LEG-AAAA', pp_order(
            legacy['total_amount'], legacy['order_number'], pid='PP-LEG-AAAA',
            status='COMPLETED', capture_id='CAP-LEG'))
        order = self.order(legacy['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertNotEqual(order.address_id, self.address.id)
        self.assertIsNone(order.address.customer_id)

    def test_confirmation_email_shows_the_frozen_address(self):
        data = self.pending()
        Address.objects.filter(pk=self.address.pk).update(city='Elsewhere', address='1 Changed Rd')
        self.confirm(data['order_id'], 'PP-MAIL-AAAA', pp_order(
            data['total_amount'], data['order_number'], pid='PP-MAIL-AAAA', status='COMPLETED'))
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].alternatives[0][0] if mail.outbox[0].alternatives else mail.outbox[0].body
        self.assertIn('1 Main St', body)
        self.assertNotIn('1 Changed Rd', body)

    def test_snapshot_is_not_in_the_address_book_api(self):
        self.pending()
        res = self.client.get('/api/user/get_addresses')
        self.assertEqual(res.status_code, 200)
        rows = res.data if isinstance(res.data, list) else res.data.get('results', res.data)
        self.assertEqual(len(rows), 1)
        snapshot = OrderInfo.objects.filter(customer=self.user).first().address
        self.assertEqual(self.client.patch(
            '/api/user/update_address/%d' % snapshot.id, {'city': 'X'},
            format='json').status_code, 404)
        self.assertEqual(self.client.delete(
            '/api/user/delete_address/%d' % snapshot.id).status_code, 404)


class GuestAccountConversionTests(CheckoutBase):
    PASSWORD = 'Zx9!qwerty-pass'

    URL = '/api/user/create_from_guest'

    def convert(self, guest, order, email='guest@example.com'):
        return guest.post(self.URL, {
            'email': email, 'password': self.PASSWORD,
            'order_number': order['order_number']}, format='json')

    def test_account_gets_a_separate_copy_and_the_order_keeps_its_own(self):
        guest = self.guest_client()
        data = self.guest_pending(guest)
        order = self.order(data['order_id'])
        snapshot_id = order.address_id
        res = self.convert(guest, data)
        self.assertEqual(res.status_code, 201, getattr(res, 'data', res.content))
        user = User.objects.get(username='guest@example.com')
        order.refresh_from_db()
        self.assertEqual(order.customer_id, user.pk)
        self.assertEqual(order.address_id, snapshot_id)
        self.assertIsNone(order.address.customer_id)          # stays unowned
        saved = Address.objects.filter(customer=user)
        self.assertEqual(saved.count(), 1)
        self.assertNotEqual(saved.first().pk, snapshot_id)
        self.assertEqual(saved.first().address, order.address.address)
        self.assertTrue(saved.first().default_address)

    def test_editing_the_saved_copy_does_not_change_the_order(self):
        guest = self.guest_client()
        data = self.guest_pending(guest)
        self.convert(guest, data)
        user = User.objects.get(username='guest@example.com')
        Address.objects.filter(customer=user).update(city='Moved', address='2 New St')
        order = self.order(data['order_id'])
        self.assertEqual(order.address.city, 'Austin')
        Address.objects.filter(customer=user).delete()
        order.refresh_from_db()
        self.assertEqual(order.address.city, 'Austin')
