"""Round-5 review fixes: ownership of pairs entering an account cart, locked
claims, legacy PATCH, guest-cart add by a signed-in caller, one coupon basket,
saved-for-later frames, and the BOGO fields priced once."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.test import TestCase

from Customer.models import ShoppingCart
from Order.models import CompleteSet
from Order.ownership import attach_for_account
from Order.test_add_idempotency import client, payload
from Product.models import ProductInstance
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'


def make_user(name):
    u = User.objects.create_user(username=f'{name}@example.com', email=f'{name}@example.com',
                                 password='Test-Pass-9182!')
    u.refresh_from_db()
    return u


class OwnershipTests(TestCase):
    def setUp(self):
        cache.clear()
        self.frame = make_frame('RF-1')
        self.a = make_user('rfa')
        self.b = make_user('rfb')

    def test_merge_leaves_another_accounts_pair_out_of_the_cart(self):
        theirs = CompleteSet.objects.create(frame=self.frame, created_by=self.b)
        guests = CompleteSet.objects.create(frame=self.frame, guest_token='tok')
        guest_cart = ShoppingCart.objects.create()
        guest_cart.eyeglasses_set.add(theirs, guests)
        self.a.shopping_cart.merge_with(guest_cart)
        self.assertEqual(set(self.a.shopping_cart.eyeglasses_set.values_list('id', flat=True)), {guests.id})
        # what moved is gone from the guest cart; the refused pair is left in it
        self.assertEqual(list(guest_cart.eyeglasses_set.values_list('id', flat=True)), [theirs.id])
        c = client(None)
        c.force_login(self.a)
        self.assertEqual(c.get(f'/api/order/completeset/{theirs.id}').status_code, 404)
        self.assertEqual(c.patch(f'/api/order/updatecompleteset/{theirs.id}', {'sub_color': 'x'},
                                 format='json').status_code, 404)

    def test_pair_on_another_accounts_order_is_not_merged(self):
        from Order.models import OrderInfo
        order = OrderInfo.objects.create(customer=self.b, refound_amount=0)
        old = CompleteSet.objects.create(frame=self.frame, order=order)  # created_by NULL, legacy row
        guest_cart = ShoppingCart.objects.create()
        guest_cart.eyeglasses_set.add(old)
        self.a.shopping_cart.merge_with(guest_cart)
        self.assertEqual(self.a.shopping_cart.eyeglasses_set.count(), 0)

    def test_self_merge_keeps_the_pairs(self):
        mine = CompleteSet.objects.create(frame=self.frame, created_by=self.a)
        cart = self.a.shopping_cart
        cart.eyeglasses_set.add(mine)
        cart.merge_with(cart)
        self.assertEqual(list(cart.eyeglasses_set.values_list('id', flat=True)), [mine.id])

    def test_second_account_cannot_attach_a_pair_the_first_just_claimed(self):
        pair = CompleteSet.objects.create(frame=self.frame, guest_token='tok')
        with transaction.atomic():
            self.assertEqual(attach_for_account(self.a, [pair.id]), [pair.id])
        with transaction.atomic():
            self.assertEqual(attach_for_account(self.b, [pair.id]), [])
        pair.refresh_from_db()
        self.assertEqual(pair.created_by, self.a)

    def test_legacy_whole_cart_patch_claims_a_guest_pair(self):
        c = client()
        pid = c.post(CREATE, payload('RF-1'), format='json').data['id']
        c.force_login(self.a)
        res = c.patch(f'/api/user/update_shopping_cart/{self.a.shopping_cart.id}',
                      {'eyeglasses_set': [{'id': pid}]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        row = CompleteSet.objects.get(pk=pid)
        self.assertEqual((row.created_by, row.guest_token), (self.a, ''))
        self.assertEqual(client().get(f'/api/order/completeset/{pid}').status_code, 404)

    def test_account_pair_in_a_guest_cart_never_reaches_another_account(self):
        # A's tab had not noticed it was signed in and put A's pair in the guest cart.
        c = client()
        c.force_login(self.a)
        pid = c.post(CREATE, payload('RF-1'), format='json').data['id']  # created_by=a
        res = c.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        self.assertEqual([i['id'] for i in res.data['eyeglasses_set']], [pid])
        guest_cart = ShoppingCart.objects.get(eyeglasses_set=pid)
        self.b.shopping_cart.merge_with(guest_cart)
        self.assertEqual(self.b.shopping_cart.eyeglasses_set.count(), 0)
        # the refused pair stays in the guest cart (not dropped), for its owner
        self.assertEqual(list(guest_cart.eyeglasses_set.values_list('id', flat=True)), [pid])
        self.a.shopping_cart.merge_with(ShoppingCart.objects.get(pk=guest_cart.pk))
        self.assertEqual([p.id for p in self.a.shopping_cart.eyeglasses_set.all()], [pid])

    def test_guest_can_still_add_their_own_pair(self):
        c = client()
        pid = c.post(CREATE, payload('RF-1'), format='json').data['id']
        res = c.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        self.assertEqual([i['id'] for i in res.data['eyeglasses_set']], [pid])


class SavedForLaterTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('RF-S')
        self.u = make_user('rfs')

    def test_blocked_saved_pair_cannot_move_back_to_the_cart(self):
        c = client(None)
        c.force_login(self.u)
        pid = c.post(CREATE, payload('RF-S', saved_for_later=True), format='json').data['id']
        ProductInstance.objects.filter(sku='RF-S').update(online=False)
        res = c.patch(f'/api/order/updatecompleteset/{pid}', {'saved_for_later': False}, format='json')
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertTrue(CompleteSet.objects.get(pk=pid).saved_for_later)
        # staying saved, or coming back once the frame is back, is fine
        self.assertEqual(c.patch(f'/api/order/updatecompleteset/{pid}', {'saved_for_later': True},
                                 format='json').status_code, 200)
        ProductInstance.objects.filter(sku='RF-S').update(online=True)
        self.assertEqual(c.patch(f'/api/order/updatecompleteset/{pid}', {'saved_for_later': False},
                                 format='json').status_code, 200)


class CouponBasketTests(TestCase):
    def setUp(self):
        cache.clear()
        from General.models import Coupon
        make_frame('RF-C1')
        make_frame('RF-C2')
        Coupon.objects.create(code='FLAT10', online=True, order_discount_type='Amount',
                              order_discount_amount=Decimal('10'))
        self.u = make_user('rfc')
        self.c = client(None)
        self.c.force_login(self.u)
        self.ids = [self.c.post(CREATE, payload(sku), format='json').data['id'] for sku in ('RF-C1', 'RF-C2')]
        self.u.refresh_from_db()
        self.u.shopping_cart.eyeglasses_set.add(*self.ids)

    def test_preview_describes_only_the_pairs_that_can_be_bought(self):
        ProductInstance.objects.filter(sku='RF-C2').update(online=False)
        # The coupon decision (item + shipping saving, incl. the preview of the
        # item discount) now lives in _total_coupon_saving, reached through the
        # shared _coupon_quote; both it and the minimum see the same basket.
        with mock.patch('Order.views._total_coupon_saving',
                        return_value=(Decimal('1'), Decimal('1'))) as tot, \
                mock.patch('Order.views._coupon_min_order_error', return_value=None) as mn:
            res = self.c.post('/api/order/validate_coupon',
                              {'code': 'FLAT10', 'complete_set_ids': self.ids}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        for fn, pos in ((tot, 2), (mn, 1)):
            self.assertEqual([cs.id for cs in fn.call_args[0][pos]], [self.ids[0]])


class BogoFieldsPricedOnceTests(TestCase):
    def test_both_bogo_fields_share_one_pricing_pass(self):
        make_frame('RF-B1')
        make_frame('RF-B2')
        u = make_user('rfbogo')
        ids = [CompleteSet.objects.create(frame=ProductInstance.objects.get(sku=s), created_by=u).id
               for s in ('RF-B1', 'RF-B2')]
        u.shopping_cart.eyeglasses_set.add(*ids)
        from Customer.serializer import ShoppingCartSerializer
        import Product.availability as av
        with mock.patch.object(av, 'cart_item_blocked', wraps=av.cart_item_blocked) as spy:
            ShoppingCartSerializer(u.shopping_cart).data
        self.assertEqual(spy.call_count, 2)  # one per open pair, not 2 x fields

    def test_cart_serializer_exposes_frame_category_and_strips_bogo_on_excluded_skus(self):
        from Customer.serializer import ShoppingCartSerializer
        from Product.models import ProductInfo, ProductPromotion
        opt = make_frame('RF-OPT')
        sun = make_frame('RF-SUN')
        ProductInfo.objects.filter(pk=sun.product_id).update(category=ProductInfo.CATEGORY_SUNGLASSES)
        bogo, _ = ProductPromotion.objects.get_or_create(
            slug='buy_one_get_one_free',
            defaults={'name': 'BOGO', 'code': 'BOGO', 'promo_type': '1+1', 'is_active': True},
        )
        other, _ = ProductPromotion.objects.get_or_create(
            slug='summer-10',
            defaults={'name': 'Summer 10%', 'code': 'SUM10', 'promo_type': 'Percentage-Off', 'promo_value': 10, 'is_active': True},
        )
        bogo.productInstance.add(opt, sun)
        other.productInstance.add(sun)

        u = make_user('rfcat')
        cs_opt = CompleteSet.objects.create(frame=opt, created_by=u)
        cs_sun = CompleteSet.objects.create(frame=sun, created_by=u)
        u.shopping_cart.eyeglasses_set.add(cs_opt, cs_sun)

        data = ShoppingCartSerializer(u.shopping_cart).data
        self.assertEqual(data['bogo_discount'], '0.00')
        self.assertEqual(data['bogo_free_item_ids'], [])
        by_id = {row['id']: row for row in data['eyeglasses_set']}
        self.assertEqual(by_id[cs_opt.id]['frame']['category'], 'optical')
        self.assertEqual([p['slug'] for p in by_id[cs_opt.id]['frame']['productPromotion']], ['buy_one_get_one_free'])
        self.assertEqual(by_id[cs_sun.id]['frame']['category'], 'sunglasses')
        self.assertEqual([p['slug'] for p in by_id[cs_sun.id]['frame']['productPromotion']], ['summer-10'])
