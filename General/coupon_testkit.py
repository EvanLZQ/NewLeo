"""Shared fixtures for the coupon test modules (not collected as tests)."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order import payments
from Order.tests import _address_fields, _frame

User = get_user_model()


def paypal_order(value, capture_id='CAP-1', number=None):
    """A COMPLETED PayPal order; ``number`` is the order number a v2 checkout
    always carries (custom_id / invoice_id binding)."""
    unit = {'amount': {'value': value, 'currency_code': 'USD'}, 'payments': {'captures': [{
        'id': capture_id, 'status': 'COMPLETED',
        'amount': {'value': value, 'currency_code': 'USD'},
    }]}}
    if number:
        unit.update(custom_id=number, invoice_id=number)
    return {
        'status': 'COMPLETED',
        'payer': {'email_address': 'payer@example.com'},
        'purchase_units': [unit],
    }


def paypal_for_total(total, numbers=None):
    """side_effect for a patched Order.payments._fetch_paypal_order that is safe
    to share between threads (mock.patch itself is process-global).
    ``numbers`` maps a PayPal id to the order number it is bound to."""
    numbers = numbers or {}
    return lambda pid, *a, **k: paypal_order(
        '%.2f' % total, 'CAP-' + str(pid), numbers.get(pid))


def pay(order, tag=None):
    """Settle `order` as the PayPal webhook / confirm endpoints do."""
    tag = tag or ('PP-%s' % order.pk)
    with mock.patch('Order.payments._fetch_paypal_order',
                    return_value=paypal_order('%.2f' % order.total_amount, 'CAP-' + tag,
                                              order.order_number)):
        res = payments.settle_order_payment(
            {'pk': order.pk}, tag, source='test')
    order.refresh_from_db()
    return res


class CheckoutMixin:
    """Helpers to create pending orders (signed-in and guest) through the API."""
    _n = 0

    def new_client(self):
        c = APIClient()
        c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        return c

    def make_user(self, email):
        user = User.objects.create_user(username=email, email=email, password='pw-12345-x')
        user.refresh_from_db()
        client = self.new_client()
        client.force_login(user)
        address = Address.objects.create(customer=user, **_address_fields())
        return user, client, address

    def user_set(self, user, price, tag=None):
        CheckoutMixin._n += 1
        cs = CompleteSet.objects.create(
            frame=_frame('CPN-%s-%s' % (CheckoutMixin._n, tag or ''), Decimal(str(price))))
        user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def pending(self, user, client, address, price, code=None, sets=None):
        sets = sets or [self.user_set(user, price)]
        body = {
            'complete_set_ids': [s.id for s in sets],
            'address_id': address.id,
            'shipping_method': 'Priority Shipping',
            'country': 'United States',
            'email': '',
            'paypal_checkout_version': 2,
        }
        if code:
            body['coupon_code'] = code
        return client.post('/api/order/create_pending', body, format='json')

    def guest_pending(self, email, price, code=None, client=None):
        client = client or self.new_client()
        CheckoutMixin._n += 1
        frame = _frame('CPNG-%s' % CheckoutMixin._n, Decimal(str(price)))
        created = client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        assert created.status_code == 201, created.content
        client.post('/api/order/guest_cart', {
            'action': 'add', 'complete_set_id': created.data['id']}, format='json')
        body = {
            'complete_set_ids': [created.data['id']],
            'email': email,
            'address_data': _address_fields(),
            'shipping_method': 'Priority Shipping',
            'country': 'United States',
            'paypal_checkout_version': 2,
        }
        if code:
            body['coupon_code'] = code
        return client.post('/api/order/create_pending_guest', body, format='json')

    def order_of(self, res):
        return OrderInfo.objects.get(pk=res.data['order_id'])
