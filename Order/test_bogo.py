"""
BOGO (Buy-1-Get-1-Free) feature tests.

Coverage:
  - 1/2/3/4 BOGO frames; mixed prices; stable tie-break by id
  - Inactive promo / wrong promo_type are ineligible
  - Non-BOGO items don't pair
  - Lens cost still charged on the "free" frame
  - Coupon vs BOGO — both directions + tie
  - Free-shipping threshold uses post-BOGO subtotal
  - PAID order is never repriced
  - create_pending, validate_coupon, and ShoppingCart serializer all agree
"""
from decimal import Decimal
import logging

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order.service.order_service import (
    OrderService,
    bogo_discount_for_sets,
    bogo_free_item_ids,
    money,
    FREE_SHIPPING_THRESHOLD,
)
from Product.models import ProductInfo, ProductInstance, ProductPromotion

User = get_user_model()

# Silence lens pricing warnings — the price table is empty in these tests
# and the old-stack fallback emits a WARNING we don't need to assert on.
logging.getLogger('lens_workflow.pricing').setLevel(logging.ERROR)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _frame(sku, price, category=ProductInfo.CATEGORY_OPTICAL):
    product = ProductInfo.objects.create(
        model_number=sku, price=price, category=category,
        letter_size='M', string_size='52-18-145', frame_weight=20,
        frame_width=140, lens_width=52, bridge=18, temple_length=145,
        lens_height=40, upper_wearable_width=130, lower_wearable_width=125,
        nose_pad='Standard', frame_style='Full-Rim',
    )
    return ProductInstance.objects.create(online=True, stock=10, 
        product=product, sku=sku, price=price,
        color_base_name='black', color_display_name='Black',
    )


def _bogo_promo():
    promo, _ = ProductPromotion.objects.get_or_create(
        slug='buy_one_get_one_free',
        defaults={
            'name': 'Buy 1 Get 1 Free',
            'code': 'BOGO',
            'promo_type': '1+1',
            'is_active': True,
        },
    )
    return promo


def _address_fields(**overrides):
    fields = {
        'full_name': 'QA Tester',
        'phone': '123-456-7890',
        'address': '1 Main St',
        'city': 'Austin',
        'province_state': 'Texas (TX)',
        'country': 'United States',
        'post_code': '78701',
    }
    fields.update(overrides)
    return fields


def _make_bogo_sets(promo, prices, prefix='BG'):
    """Create free-standing (no order) CompleteSets with BOGO-eligible frames."""
    sets = []
    for i, price in enumerate(prices):
        frame = _frame(f'{prefix}-{i}-{int(Decimal(str(price)) * 100)}', Decimal(str(price)))
        promo.productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame)
        sets.append(cs)
    return sets


# ── Unit tests: BOGO helpers ──────────────────────────────────────────────────

class BogoCoreTests(TestCase):

    def setUp(self):
        self.promo = _bogo_promo()

    # -- eligibility ----------------------------------------------------------

    def test_no_eligible_frames_zero_discount(self):
        frame = _frame('NB-SOLO', Decimal('100'))
        cs = CompleteSet.objects.create(frame=frame)
        self.assertEqual(bogo_discount_for_sets([cs]), Decimal('0.00'))

    def test_one_bogo_frame_no_discount(self):
        sets = _make_bogo_sets(self.promo, [100], prefix='ONE')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('0.00'))

    def test_inactive_promo_not_eligible(self):
        inactive = ProductPromotion.objects.create(
            slug='bogo-inactive', name='Inactive', code='INACT',
            promo_type='1+1', is_active=False,
        )
        frame1 = _frame('INACT-A', Decimal('100'))
        frame2 = _frame('INACT-B', Decimal('60'))
        inactive.productInstance.add(frame1, frame2)
        cs1 = CompleteSet.objects.create(frame=frame1)
        cs2 = CompleteSet.objects.create(frame=frame2)
        self.assertEqual(bogo_discount_for_sets([cs1, cs2]), Decimal('0.00'))

    def test_wrong_promo_type_not_eligible(self):
        wrong = ProductPromotion.objects.create(
            slug='bogo-price-off', name='Price Off', code='PROFF',
            promo_type='Price-Off', is_active=True,
        )
        frame1 = _frame('WTYP-A', Decimal('100'))
        frame2 = _frame('WTYP-B', Decimal('60'))
        wrong.productInstance.add(frame1, frame2)
        cs1 = CompleteSet.objects.create(frame=frame1)
        cs2 = CompleteSet.objects.create(frame=frame2)
        self.assertEqual(bogo_discount_for_sets([cs1, cs2]), Decimal('0.00'))

    def test_non_bogo_frame_does_not_pair(self):
        bogo_sets = _make_bogo_sets(self.promo, [100], prefix='MXB')
        non_frame = _frame('MXN-1', Decimal('60'))
        non_cs = CompleteSet.objects.create(frame=non_frame)
        # Only one BOGO-eligible frame → still no pair
        self.assertEqual(bogo_discount_for_sets(bogo_sets + [non_cs]), Decimal('0.00'))

    # -- pairing / discount amount --------------------------------------------

    def test_two_bogo_frames_cheaper_is_free(self):
        sets = _make_bogo_sets(self.promo, [100, 60], prefix='TWO')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('60.00'))

    def test_two_bogo_frames_sorted_descending_still_gives_right_discount(self):
        # Input order doesn't matter — sort is by frame price descending.
        sets = _make_bogo_sets(self.promo, [60, 100], prefix='SORT')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('60.00'))

    def test_two_bogo_frames_equal_price_higher_id_is_free(self):
        # Tie-break: lower id comes first (rank 0 = pays full), higher id is free.
        sets = _make_bogo_sets(self.promo, [80, 80], prefix='TIE')
        ids = bogo_free_item_ids(sets)
        self.assertEqual(len(ids), 1)
        self.assertEqual(ids[0], max(cs.id for cs in sets))

    def test_three_bogo_frames_odd_leftover_pays_full(self):
        # Sort descending: 100, 80, 60.  Pair (100, 80) → 80 free.  60 leftover.
        sets = _make_bogo_sets(self.promo, [100, 80, 60], prefix='THR')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('80.00'))
        # Exactly one free item
        self.assertEqual(len(bogo_free_item_ids(sets)), 1)

    def test_four_bogo_frames_two_pairs(self):
        # Sorted: 100, 80, 60, 40.  Pairs (100,80) and (60,40) → 80+40=120 free.
        sets = _make_bogo_sets(self.promo, [100, 80, 60, 40], prefix='FOR')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('120.00'))
        self.assertEqual(len(bogo_free_item_ids(sets)), 2)

    def test_mixed_prices_pairing_uses_price_descending_sort(self):
        # Prices: 50, 100, 30, 80 → sorted: 100, 80, 50, 30.
        # Pairs (100,80) and (50,30) → free: 80 and 30. Discount = 110.
        sets = _make_bogo_sets(self.promo, [50, 100, 30, 80], prefix='MIX')
        self.assertEqual(bogo_discount_for_sets(sets), Decimal('110.00'))

    def test_bogo_free_item_ids_points_to_the_cheaper_set(self):
        sets = _make_bogo_sets(self.promo, [100, 60, 40], prefix='IDS')
        # Sorted: 100, 60, 40.  Free: index 1 = price 60.
        free_ids = bogo_free_item_ids(sets)
        self.assertEqual(len(free_ids), 1)
        free_cs = CompleteSet.objects.get(pk=free_ids[0])
        self.assertEqual(free_cs.frame.price, Decimal('60.00'))

    # -- lens charged / paid-order guard --------------------------------------

    def test_lens_still_charged_on_free_frame(self):
        """BOGO discounts frame price only; lens cost is still charged."""
        frameA = _frame('LENS-A', Decimal('100'))
        frameB = _frame('LENS-B', Decimal('60'))
        self.promo.productInstance.add(frameA, frameB)
        order = OrderInfo.objects.create(
            email='lens@test.com', order_number='LENS-01',
            order_status='PROCESSING', payment_status='UNPAID',
            sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, comment='',
        )
        csA = CompleteSet.objects.create(frame=frameA, order=order)
        csB = CompleteSet.objects.create(frame=frameB, order=order)
        # Inject a $20 lens cost on each set without re-triggering save().
        CompleteSet.objects.filter(pk=csA.pk).update(sub_total=Decimal('120'))
        CompleteSet.objects.filter(pk=csB.pk).update(sub_total=Decimal('80'))

        sub = OrderService.calculate_sub_total(order)
        # BOGO discounts frame B ($60), not the full sub_total ($80).
        # Result: (120 + 80) − 60 = 140.
        self.assertEqual(sub, Decimal('140.00'))

    def test_update_order_totals_is_noop_for_paid_order(self):
        """Calling update_order_totals on a PAID order leaves totals unchanged."""
        frame = _frame('PAID-GUARD', Decimal('100'))
        self.promo.productInstance.add(frame)
        order = OrderInfo.objects.create(
            email='paid@test.com', order_number='PAID-01',
            order_status='COMPLETE', payment_status='PAID',
            sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, comment='',
        )
        CompleteSet.objects.create(frame=frame, order=order)
        # Simulate frozen amounts after payment (guard only blocks updates, not
        # the initial save when pk is still None).
        order.sub_total = Decimal('999.00')
        order.total_amount = Decimal('999.00')

        OrderService.update_order_totals(order)
        # Guard fires: pk is set, payment_status='PAID' — nothing recomputed.
        self.assertEqual(order.sub_total, Decimal('999.00'))
        self.assertEqual(order.total_amount, Decimal('999.00'))

    def test_order_save_does_not_reprice_paid_order(self):
        """OrderInfo.save() on a PAID order doesn't reprice even with live sets."""
        frame = _frame('PAID-SAVE', Decimal('100'))
        self.promo.productInstance.add(frame)
        order = OrderInfo.objects.create(
            email='paidsave@test.com', order_number='PAID-02',
            order_status='COMPLETE', payment_status='PAID',
            sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, comment='',
        )
        CompleteSet.objects.create(frame=frame, order=order)
        # Directly write a "frozen" total to the DB row (bypasses save()).
        OrderInfo.objects.filter(pk=order.pk).update(total_amount=Decimal('999.00'))
        order.refresh_from_db()
        self.assertEqual(order.total_amount, Decimal('999.00'))

        # A subsequent save() must not reprice and must not lower this to ~$100.
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.total_amount, Decimal('999.00'))


# ── Checkout integration via create_pending API ───────────────────────────────

class BogoCheckoutTests(TestCase):

    def setUp(self):
        self.promo = _bogo_promo()
        self.user = User.objects.create_user(
            username='bogo-ck@example.com', password='pw')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.force_login(self.user)
        self.address = Address.objects.create(
            customer=self.user, **_address_fields())

    def _bogo_set(self, price, tag):
        frame = _frame(f'CK-{tag}-{int(Decimal(str(price)) * 100)}', Decimal(str(price)))
        self.promo.productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame)
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def _checkout(self, sets, **extra):
        body = {
            'complete_set_ids': [cs.id for cs in sets],
            'address_id': self.address.id,
            'shipping_method': 'Priority Shipping',
            'country': 'United States',
            'email': '',
        }
        body.update(extra)
        return self.client.post('/api/order/create_pending', {**body, 'paypal_checkout_version': 2}, format='json')

    def test_bogo_applied_to_order(self):
        s1 = self._bogo_set(80, 'a')
        s2 = self._bogo_set(40, 'b')
        res = self._checkout([s1, s2])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data['sub_total']), Decimal('80.00'))
        self.assertEqual(Decimal(res.data['bogo_discount']), Decimal('40.00'))
        self.assertEqual(res.data['applied_discount'], 'bogo')
        self.assertIn(s2.id, res.data['bogo_free_item_ids'])
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.discount, Decimal('40.00'))
        self.assertIsNone(order.coupon_used_id)

    def test_response_always_has_bogo_keys(self):
        """create_pending response always carries the three BOGO fields."""
        s = self._bogo_set(100, 'keys')
        res = self._checkout([s])
        self.assertEqual(res.status_code, 201, res.data)
        for key in ('bogo_discount', 'bogo_free_item_ids', 'applied_discount'):
            self.assertIn(key, res.data)

    def test_non_bogo_items_not_discounted(self):
        """Non-BOGO frames are unaffected; one BOGO frame alone gives no discount."""
        bogo_frame = _frame('CK-MX-BOGO', Decimal('100'))
        self.promo.productInstance.add(bogo_frame)
        non_frame = _frame('CK-MX-NONE', Decimal('60'))
        bcs = CompleteSet.objects.create(frame=bogo_frame)
        ncs = CompleteSet.objects.create(frame=non_frame)
        self.user.shopping_cart.eyeglasses_set.add(bcs, ncs)
        res = self._checkout([bcs, ncs])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data['bogo_discount']), Decimal('0.00'))
        self.assertEqual(res.data['applied_discount'], 'none')
        self.assertEqual(Decimal(res.data['sub_total']), Decimal('160.00'))

    def test_free_shipping_threshold_uses_post_bogo_subtotal(self):
        """$40 + $30 → raw $70 >= $59 (free), post-BOGO $40 < $59 (shipping charged)."""
        s1 = self._bogo_set(40, 'th1')
        s2 = self._bogo_set(30, 'th2')
        res = self._checkout([s1, s2])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data['sub_total']), Decimal('40.00'))
        # $40 < FREE_SHIPPING_THRESHOLD → shipping applies
        self.assertLess(Decimal('40'), FREE_SHIPPING_THRESHOLD)
        self.assertEqual(Decimal(res.data['shipping_cost']), Decimal('8.95'))


# ── BOGO vs coupon comparison ─────────────────────────────────────────────────

class BogoCouponComparisonTests(TestCase):

    def setUp(self):
        from General.models import Coupon
        self.promo = _bogo_promo()
        self.user = User.objects.create_user(
            username='bogo-cpn@example.com', password='pw')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.force_login(self.user)
        # Canada address: no customs fee, easier math
        self.address = Address.objects.create(
            customer=self.user,
            **_address_fields(country='Canada', province_state='Ontario (ON)',
                              city='Toronto', post_code='M5V 2T6'))
        self.coupon = Coupon.objects.create(
            code='FLAT10', online=True,
            order_discount_type='Amount', order_discount_amount=Decimal('10'),
        )

    def _bogo_set(self, price, tag):
        frame = _frame(f'CP-{tag}-{int(Decimal(str(price)) * 100)}', Decimal(str(price)))
        self.promo.productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame)
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def _checkout(self, sets, coupon_code=None):
        body = {
            'complete_set_ids': [cs.id for cs in sets],
            'address_id': self.address.id,
            'shipping_method': 'Priority Shipping',
            'country': 'Canada',
            'email': '',
        }
        if coupon_code:
            body['coupon_code'] = coupon_code
        return self.client.post('/api/order/create_pending', {**body, 'paypal_checkout_version': 2}, format='json')

    def test_bogo_beats_coupon(self):
        """BOGO ($80) > coupon ($10) → BOGO wins; coupon_used is None."""
        s1 = self._bogo_set(100, 'bw1')
        s2 = self._bogo_set(80, 'bw2')
        res = self._checkout([s1, s2], coupon_code='FLAT10')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'bogo')
        self.assertEqual(Decimal(res.data['bogo_discount']), Decimal('80.00'))
        self.assertIsNone(res.data['coupon_code'])
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertIsNone(order.coupon_used_id)
        self.assertEqual(order.discount, Decimal('80.00'))

    def test_coupon_beats_bogo(self):
        """Coupon ($10) > BOGO ($5) → coupon wins; coupon_used is set."""
        s1 = self._bogo_set(100, 'cw1')
        s2 = self._bogo_set(5, 'cw2')
        res = self._checkout([s1, s2], coupon_code='FLAT10')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'coupon')
        self.assertEqual(res.data['coupon_code'], 'FLAT10')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertIsNotNone(order.coupon_used_id)

    def test_coupon_bogo_tie_coupon_wins(self):
        """Tie (both $10) → coupon wins (tie-break rule)."""
        s1 = self._bogo_set(10, 'ti1')
        s2 = self._bogo_set(10, 'ti2')
        # BOGO discount = $10, coupon discount = $10 → tie → coupon
        res = self._checkout([s1, s2], coupon_code='FLAT10')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'coupon')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertIsNotNone(order.coupon_used_id)

    def test_validate_coupon_includes_bogo_fields(self):
        """validateCoupon response carries bogo_discount, bogo_free_item_ids, applied_discount."""
        s1 = self._bogo_set(100, 'vc1')
        s2 = self._bogo_set(60, 'vc2')
        res = self.client.post('/api/order/validate_coupon', {
            'code': 'FLAT10',
            'complete_set_ids': [s1.id, s2.id],
        }, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn('bogo_discount', res.data)
        self.assertIn('bogo_free_item_ids', res.data)
        self.assertIn('applied_discount', res.data)
        # BOGO ($60) > coupon ($10) → applied = 'bogo'
        self.assertEqual(Decimal(res.data['bogo_discount']), Decimal('60.00'))
        self.assertEqual(res.data['applied_discount'], 'bogo')

    def test_validate_coupon_and_create_pending_agree(self):
        """validate_coupon preview and create_pending checkout give the same amounts."""
        s1 = self._bogo_set(100, 'ag1')
        s2 = self._bogo_set(60, 'ag2')
        validate_res = self.client.post('/api/order/validate_coupon', {
            'code': 'FLAT10',
            'complete_set_ids': [s1.id, s2.id],
        }, format='json')
        self.assertEqual(validate_res.status_code, 200, validate_res.data)

        checkout_res = self._checkout([s1, s2], coupon_code='FLAT10')
        self.assertEqual(checkout_res.status_code, 201, checkout_res.data)

        self.assertEqual(validate_res.data['bogo_discount'],
                         checkout_res.data['bogo_discount'])
        self.assertEqual(validate_res.data['applied_discount'],
                         checkout_res.data['applied_discount'])


# ── BOGO vs coupon comparison — shipping discount counted ─────────────────────

class BogoCouponShippingTests(TestCase):
    """
    Verify that the BOGO vs coupon comparison uses the coupon's TOTAL saving
    (item + shipping discount), not just the item discount.  Tests that would
    pass with the old _preview_coupon_discount-only comparison are marked to
    show which direction the bug pointed.
    """

    def setUp(self):
        from General.models import Coupon
        self.promo = _bogo_promo()
        self.user = User.objects.create_user(
            username='bogo-ship@example.com', password='pw')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.force_login(self.user)
        # Canada: no customs fee; Priority Shipping = $8.95 when sub_total < $59
        self.address = Address.objects.create(
            customer=self.user,
            **_address_fields(country='Canada', province_state='Ontario (ON)',
                              city='Toronto', post_code='M5V 2T6'))
        # Shipping-only coupon: 100% off shipping, no item/order discount.
        self.ship_coupon = Coupon.objects.create(
            code='SHIPFREE', online=True,
            shipping_discount_type='Percentage', shipping_discount_amount=Decimal('100'),
        )

    def _bogo_set(self, price, tag):
        frame = _frame(f'SH-{tag}-{int(Decimal(str(price)) * 100)}', Decimal(str(price)))
        self.promo.productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame)
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def _checkout(self, sets, coupon_code=None):
        body = {
            'complete_set_ids': [cs.id for cs in sets],
            'address_id': self.address.id,
            'shipping_method': 'Priority Shipping',
            'country': 'Canada',
            'email': '',
        }
        if coupon_code:
            body['coupon_code'] = coupon_code
        return self.client.post('/api/order/create_pending', {**body, 'paypal_checkout_version': 2}, format='json')

    def test_shipping_only_coupon_beats_small_bogo(self):
        """
        BOGO $5 < shipping saving $8.95 → coupon wins.
        Old code (item-only comparison) would give total_coupon=$0 < $5 → BOGO.
        """
        s1 = self._bogo_set(20, 'so1')
        s2 = self._bogo_set(5, 'so2')   # BOGO discount = $5
        # sub_total = $25 < $59 → gross shipping = $8.95; 100% off → ship_saving = $8.95
        res = self._checkout([s1, s2], coupon_code='SHIPFREE')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'coupon')
        self.assertEqual(res.data['coupon_code'], 'SHIPFREE')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertIsNotNone(order.coupon_used_id)

    def test_large_bogo_beats_shipping_coupon(self):
        """
        BOGO $50 > shipping saving $8.95 → BOGO wins even after counting shipping.
        """
        s1 = self._bogo_set(100, 'lb1')
        s2 = self._bogo_set(50, 'lb2')  # BOGO discount = $50
        res = self._checkout([s1, s2], coupon_code='SHIPFREE')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'bogo')
        self.assertIsNone(res.data['coupon_code'])

    def test_tie_with_shipping_goes_to_coupon(self):
        """
        BOGO = $5; coupon Amount shipping discount = $5 (capped at $8.95 actual)
        → total_coupon = $5 = bogo → tie → coupon.
        Old code: total_coupon = $0 < $5 → BOGO.
        """
        from General.models import Coupon
        tie_coupon = Coupon.objects.create(
            code='SHIPAMT5', online=True,
            shipping_discount_type='Amount', shipping_discount_amount=Decimal('5'),
        )
        s1 = self._bogo_set(20, 'ti1')
        s2 = self._bogo_set(5, 'ti2')   # BOGO discount = $5; sub_total = $25 → shipping $8.95
        res = self._checkout([s1, s2], coupon_code='SHIPAMT5')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['applied_discount'], 'coupon')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertIsNotNone(order.coupon_used_id)

    def test_validate_coupon_and_create_pending_agree_with_shipping_context(self):
        """
        validate_coupon with country+shipping_method and create_pending both
        return applied_discount='coupon' for the shipping-coupon-beats-BOGO case.
        """
        s1 = self._bogo_set(20, 'ag1')
        s2 = self._bogo_set(5, 'ag2')

        validate_res = self.client.post('/api/order/validate_coupon', {
            'code': 'SHIPFREE',
            'complete_set_ids': [s1.id, s2.id],
            'country': 'Canada',
            'shipping_method': 'Priority Shipping',
        }, format='json')
        self.assertEqual(validate_res.status_code, 200, validate_res.data)
        self.assertEqual(validate_res.data['applied_discount'], 'coupon')

        checkout_res = self._checkout([s1, s2], coupon_code='SHIPFREE')
        self.assertEqual(checkout_res.status_code, 201, checkout_res.data)
        self.assertEqual(checkout_res.data['applied_discount'], 'coupon')

        self.assertEqual(validate_res.data['applied_discount'],
                         checkout_res.data['applied_discount'])


# ── ShoppingCart serializer BOGO fields ───────────────────────────────────────

class BogoCartSerializerTests(TestCase):

    def setUp(self):
        self.promo = _bogo_promo()
        self.user = User.objects.create_user(
            username='bogo-cart@example.com', password='pw')
        self.user.refresh_from_db()

    def test_cart_has_bogo_discount_and_free_ids(self):
        from Customer.serializer import ShoppingCartSerializer
        frame1 = _frame('CART-B1', Decimal('100'))
        frame2 = _frame('CART-B2', Decimal('60'))
        self.promo.productInstance.add(frame1, frame2)
        cs1 = CompleteSet.objects.create(frame=frame1)
        cs2 = CompleteSet.objects.create(frame=frame2)
        self.user.shopping_cart.eyeglasses_set.add(cs1, cs2)

        data = ShoppingCartSerializer(self.user.shopping_cart).data
        self.assertIn('bogo_discount', data)
        self.assertIn('bogo_free_item_ids', data)
        self.assertEqual(Decimal(data['bogo_discount']), Decimal('60.00'))
        self.assertIn(cs2.id, data['bogo_free_item_ids'])

    def test_cart_no_bogo_eligible_gives_zero(self):
        from Customer.serializer import ShoppingCartSerializer
        frame = _frame('CART-NB', Decimal('100'))
        cs = CompleteSet.objects.create(frame=frame)
        self.user.shopping_cart.eyeglasses_set.add(cs)

        data = ShoppingCartSerializer(self.user.shopping_cart).data
        self.assertEqual(Decimal(data['bogo_discount']), Decimal('0.00'))
        self.assertEqual(data['bogo_free_item_ids'], [])

    def test_saved_for_later_items_excluded_from_bogo(self):
        from Customer.serializer import ShoppingCartSerializer
        frame1 = _frame('CART-SL1', Decimal('100'))
        frame2 = _frame('CART-SL2', Decimal('60'))
        self.promo.productInstance.add(frame1, frame2)
        # cs1 is active; cs2 is saved for later (should not pair)
        cs1 = CompleteSet.objects.create(frame=frame1)
        cs2 = CompleteSet.objects.create(frame=frame2, saved_for_later=True)
        self.user.shopping_cart.eyeglasses_set.add(cs1, cs2)

        data = ShoppingCartSerializer(self.user.shopping_cart).data
        # Only cs1 is eligible → no pair → $0 discount
        self.assertEqual(Decimal(data['bogo_discount']), Decimal('0.00'))


# ── Category exclusion (sunglasses & clip-on excluded from BOGO) ─────────────

class BogoCategoryExclusionTests(TestCase):

    def setUp(self):
        from General.models import Coupon
        self.promo = _bogo_promo()
        self.user = User.objects.create_user(
            username='bogo-cat@example.com', password='pw')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.force_login(self.user)
        self.address = Address.objects.create(
            customer=self.user,
            **_address_fields(country='Canada', province_state='Ontario (ON)',
                              city='Toronto', post_code='M5V 2T6'))
        self.coupon30 = Coupon.objects.create(
            code='FLAT30', online=True,
            order_discount_type='Amount', order_discount_amount=Decimal('30'),
        )
        self.coupon50 = Coupon.objects.create(
            code='FLAT50', online=True,
            order_discount_type='Amount', order_discount_amount=Decimal('50'),
        )
        self.coupon60 = Coupon.objects.create(
            code='FLAT60', online=True,
            order_discount_type='Amount', order_discount_amount=Decimal('60'),
        )

    def _promoted_set(self, sku, price, category, add_to_cart=False, order=None):
        """Create a CompleteSet whose SKU has active canonical BOGO manually attached."""
        frame = _frame(sku, Decimal(str(price)), category=category)
        self.promo.productInstance.add(frame)
        cs = CompleteSet.objects.create(frame=frame, order=order)
        if add_to_cart:
            self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def test_matrix_sunglasses_and_clipon_excluded_even_when_manually_promoted(self):
        opt80 = self._promoted_set('MX-OPT-80', 80, ProductInfo.CATEGORY_OPTICAL)
        opt50 = self._promoted_set('MX-OPT-50', 50, ProductInfo.CATEGORY_OPTICAL)
        opt80b = self._promoted_set('MX-OPT-80B', 80, ProductInfo.CATEGORY_OPTICAL)
        sun100 = self._promoted_set('MX-SUN-100', 100, ProductInfo.CATEGORY_SUNGLASSES)
        sun60 = self._promoted_set('MX-SUN-60', 60, ProductInfo.CATEGORY_SUNGLASSES)
        clip80 = self._promoted_set('MX-CLIP-80', 80, ProductInfo.CATEGORY_CLIPON)
        clip60 = self._promoted_set('MX-CLIP-60', 60, ProductInfo.CATEGORY_CLIPON)
        clip40 = self._promoted_set('MX-CLIP-40', 40, ProductInfo.CATEGORY_CLIPON)

        # Optical 80 + sunglasses 100 → 0.00 / []
        self.assertEqual(bogo_discount_for_sets([opt80, sun100]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([opt80, sun100]), [])

        # Optical 80 + clip-on 40 → 0.00 / []
        self.assertEqual(bogo_discount_for_sets([opt80, clip40]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([opt80, clip40]), [])

        # Optical 80 + sunglasses 100 + clip-on 40 → 0.00 / []
        self.assertEqual(bogo_discount_for_sets([opt80, sun100, clip40]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([opt80, sun100, clip40]), [])

        # All-sunglasses 100 + 60 → 0.00 / []
        self.assertEqual(bogo_discount_for_sets([sun100, sun60]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([sun100, sun60]), [])

        # All-clip-on 80 + 40 → 0.00 / []
        self.assertEqual(bogo_discount_for_sets([clip80, clip40]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([clip80, clip40]), [])

        # Optical 80 + 50 → 50.00 / [opt50.id]
        self.assertEqual(bogo_discount_for_sets([opt80, opt50]), Decimal('50.00'))
        self.assertEqual(bogo_free_item_ids([opt80, opt50]), [opt50.id])

        # Sunglasses 100 + optical 80 + clip-on 60 + optical 50 → 50.00 / [opt50.id]
        mixed = [sun100, opt80, clip60, opt50]
        self.assertEqual(bogo_discount_for_sets(mixed), Decimal('50.00'))
        self.assertEqual(bogo_free_item_ids(mixed), [opt50.id])

        # Equal-price optical tie-break: higher id is free
        self.assertEqual(bogo_discount_for_sets([opt80b, opt80]), Decimal('80.00'))
        self.assertEqual(bogo_free_item_ids([opt80b, opt80]), [max(opt80.id, opt80b.id)])

        # Orphan SKU (product=None) is ineligible even with BOGO attached
        orphan_frame = ProductInstance.objects.create(
            online=True, stock=5, product=None, sku='MX-ORPHAN', price=Decimal('50.00'),
            color_base_name='black', color_display_name='Black',
        )
        self.promo.productInstance.add(orphan_frame)
        orphan_cs = CompleteSet.objects.create(frame=orphan_frame)
        self.assertEqual(bogo_discount_for_sets([opt80, orphan_cs]), Decimal('0.00'))
        self.assertEqual(bogo_free_item_ids([opt80, orphan_cs]), [])

    def test_order_subtotal_and_lens_charge_preserved_for_mixed_cart(self):
        order = OrderInfo.objects.create(
            email='mx@test.com', order_number='MX-ORD-01',
            order_status='PROCESSING', payment_status='UNPAID',
            sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, comment='',
        )
        sun100 = self._promoted_set('MXO-SUN-100', 100, ProductInfo.CATEGORY_SUNGLASSES, order=order)
        opt80 = self._promoted_set('MXO-OPT-80', 80, ProductInfo.CATEGORY_OPTICAL, order=order)
        clip60 = self._promoted_set('MXO-CLIP-60', 60, ProductInfo.CATEGORY_CLIPON, order=order)
        opt50 = self._promoted_set('MXO-OPT-50', 50, ProductInfo.CATEGORY_OPTICAL, order=order)

        # Frame-only: 100 + 80 + 60 + 50 - 50 (optical BOGO) = 240.00
        self.assertEqual(OrderService.calculate_bogo_discount(order), Decimal('50.00'))
        self.assertEqual(OrderService.calculate_sub_total(order), Decimal('240.00'))

        # Add a $20 lens charge to the free optical frame — lens remains payable
        CompleteSet.objects.filter(pk=opt50.pk).update(sub_total=Decimal('70.00'))
        self.assertEqual(OrderService.calculate_sub_total(order), Decimal('260.00'))
        self.assertEqual(sun100.frame.product.category, ProductInfo.CATEGORY_SUNGLASSES)
        self.assertEqual(clip60.frame.product.category, ProductInfo.CATEGORY_CLIPON)
        self.assertEqual(opt80.frame.product.category, ProductInfo.CATEGORY_OPTICAL)

    def test_paid_order_not_repriced_after_category_or_promotion_change(self):
        frame_a = _frame('PAID-CAT-A', Decimal('100.00'), category=ProductInfo.CATEGORY_OPTICAL)
        frame_b = _frame('PAID-CAT-B', Decimal('60.00'), category=ProductInfo.CATEGORY_OPTICAL)
        self.promo.productInstance.add(frame_a, frame_b)
        order = OrderInfo.objects.create(
            email='paidcat@test.com', order_number='PAID-CAT-01',
            order_status='COMPLETE', payment_status='PAID',
            sub_total=0, shipping_cost=0, total_amount=0,
            refound_amount=0, comment='',
        )
        CompleteSet.objects.create(frame=frame_a, order=order)
        CompleteSet.objects.create(frame=frame_b, order=order)
        OrderInfo.objects.filter(pk=order.pk).update(
            sub_total=Decimal('100.00'),
            shipping_cost=Decimal('0.00'),
            customs_fee=Decimal('15.00'),
            discount=Decimal('60.00'),
            total_amount=Decimal('115.00'),
        )
        order.refresh_from_db()

        # Reclassify product to sunglasses and strip promotion after payment
        ProductInfo.objects.filter(pk=frame_b.product_id).update(category=ProductInfo.CATEGORY_SUNGLASSES)
        self.promo.productInstance.remove(frame_b)

        OrderService.update_order_totals(order)
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.sub_total, Decimal('100.00'))
        self.assertEqual(order.shipping_cost, Decimal('0.00'))
        self.assertEqual(order.customs_fee, Decimal('15.00'))
        self.assertEqual(order.discount, Decimal('60.00'))
        self.assertEqual(order.total_amount, Decimal('115.00'))

    def _checkout(self, sets, coupon_code=None, country='Canada'):
        body = {
            'complete_set_ids': [cs.id for cs in sets],
            'address_id': self.address.id,
            'shipping_method': 'Priority Shipping',
            'country': country,
            'email': '',
        }
        if coupon_code:
            body['coupon_code'] = coupon_code
        return self.client.post('/api/order/create_pending', {**body, 'paypal_checkout_version': 2}, format='json')

    def test_mixed_cart_coupon_vs_bogo_and_shipping_pair_count(self):
        # 4 pairs: sunglasses 100 + optical 80 + clip-on 60 + optical 50
        # Raw = 290, optical BOGO = 50 (only optical50 free).
        # 4 pairs >= FREE_SHIPPING_MAX_PAIRS (3) → shipping $8.95 charged.
        s_sun = self._promoted_set('CKM-SUN', 100, ProductInfo.CATEGORY_SUNGLASSES, add_to_cart=True)
        s_opt1 = self._promoted_set('CKM-OPT1', 80, ProductInfo.CATEGORY_OPTICAL, add_to_cart=True)
        s_clip = self._promoted_set('CKM-CLIP', 60, ProductInfo.CATEGORY_CLIPON, add_to_cart=True)
        s_opt2 = self._promoted_set('CKM-OPT2', 50, ProductInfo.CATEGORY_OPTICAL, add_to_cart=True)
        ids = [s_sun.id, s_opt1.id, s_clip.id, s_opt2.id]

        # $30 coupon loses to $50 optical BOGO (preview + checkout agree)
        prev30 = self.client.post('/api/order/validate_coupon', {
            'code': 'FLAT30', 'complete_set_ids': ids,
            'country': 'Canada', 'shipping_method': 'Priority Shipping',
        }, format='json')
        self.assertEqual(prev30.status_code, 200, prev30.data)
        self.assertEqual(prev30.data['bogo_discount'], '50.00')
        self.assertEqual(prev30.data['bogo_free_item_ids'], [s_opt2.id])
        self.assertEqual(prev30.data['applied_discount'], 'bogo')

        # $50 coupon ties $50 optical BOGO → coupon wins
        prev50 = self.client.post('/api/order/validate_coupon', {
            'code': 'FLAT50', 'complete_set_ids': ids,
            'country': 'Canada', 'shipping_method': 'Priority Shipping',
        }, format='json')
        self.assertEqual(prev50.status_code, 200, prev50.data)
        self.assertEqual(prev50.data['bogo_discount'], '50.00')
        self.assertEqual(prev50.data['applied_discount'], 'coupon')

        # $60 coupon beats $50 optical BOGO → coupon wins
        prev60 = self.client.post('/api/order/validate_coupon', {
            'code': 'FLAT60', 'complete_set_ids': ids,
            'country': 'Canada', 'shipping_method': 'Priority Shipping',
        }, format='json')
        self.assertEqual(prev60.status_code, 200, prev60.data)
        self.assertEqual(prev60.data['bogo_discount'], '50.00')
        self.assertEqual(prev60.data['applied_discount'], 'coupon')

        # Checkout with $30 coupon → BOGO wins ($50 off, sub_total 240.00, shipping 8.95 for 4 pairs)
        ck30 = self._checkout([s_sun, s_opt1, s_clip, s_opt2], coupon_code='FLAT30')
        self.assertEqual(ck30.status_code, 201, ck30.data)
        self.assertEqual(ck30.data['applied_discount'], 'bogo')
        self.assertEqual(ck30.data['bogo_discount'], '50.00')
        self.assertEqual(ck30.data['bogo_free_item_ids'], [s_opt2.id])
        self.assertEqual(ck30.data['sub_total'], '240.00')
        self.assertEqual(ck30.data['shipping_cost'], '8.95')
        self.assertIsNone(ck30.data['coupon_code'])

    def test_excluded_only_carts_get_no_bogo_but_keep_coupon_eligibility_and_guest_parity(self):
        # Authenticated all-sunglasses cart with manually-attached BOGO
        sun1 = self._promoted_set('EX-SUN1', 100, ProductInfo.CATEGORY_SUNGLASSES, add_to_cart=True)
        sun2 = self._promoted_set('EX-SUN2', 60, ProductInfo.CATEGORY_SUNGLASSES, add_to_cart=True)

        # Without coupon: no BOGO, full $160.00 subtotal
        ck_none = self._checkout([sun1, sun2])
        self.assertEqual(ck_none.status_code, 201, ck_none.data)
        self.assertEqual(ck_none.data['bogo_discount'], '0.00')
        self.assertEqual(ck_none.data['bogo_free_item_ids'], [])
        self.assertEqual(ck_none.data['applied_discount'], 'none')
        self.assertEqual(ck_none.data['sub_total'], '160.00')
        self.assertEqual(ck_none.data['shipping_cost'], '0.00')  # 2 pairs >= $69 free shipping

        # Cancel pending so sets are free for coupon checkout
        self.client.delete(f"/api/order/cancel_pending/{ck_none.data['order_id']}")
        ck_cpn = self._checkout([sun1, sun2], coupon_code='FLAT30')
        self.assertEqual(ck_cpn.status_code, 201, ck_cpn.data)
        self.assertEqual(ck_cpn.data['bogo_discount'], '0.00')
        self.assertEqual(ck_cpn.data['applied_discount'], 'coupon')
        self.assertEqual(ck_cpn.data['coupon_code'], 'FLAT30')
        self.assertEqual(ck_cpn.data['sub_total'], '130.00')

        # Guest parity: all-clip-on cart with manually-attached BOGO
        guest = APIClient()
        guest.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        f1 = _frame('G-CLIP1', Decimal('80.00'), category=ProductInfo.CATEGORY_CLIPON)
        f2 = _frame('G-CLIP2', Decimal('40.00'), category=ProductInfo.CATEGORY_CLIPON)
        self.promo.productInstance.add(f1, f2)
        c1 = guest.post('/api/order/createcompleteset', {'frame': {'sku': f1.sku}}, format='json').data['id']
        c2 = guest.post('/api/order/createcompleteset', {'frame': {'sku': f2.sku}}, format='json').data['id']
        guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': c1}, format='json')
        guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': c2}, format='json')

        g_prev = guest.post('/api/order/validate_coupon', {
            'code': 'FLAT30', 'complete_set_ids': [c1, c2],
            'country': 'Canada', 'shipping_method': 'Priority Shipping',
        }, format='json')
        self.assertEqual(g_prev.status_code, 200, g_prev.data)
        self.assertEqual(g_prev.data['bogo_discount'], '0.00')
        self.assertEqual(g_prev.data['bogo_free_item_ids'], [])
        self.assertEqual(g_prev.data['applied_discount'], 'coupon')

        g_ord = guest.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
            'complete_set_ids': [c1, c2],
            'email': 'clipguest@example.com',
            'address_data': _address_fields(country='Canada', province_state='Ontario (ON)',
                                            city='Toronto', post_code='M5V 2T6'),
            'shipping_method': 'Priority Shipping',
            'country': 'Canada',
            'coupon_code': 'FLAT30',
        }, format='json')
        self.assertEqual(g_ord.status_code, 201, g_ord.data)
        self.assertEqual(g_ord.data['bogo_discount'], '0.00')
        self.assertEqual(g_ord.data['bogo_free_item_ids'], [])
        self.assertEqual(g_ord.data['applied_discount'], 'coupon')
        self.assertEqual(g_ord.data['sub_total'], '90.00')
