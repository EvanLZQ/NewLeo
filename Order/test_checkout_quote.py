"""C14: the coupon / BOGO preview uses the same fresh quote as order creation.
C03: order creation honours the explicit list of pairs it is given.

``stale`` below means the stored ``CompleteSet.sub_total`` no longer equals
the live price (the frame price changed after the pair was added), exactly the
state in which the cart page already shows the new price.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import Address, Coupon
from Order.models import CompleteSet, OrderInfo
from Order.test_bogo import _address_fields, _bogo_promo, _frame
from Product.models import ProductInstance

User = get_user_model()


class _Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='quote@example.com', password='pw')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.client.force_login(self.user)
        self.address = Address.objects.create(
            customer=self.user,
            **_address_fields(country='Canada', province_state='Ontario (ON)',
                              city='Toronto', post_code='M5V 2T6'))
        self.n = 0

    def item(self, price, bogo=False):
        self.n += 1
        frame = _frame('QT-%s-%d' % (self.id()[-12:], self.n), Decimal(price))
        if bogo:
            _bogo_promo().productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame)
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def reprice(self, cs, price):
        """The live price changes; the stored sub_total column is left stale."""
        ProductInstance.objects.filter(pk=cs.frame_id).update(price=Decimal(price))

    def preview(self, ids, code, **extra):
        body = {'code': code, 'complete_set_ids': ids,
                'country': 'Canada', 'shipping_method': 'Priority Shipping'}
        body.update(extra)
        return self.client.post('/api/order/validate_coupon', body, format='json')

    def create(self, ids, code=None):
        return self.client.post('/api/order/create_pending', {
            'complete_set_ids': ids, 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping', 'country': 'Canada',
            'coupon_code': code}, format='json')


class PreviewUsesFreshQuoteTests(_Base):
    def test_percentage_preview_equals_the_order_after_a_price_change(self):
        # order-level 10% (reads the pair's sub_total, not just the frame price)
        Coupon.objects.create(code='PCT10', online=True,
                              order_discount_type='Percentage', order_discount_amount=Decimal('10'))
        cs = self.item('50.00')
        self.reprice(cs, '100.00')
        stored = CompleteSet.objects.get(pk=cs.pk).sub_total
        self.assertEqual(stored, Decimal('50.00'))           # stale column
        prev = self.preview([cs.id], 'PCT10')
        self.assertEqual(prev.status_code, 200, prev.data)
        self.assertEqual(prev.data['discount_amount'], '10.00')   # 10% of live 100, not of 50
        order = self.create([cs.id], 'PCT10')
        self.assertEqual(order.status_code, 201, order.data)
        self.assertEqual(order.data['sub_total'], '90.00')
        self.assertEqual(order.data['discount_amount'], '10.00')

    def test_preview_does_not_write_the_stored_price(self):
        Coupon.objects.create(code='PCT10', online=True,
                              order_discount_type='Percentage', order_discount_amount=Decimal('10'))
        cs = self.item('50.00')
        self.reprice(cs, '100.00')
        self.preview([cs.id], 'PCT10')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).sub_total, Decimal('50.00'))

    def test_minimum_is_judged_on_the_live_price(self):
        Coupon.objects.create(code='MIN80', online=True, min_order_amount=Decimal('80'),
                              order_discount_type='Amount', order_discount_amount=Decimal('5'))
        cs = self.item('50.00')
        self.reprice(cs, '100.00')            # now reaches the minimum
        prev = self.preview([cs.id], 'MIN80')
        self.assertEqual(prev.status_code, 200, prev.data)
        self.assertEqual(self.create([cs.id], 'MIN80').status_code, 201)

    def test_minimum_not_met_on_the_live_price_is_refused_by_both(self):
        Coupon.objects.create(code='MIN80', online=True, min_order_amount=Decimal('80'),
                              order_discount_type='Amount', order_discount_amount=Decimal('5'))
        cs = self.item('100.00')
        self.reprice(cs, '50.00')             # stored 100 would have passed
        prev = self.preview([cs.id], 'MIN80')
        self.assertEqual(prev.status_code, 400)
        self.assertEqual(prev.data['code'], 'coupon_min_order')
        made = self.create([cs.id], 'MIN80')
        self.assertEqual(made.status_code, 400)
        self.assertEqual(made.data['code'], 'coupon_min_order')

    def test_bogo_or_coupon_choice_matches_the_order(self):
        # Order-level 50% coupon vs BOGO. Stored prices: coupon saves 0.5*(100+20)=60,
        # BOGO frees the 20 frame -> coupon would win. Live prices: B is 60, so the
        # coupon saves 0.5*(100+60)=80 and BOGO frees 60 -> coupon still wins;
        # make the coupon smaller so the decision flips with the live price.
        Coupon.objects.create(code='HALF', online=True, max_discount_amount=Decimal('40'),
                              order_discount_type='Percentage', order_discount_amount=Decimal('50'))
        a = self.item('100.00', bogo=True)
        b = self.item('20.00', bogo=True)
        self.reprice(b, '60.00')              # live: BOGO frees 60 (> coupon cap 40)
        prev = self.preview([a.id, b.id], 'HALF')
        order = self.create([a.id, b.id], 'HALF')
        self.assertEqual(order.status_code, 201, order.data)
        self.assertEqual(prev.data['bogo_discount'], order.data['bogo_discount'])
        self.assertEqual(prev.data['bogo_free_item_ids'], order.data['bogo_free_item_ids'])
        self.assertEqual(prev.data['applied_discount'], order.data['applied_discount'])
        self.assertEqual(order.data['applied_discount'], 'bogo')

    def test_capped_discount_and_totals_match_the_order(self):
        # 50% off, capped at 30. Stored 40 -> 20 saved; live 95 -> 30 (cap).
        Coupon.objects.create(code='HALFCAP', online=True, max_discount_amount=Decimal('30'),
                              order_discount_type='Percentage', order_discount_amount=Decimal('50'))
        cs = self.item('40.00')
        self.reprice(cs, '95.00')
        prev = self.preview([cs.id], 'HALFCAP')
        order = self.create([cs.id], 'HALFCAP')
        self.assertEqual(prev.data['discount_amount'], '30.00')
        self.assertEqual(order.data['sub_total'], '65.00')
        self.assertEqual(order.data['discount_amount'], prev.data['discount_amount'])

    def test_pair_that_can_no_longer_be_made_is_a_400_in_preview_too(self):
        from unittest import mock
        from lens_workflow.pricing import LensNotOffered
        Coupon.objects.create(code='FLAT5', online=True,
                              order_discount_type='Amount', order_discount_amount=Decimal('5'))
        cs = self.item('40.00')
        with mock.patch('Order.service.order_service.OrderService.calculate_complete_set_sub_total',
                        side_effect=LensNotOffered('not offered')):
            prev = self.preview([cs.id], 'FLAT5')
        self.assertEqual(prev.status_code, 400)
        self.assertNotIn('code', prev.data)


class GuestPreviewMatchesOrderTests(TestCase):
    def test_guest_preview_and_order_agree_after_a_price_change(self):
        client = APIClient()
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        Coupon.objects.create(code='PCT10', online=True,
                              order_discount_type='Percentage', order_discount_amount=Decimal('10'))
        frame = _frame('QT-GUEST-1', Decimal('50.00'))
        made = client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        cs_id = made.data['id']
        client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs_id}, format='json')
        ProductInstance.objects.filter(pk=frame.pk).update(price=Decimal('100.00'))
        prev = client.post('/api/order/validate_coupon', {
            'code': 'PCT10', 'complete_set_ids': [cs_id], 'country': 'Canada',
            'shipping_method': 'Priority Shipping'}, format='json')
        self.assertEqual(prev.data['discount_amount'], '10.00')
        order = client.post('/api/order/create_pending_guest', {
            'complete_set_ids': [cs_id], 'email': 'g@example.com',
            'address_data': _address_fields(country='Canada', province_state='Ontario (ON)',
                                            city='Toronto', post_code='M5V 2T6'),
            'shipping_method': 'Priority Shipping', 'country': 'Canada',
            'coupon_code': 'PCT10'}, format='json')
        self.assertEqual(order.status_code, 201, order.content)
        self.assertEqual(order.data['sub_total'], '90.00')
        self.assertEqual(order.data['discount_amount'], '10.00')


class ExplicitListIsHonouredTests(_Base):
    """C03: the pairs posted are the pairs charged; a pair held by an earlier
    unpaid order that is not in the list is left alone."""

    def test_held_pair_not_in_the_list_is_not_touched_or_charged(self):
        a = self.item('60.00')
        first = self.create([a.id])
        self.assertEqual(first.status_code, 201)
        b = self.item('30.00')
        second = self.create([b.id])
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data['sub_total'], '30.00')
        held = OrderInfo.objects.get(pk=first.data['order_id'])
        self.assertEqual((held.payment_status, held.order_status), ('UNPAID', 'PROCESSING'))
        self.assertEqual(CompleteSet.objects.get(pk=a.pk).order_id, held.pk)
        self.assertEqual(CompleteSet.objects.get(pk=b.pk).order_id, second.data['order_id'])

    def test_release_returns_the_held_pair_to_the_cart_as_an_open_pair(self):
        a = self.item('60.00')
        first = self.create([a.id])
        out = self.client.delete('/api/order/cancel_pending/%d' % first.data['order_id'])
        self.assertEqual(out.status_code, 204)
        self.assertIsNone(CompleteSet.objects.get(pk=a.pk).order_id)

    def test_release_is_refused_when_payment_may_have_started(self):
        a = self.item('60.00')
        first = self.create([a.id])
        from unittest import mock
        att = self.client.post('/api/order/attach_paypal_order', {
            'order_id': first.data['order_id'], 'paypal_order_id': 'PP-HELD-1'}, format='json')
        self.assertEqual(att.status_code, 200, att.data)
        with mock.patch('Order.payments._fetch_paypal_order', return_value={'status': 'COMPLETED'}):
            out = self.client.delete('/api/order/cancel_pending/%d' % first.data['order_id'])
        self.assertEqual(out.status_code, 409)
        self.assertEqual(CompleteSet.objects.get(pk=a.pk).order_id, first.data['order_id'])
