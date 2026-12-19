"""Round 5 fix 7: the add flow's cleanup delete never removes a pair that is
already in a cart or on an order; the guest-cart reference holds any cart id."""
from django.core.cache import cache
from django.test import TestCase

from Customer.models import ShoppingCart
from Order.models import CompleteSet, OrderInfo
from Order.test_add_idempotency import client, payload, key
from Order.test_fix4 import CREATE, GUEST_CART, SHARED_TOKEN, make_user
from Product.test_availability import make_frame

GUARD = '?only_if_unlinked=1'


class OnlyIfUnlinkedDeleteTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('F7-1')
        self.c = client(SHARED_TOKEN)
        self.pid = self.c.post(CREATE, payload('F7-1', idempotency_key=key()), format='json').data['id']
        self.url = f'/api/order/deletecompleteset/{self.pid}'

    def test_unlinked_pair_is_deleted_with_the_guard(self):
        self.assertEqual(self.c.delete(self.url + GUARD).status_code, 204)
        self.assertFalse(CompleteSet.objects.filter(pk=self.pid).exists())

    def test_linked_pair_is_kept_with_the_guard(self):
        self.c.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        res = self.c.delete(self.url + GUARD)
        self.assertEqual((res.status_code, res.data['code']), (409, 'pair_in_use'))
        self.assertTrue(CompleteSet.objects.filter(pk=self.pid).exists())
        self.assertEqual(ShoppingCart.objects.filter(eyeglasses_set=self.pid).count(), 1)

    def test_cart_remove_without_the_guard_still_works(self):
        self.c.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        self.assertEqual(self.c.delete(self.url).status_code, 204)
        self.assertFalse(CompleteSet.objects.filter(pk=self.pid).exists())

    def test_ordered_pair_is_kept_with_the_guard(self):
        user = make_user('f7a')
        order = OrderInfo.objects.create(order_number='X7', sub_total=20, total_amount=20,
                                         refound_amount=0, customer=user)
        CompleteSet.objects.filter(pk=self.pid).update(order=order, created_by=user, guest_token='')
        owner = client(None)
        owner.force_authenticate(user)
        res = owner.delete(self.url + GUARD)
        self.assertEqual((res.status_code, res.data['code']), (409, 'pair_in_use'))
        self.assertTrue(CompleteSet.objects.filter(pk=self.pid).exists())


class GuestCartRefRangeTests(TestCase):
    def test_reference_holds_a_bigint_cart_id(self):
        big = 2 ** 40
        order = OrderInfo.objects.create(order_number='X7', sub_total=20, total_amount=20, refound_amount=0)
        OrderInfo.objects.filter(pk=order.pk).update(guest_cart_ref=big)
        order.refresh_from_db()
        self.assertEqual(order.guest_cart_ref, big)
