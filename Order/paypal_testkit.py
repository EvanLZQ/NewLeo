"""Shared fixtures for the PayPal attempt / verification test suites."""
import uuid
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo
from Order.tests import _address_fields, _frame

User = get_user_model()
FETCH = 'Order.payments._fetch_paypal_order'
PASSWORD = 'test-pass-123'


def pp_order(total, number, *, pid='PP-TEST-1', status='CREATED', unit_value=None,
             unit_currency='USD', captures=None, capture_value=None, capture_currency='USD',
             capture_status='COMPLETED', capture_id='CAP-TEST-1', custom_id=True,
             invoice_id=True, merchant=None, extra_units=0):
    """A PayPal Orders v2 response for our order ``number`` / ``total``.
    Defaults describe a fresh browser-created order (CREATED, no captures);
    pass status='COMPLETED' for a captured one."""
    total = str(total)
    unit = {
        'amount': {'value': unit_value if unit_value is not None else total,
                   'currency_code': unit_currency},
    }
    if custom_id:
        unit['custom_id'] = number if custom_id is True else custom_id
    if invoice_id:
        unit['invoice_id'] = number if invoice_id is True else invoice_id
    if merchant:
        unit['payee'] = {'merchant_id': merchant}
    if status == 'COMPLETED' and captures is None:
        captures = [{'id': capture_id, 'status': capture_status,
                     'amount': {'value': capture_value if capture_value is not None else total,
                                'currency_code': capture_currency}}]
    if captures is not None:
        unit['payments'] = {'captures': captures}
    units = [unit] + [dict(unit) for _ in range(extra_units)]
    return {'id': pid, 'status': status, 'payer': {'email_address': 'payer@example.com'},
            'purchase_units': units}


class CheckoutMixin:
    """A signed-in customer with an address, plus helpers that drive the real
    endpoints (create_pending -> begin -> attach -> confirm)."""

    def setUp(self):
        self.user = User.objects.create_user(username='kit@example.com', password=PASSWORD)
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.client.force_login(self.user)
        self.address = Address.objects.create(customer=self.user, **_address_fields())
        self._n = 0

    # -- fixtures --------------------------------------------------------
    def make_set(self, price='80.10'):
        self._n += 1
        cs = CompleteSet.objects.create(
            frame=_frame('KIT-%s-%d' % (uuid.uuid4().hex[:8], self._n), Decimal(price)))
        self.user.shopping_cart.eyeglasses_set.add(cs)
        return cs

    def pending(self, *sets, version=2, **extra):
        sets = sets or (self.make_set(),)
        body = {'complete_set_ids': [cs.id for cs in sets], 'address_id': self.address.id,
                'shipping_method': 'Priority Shipping', 'country': 'United States', 'email': ''}
        if version is not None:
            body['paypal_checkout_version'] = version
        body.update(extra)
        res = self.client.post('/api/order/create_pending', body, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def begin(self, order_id, attempt_id=None, client=None, path='begin_paypal_attempt', **extra):
        attempt_id = attempt_id or str(uuid.uuid4())
        res = (client or self.client).post(
            '/api/order/' + path, {'order_id': order_id, 'attempt_id': attempt_id, **extra},
            format='json')
        return attempt_id, res

    def attach(self, order_id, attempt_id, pid='PP-TEST-1', client=None, paypal=None,
               path='attach_paypal_order'):
        body = {'order_id': order_id, 'paypal_order_id': pid}
        if attempt_id is not None:
            body['attempt_id'] = attempt_id
        with mock.patch(FETCH, return_value=paypal):
            return (client or self.client).post('/api/order/' + path, body, format='json')

    def confirm(self, order_id, pid, paypal, client=None, path='confirm_payment'):
        with mock.patch(FETCH, return_value=paypal):
            return (client or self.client).post(
                '/api/order/' + path, {'order_id': order_id, 'paypal_order_id': pid},
                format='json')

    # -- guest -----------------------------------------------------------
    def guest_client(self):
        client = APIClient()
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        return client

    def guest_pending(self, client, version=2, price='80.10'):
        self._n += 1
        frame = _frame('KG-%s-%d' % (uuid.uuid4().hex[:8], self._n), Decimal(price))
        created = client.post('/api/order/createcompleteset',
                              {'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        cs_id = created.data['id']
        client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs_id},
                    format='json')
        body = {'complete_set_ids': [cs_id], 'email': 'guest@example.com',
                'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
                'country': 'United States'}
        if version is not None:
            body['paypal_checkout_version'] = version
        res = client.post('/api/order/create_pending_guest', body, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        return res.data

    def order(self, pk):
        return OrderInfo.objects.get(pk=pk)


class CheckoutBase(CheckoutMixin, TestCase):
    pass
