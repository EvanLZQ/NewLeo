"""#5: offline / sold-out frames cannot be added; #C18 shares the predicate."""
import logging
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Customer.models import ShoppingCart
from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order.test_add_idempotency import GUEST, client, key, payload
from Order.tests import _address_fields
from Product.models import ProductInfo, ProductInstance
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'


def sell_state(sku, **fields):
    ProductInstance.objects.filter(sku=sku).update(**fields)


class CreateTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('FA-OK')
        make_frame('FA-OFF', online=False)
        make_frame('FA-ZERO', stock=0)

    def test_offline_409_nothing_written(self):
        res = client().post(CREATE, payload('FA-OFF'), format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertEqual(res.data['reason'], 'offline')
        self.assertEqual(res.data['sku'], 'FA-OFF')
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_zero_stock_409(self):
        res = client().post(CREATE, payload('FA-ZERO'), format='json')
        self.assertEqual((res.status_code, res.data['reason']), (409, 'out_of_stock'))

    @override_settings(FRAME_STOCK_ENFORCED=False)
    def test_stock_switch_off_allows_zero_stock_but_not_offline(self):
        self.assertEqual(client().post(CREATE, payload('FA-ZERO'), format='json').status_code, 201)
        self.assertEqual(client().post(CREATE, payload('FA-OFF'), format='json').status_code, 409)

    def test_normal_frame_201(self):
        self.assertEqual(client().post(CREATE, payload('FA-OK'), format='json').status_code, 201)

    def test_replay_is_not_refused_when_frame_went_offline(self):
        c, k = client(), key()
        first = c.post(CREATE, payload('FA-OK', idempotency_key=k), format='json')
        sell_state('FA-OK', online=False)
        again = c.post(CREATE, payload('FA-OK', idempotency_key=k), format='json')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data['id'], first.data['id'])

    def test_keyed_new_create_with_blocked_frame_409(self):
        res = client().post(CREATE, payload('FA-OFF', idempotency_key=key()), format='json')
        self.assertEqual(res.status_code, 409)

    def test_edit_without_frame_change_is_fine_even_if_frame_went_offline(self):
        c = client()
        pair = c.post(CREATE, payload('FA-OK'), format='json')
        sell_state('FA-OK', online=False)
        res = c.patch(f'/api/order/updatecompleteset/{pair.data["id"]}',
                      {'sub_color': 'Red', 'frame': {'sku': 'FA-OK'}}, format='json')
        self.assertEqual(res.status_code, 200, res.content)

    def test_frame_change_to_blocked_frame_409(self):
        c = client()
        pair = c.post(CREATE, payload('FA-OK'), format='json')
        res = c.patch(f'/api/order/updatecompleteset/{pair.data["id"]}',
                      {'frame': {'sku': 'FA-OFF'}}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(CompleteSet.objects.get().frame.sku, 'FA-OK')


class CartAddTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('FA-OK')
        make_frame('FA-B')
        self.user = User.objects.create_user(
            username='fa@example.com', email='fa@example.com', password='Test-Pass-9182!')
        self.user.refresh_from_db()
        self.c = client()
        self.c.force_login(self.user)
        self.cart = self.user.shopping_cart

    def _pair(self, sku='FA-OK'):
        return self.c.post(CREATE, payload(sku), format='json').data['id']

    def _add(self, *ids):
        return self.c.patch(f'/api/user/update_shopping_cart/{self.cart.id}',
                            {'add_set_ids': list(ids)}, format='json')

    def test_account_add_refuses_blocked_new_pair(self):
        pid = self._pair()
        sell_state('FA-OK', stock=0)
        res = self._add(pid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertEqual(res.data['items'], [{'id': pid, 'sku': 'FA-OK', 'reason': 'out_of_stock'}])
        self.assertEqual(self.cart.eyeglasses_set.count(), 0)

    def test_pair_already_in_cart_is_not_rechecked_and_other_removals_work(self):
        a, b = self._pair(), self._pair('FA-B')
        self.assertEqual(self._add(a, b).status_code, 200)
        sell_state('FA-OK', online=False)
        self.assertEqual(self._add(a).status_code, 200)         # no-op re-add
        res = self.c.patch(f'/api/user/update_shopping_cart/{self.cart.id}',
                           {'remove_set_ids': [b]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(list(self.cart.eyeglasses_set.values_list('id', flat=True)), [a])
        self.assertEqual(
            [i['frame']['unavailable_reason'] for i in res.data['eyeglasses_set']], ['offline'])

    def test_legacy_overwrite_skips_new_blocked_ids_keeps_existing(self):
        a, b = self._pair(), self._pair('FA-B')
        self._add(a)
        sell_state('FA-B', online=False)
        res = self.c.patch(f'/api/user/update_shopping_cart/{self.cart.id}',
                           {'eyeglasses_set': [{'id': a}, {'id': b}]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(list(self.cart.eyeglasses_set.values_list('id', flat=True)), [a])

    def test_guest_cart_add_refuses_then_allows_when_back(self):
        g = client()
        pid = g.post(CREATE, payload('FA-OK'), format='json').data['id']
        sell_state('FA-OK', online=False)
        res = g.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        sell_state('FA-OK', online=True)
        res = g.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        self.assertEqual(res.status_code, 200)
        sell_state('FA-OK', online=False)
        again = g.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        self.assertEqual(again.status_code, 200)   # already in the cart


class PendingOrderTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('FA-OK')
        make_frame('FA-B')
        self.user = User.objects.create_user(
            username='po@example.com', email='po@example.com', password='Test-Pass-9182!')
        self.user.refresh_from_db()
        self.c = client()
        self.c.force_login(self.user)
        self.addr = Address.objects.create(customer=self.user, **_address_fields())

    def _body(self, ids):
        return {'complete_set_ids': ids, 'address_id': self.addr.id,
                'shipping_method': 'Priority Shipping', 'country': 'United States', 'email': ''}

    def _pair(self, sku):
        pid = self.c.post(CREATE, payload(sku), format='json').data['id']
        self.user.shopping_cart.eyeglasses_set.add(pid)
        return pid

    def test_account_checkout_refused_and_previous_pending_order_survives(self):
        a, b = self._pair('FA-OK'), self._pair('FA-B')
        first = self.c.post('/api/order/create_pending', {**self._body([a]), 'paypal_checkout_version': 2}, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        sell_state('FA-B', stock=0)
        res = self.c.post('/api/order/create_pending', {**self._body([b]), 'paypal_checkout_version': 2}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertEqual(res.data['items'][0]['id'], b)
        prev = OrderInfo.objects.get(pk=first.data['order_id'])
        self.assertNotEqual(prev.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=a).order_id, prev.pk)
        self.assertEqual(OrderInfo.objects.count(), 1)

    def test_guest_checkout_refused_and_previous_pending_order_survives(self):
        g = client()
        a = g.post(CREATE, payload('FA-OK'), format='json').data['id']
        b = g.post(CREATE, payload('FA-B'), format='json').data['id']
        for pid in (a, b):
            g.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        body = {'email': 'g@example.com', 'address_data': _address_fields(),
                'shipping_method': 'Priority Shipping', 'country': 'United States',
                'paypal_checkout_version': 2}
        first = g.post('/api/order/create_pending_guest', dict(body, complete_set_ids=[a]), format='json')
        self.assertEqual(first.status_code, 201, first.content)
        sell_state('FA-B', online=False)
        res = g.post('/api/order/create_pending_guest', dict(body, complete_set_ids=[b]), format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        prev = OrderInfo.objects.get(pk=first.data['order_id'])
        self.assertNotEqual(prev.order_status, 'CANCELED')
        self.assertEqual(OrderInfo.objects.count(), 1)

    def test_payment_confirmation_is_not_blocked_but_logged(self):
        from Order import views
        a = self._pair('FA-OK')
        order_id = self.c.post('/api/order/create_pending', {**self._body([a]), 'paypal_checkout_version': 2}, format='json').data['order_id']
        sell_state('FA-OK', online=False)
        with self.assertLogs('elw.errors', level='ERROR') as logs:
            views._log_blocked_frames_after_payment(OrderInfo.objects.get(pk=order_id))
        self.assertIn('FA-OK', logs.output[0])


class BogoBlockedTests(TestCase):
    """#C18: a pair that cannot be bought takes no part in BOGO."""

    def setUp(self):
        from Order.test_bogo import _bogo_promo
        promo = _bogo_promo()
        self.a = make_frame('C18-A', price='100.00')
        self.b = make_frame('C18-B', price='60.00')
        self.c3 = make_frame('C18-C', price='80.00')
        for f in (self.a, self.b, self.c3):
            promo.productInstance.add(f)
        self.cs = {f.sku: CompleteSet.objects.create(frame=f) for f in (self.a, self.b, self.c3)}
        self.cart = ShoppingCart.objects.create()
        self.cart.eyeglasses_set.add(self.cs['C18-A'], self.cs['C18-B'])

    def _data(self, unavailable_lens=()):
        from Customer.serializer import ShoppingCartSerializer
        from lens_workflow.pricing import LensNotOffered
        from Order.service.order_service import OrderService
        real = OrderService.calculate_complete_set_sub_total

        def fake(cs):
            if cs.id in unavailable_lens:
                raise LensNotOffered('gone')
            return real(cs)
        with mock.patch.object(OrderService, 'calculate_complete_set_sub_total', side_effect=fake):
            return ShoppingCartSerializer(self.cart).data

    def test_both_available_pair_up(self):
        d = self._data()
        self.assertEqual(d['bogo_discount'], '60.00')
        self.assertEqual(d['bogo_free_item_ids'], [self.cs['C18-B'].id])

    def test_lens_unavailable_pair_is_not_counted(self):
        d = self._data({self.cs['C18-B'].id})
        self.assertEqual(d['bogo_discount'], '0.00')
        self.assertEqual(d['bogo_free_item_ids'], [])

    def test_offline_frame_pair_is_not_counted(self):
        sell_state('C18-B', online=False)
        d = self._data()
        self.assertEqual(d['bogo_discount'], '0.00')

    def test_zero_stock_frame_pair_is_not_counted(self):
        sell_state('C18-B', stock=0)
        self.assertEqual(self._data()['bogo_discount'], '0.00')

    def test_third_available_frame_pairs_with_the_first(self):
        self.cart.eyeglasses_set.add(self.cs['C18-C'])
        d = self._data({self.cs['C18-B'].id})
        self.assertEqual(d['bogo_discount'], '80.00')
        self.assertEqual(d['bogo_free_item_ids'], [self.cs['C18-C'].id])

    def test_validate_coupon_preview_excludes_blocked_pair(self):
        from General.models import Coupon
        Coupon.objects.create(code='FLAT10', online=True, order_discount_type='Amount',
                              order_discount_amount=Decimal('10'))
        user = User.objects.create_user(username='c18@example.com', email='c18@example.com', password='Test-Pass-9182!')
        c = client()
        c.force_login(user)
        ids = [self.cs['C18-A'].id, self.cs['C18-B'].id]
        user.refresh_from_db()
        user.shopping_cart.eyeglasses_set.add(*ids)
        ok = c.post('/api/order/validate_coupon', {'code': 'FLAT10', 'complete_set_ids': ids}, format='json')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data['bogo_discount'], '60.00')
        sell_state('C18-B', online=False)
        res = c.post('/api/order/validate_coupon', {'code': 'FLAT10', 'complete_set_ids': ids}, format='json')
        self.assertEqual(res.data['bogo_discount'], '0.00')
        self.assertEqual(res.data['bogo_free_item_ids'], [])

    def test_c18_mixed_category_promoted_sunglasses_cannot_replace_unavailable_optical(self):
        from Order.test_bogo import _bogo_promo
        from Product.models import ProductInfo
        sun = make_frame('C18-SUN', price='100.00')
        ProductInfo.objects.filter(pk=sun.product_id).update(category=ProductInfo.CATEGORY_SUNGLASSES)
        sun.refresh_from_db()
        _bogo_promo().productInstance.add(sun)
        sun_cs = CompleteSet.objects.create(frame=sun)
        self.cart.eyeglasses_set.add(sun_cs)

        # Optical A (100) + unavailable optical B (60) + promoted sunglasses (100) → 0.00 / []
        d = self._data({self.cs['C18-B'].id})
        self.assertEqual(d['bogo_discount'], '0.00')
        self.assertEqual(d['bogo_free_item_ids'], [])
        # Serialized frame exposes category and strips BOGO promo on sunglasses
        sun_row = next(r for r in d['eyeglasses_set'] if r['id'] == sun_cs.id)
        self.assertEqual(sun_row['frame']['category'], 'sunglasses')
        self.assertEqual(sun_row['frame']['productPromotion'], [])
