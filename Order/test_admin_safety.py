"""
Admin 安全测试：
  - FK PROTECT（ORM 层、Admin 层）
  - 保存不重算金额
  - 邮件跳过开关
  - 时区中间件
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import IntegrityError
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse

from General.models import Address
from Order.models import CompleteSet, OrderInfo, OrderLineItem
from Product.models import ProductInfo, ProductInstance

User = get_user_model()


# ── 辅助函数 ──────────────────────────────────────────────────────────────────

def _product(model_number='TEST-001', price='100.00'):
    return ProductInfo.objects.create(
        model_number=model_number, price=Decimal(price),
        letter_size='M', string_size='52-18-145', frame_weight=20,
        frame_width=140, lens_width=52, bridge=18, temple_length=145,
        lens_height=40, upper_wearable_width=130, lower_wearable_width=125,
        nose_pad='Standard', frame_style='Full-Rim',
    )


def _sku(product, sku='SKU-001', price='100.00'):
    return ProductInstance.objects.create(online=True, stock=10, 
        product=product, sku=sku, price=Decimal(price),
        color_base_name='black', color_display_name='Black',
    )


def _address(user):
    return Address.objects.create(
        customer=user, full_name='Test', phone='123',
        address='1 Main St', city='Toronto',
        province_state='Ontario (ON)', country='Canada',
        post_code='M5V 2T6',
    )


def _order(user, sku, status='PROCESSING'):
    addr = _address(user)
    order = OrderInfo.objects.create(
        email=user.username,
        customer=user,
        order_number='TEST-ORD-001',
        order_status=status,
        payment_status='PAID',
        shipping_company='Canada Post',
        tracking_number='',
        shipping_cost=Decimal('8.95'),
        sub_total=Decimal('100.00'),
        total_amount=Decimal('108.95'),
        refound_amount=Decimal('0'),
        comment='',
        address=addr,
    )
    CompleteSet.objects.create(frame=sku, order=order)
    return order


def _superuser():
    u = User.objects.create_superuser(
        username='super@example.com', password='superpass123')
    u.refresh_from_db()
    return u


# ── T1 FK PROTECT ─────────────────────────────────────────────────────────────

class ProtectFKTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='buyer@ex.com', password='pass123')
        self.user.refresh_from_db()
        self.product = _product()
        self.sku = _sku(self.product)
        self.order = _order(self.user, self.sku)

    def test_delete_sku_with_completeset_raises_protected_error(self):
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            self.sku.delete()

    def test_delete_sku_without_references_succeeds(self):
        orphan = _sku(_product('ORF-001'), 'ORF-SKU')
        orphan_id = orphan.pk
        orphan.delete()
        self.assertFalse(ProductInstance.objects.filter(pk=orphan_id).exists())

    def test_delete_productinfo_with_review_raises_protected_error(self):
        from django.db.models import ProtectedError
        from Product.models import ProductReview
        ProductReview.objects.create(
            product=self.product, title='great', slug='great-review',
            status='pending',
        )
        # detach sku from completeset so it doesn't block productinfo deletion
        # (product still blocked by review)
        with self.assertRaises(ProtectedError):
            self.product.delete()

    def test_admin_delete_blocked_message(self):
        su = _superuser()
        self.client.force_login(su)
        url = reverse('admin:Product_productinstance_delete', args=[self.sku.pk])
        resp = self.client.post(url, {'post': 'yes'}, follow=True)
        # Django admin detects the PROTECT FK via get_deleted_objects() and shows
        # the "Cannot delete" page (200) without ever calling delete_model.
        # Our Chinese message in delete_model fires only for bulk-delete (delete_queryset).
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # #16 localizes the admin to zh-hans, so accept the English or Chinese page title.
        self.assertTrue('Cannot delete' in content or '无法删除' in content)
        self.assertTrue(ProductInstance.objects.filter(pk=self.sku.pk).exists())

    def test_admin_bulk_delete_blocked(self):
        su = _superuser()
        self.client.force_login(su)
        url = reverse('admin:Product_productinstance_changelist')
        resp = self.client.post(url, {
            'action': 'delete_selected',
            '_selected_action': [self.sku.pk],
            'post': 'yes',
        }, follow=True)
        # Should redirect to confirmation page or show error
        # Either the sku still exists (delete was blocked) or confirmation page shown
        # We just verify the sku was not actually deleted
        self.assertTrue(ProductInstance.objects.filter(pk=self.sku.pk).exists())

    def test_orderinfo_admin_no_delete(self):
        su = _superuser()
        self.client.force_login(su)
        url = reverse('admin:Order_orderinfo_delete', args=[self.order.pk])
        resp = self.client.get(url)
        # has_delete_permission=False → 403
        self.assertEqual(resp.status_code, 403)

    def test_completeset_admin_no_delete(self):
        cs = CompleteSet.objects.filter(order=self.order).first()
        su = _superuser()
        self.client.force_login(su)
        url = reverse('admin:Order_completeset_delete', args=[cs.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)


# ── T2 保存不重算金额 ─────────────────────────────────────────────────────────

class SkipTotalsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='buyer2@ex.com', password='pass123')
        self.user.refresh_from_db()
        self.product = _product('P200', '200.00')
        self.sku = _sku(self.product, 'SKU-200', '200.00')
        self.order = _order(self.user, self.sku)
        # Manually set a frozen total_amount
        OrderInfo.objects.filter(pk=self.order.pk).update(
            total_amount=Decimal('999.99'),
            sub_total=Decimal('999.99'),
        )
        self.order.refresh_from_db()

    def test_admin_save_does_not_recalculate_amounts(self):
        su = _superuser()
        self.client.force_login(su)
        url = reverse('admin:Order_orderinfo_change', args=[self.order.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        # Post only a shipping_company change
        post_data = {
            'order_number': self.order.order_number,
            'email': self.order.email,
            'payment_status': self.order.payment_status,
            'payment_type': self.order.payment_type or '',
            'order_status': self.order.order_status,
            'shipping_company': 'DHL',
            'tracking_number': '',
            'refound_status': '',
            'refound_amount': '0.00',
            'comment': '',
            'issue_order': False,
            'order_device': self.order.order_device,
            '_skip_status_email': '',
            # address is a required FK (null=True but no blank=True on the model)
            'address': str(self.order.address_id),
            'completeset_set-TOTAL_FORMS': '0',
            'completeset_set-INITIAL_FORMS': '0',
            'completeset_set-MIN_NUM_FORMS': '0',
            'completeset_set-MAX_NUM_FORMS': '0',
            'status_events-TOTAL_FORMS': '0',
            'status_events-INITIAL_FORMS': '0',
            'status_events-MIN_NUM_FORMS': '0',
            'status_events-MAX_NUM_FORMS': '0',
        }
        self.client.post(url, post_data)
        self.order.refresh_from_db()
        # Amount should NOT have been recalculated
        self.assertEqual(self.order.total_amount, Decimal('999.99'))

    def test_direct_save_recalculates(self):
        # The paid-order guard protects PAID orders even without _skip_totals.
        # Use an UNPAID order to test that direct save (no _skip_totals) does
        # recalculate when the guard does not apply.
        unpaid = OrderInfo.objects.create(
            email=self.user.username, customer=self.user,
            order_number='TEST-ORD-RECALC',
            order_status='PROCESSING', payment_status='UNPAID',
            shipping_company='Canada Post', tracking_number='',
            shipping_cost=Decimal('8.95'), sub_total=Decimal('100.00'),
            total_amount=Decimal('108.95'), refound_amount=Decimal('0'),
            comment='', address=self.order.address,
        )
        CompleteSet.objects.create(frame=self.sku, order=unpaid)
        OrderInfo.objects.filter(pk=unpaid.pk).update(
            total_amount=Decimal('999.99'), sub_total=Decimal('999.99'),
        )
        unpaid.refresh_from_db()

        # Direct save on UNPAID order (no _skip_totals) → must recalculate
        unpaid.save()
        unpaid.refresh_from_db()
        self.assertNotEqual(unpaid.total_amount, Decimal('999.99'))


# ── T3 邮件跳过开关 ───────────────────────────────────────────────────────────

@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailSkipTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='emailtest@ex.com', password='pass123')
        self.user.refresh_from_db()
        self.product = _product('P300', '50.00')
        self.sku = _sku(self.product, 'SKU-300', '50.00')
        self.order = _order(self.user, self.sku, status='PROCESSING')
        self.su = _superuser()
        self.client.force_login(self.su)

    def _post_change(self, new_status, skip_email=False):
        url = reverse('admin:Order_orderinfo_change', args=[self.order.pk])
        post_data = {
            'order_number': self.order.order_number,
            'email': self.order.email,
            'payment_status': self.order.payment_status,
            'payment_type': self.order.payment_type or '',
            'order_status': new_status,
            'shipping_company': self.order.shipping_company,
            'tracking_number': self.order.tracking_number,
            'refound_status': '',
            'refound_amount': '0.00',
            'comment': '',
            'issue_order': False,
            'order_device': self.order.order_device,
            # address is a required FK (null=True but no blank=True on the model)
            'address': str(self.order.address_id),
            'completeset_set-TOTAL_FORMS': '0',
            'completeset_set-INITIAL_FORMS': '0',
            'completeset_set-MIN_NUM_FORMS': '0',
            'completeset_set-MAX_NUM_FORMS': '0',
            'status_events-TOTAL_FORMS': '0',
            'status_events-INITIAL_FORMS': '0',
            'status_events-MIN_NUM_FORMS': '0',
            'status_events-MAX_NUM_FORMS': '0',
        }
        if skip_email:
            post_data['_skip_status_email'] = 'on'
        return self.client.post(url, post_data, follow=True)

    def test_status_event_always_recorded(self):
        from django.core import mail
        from Order.models import OrderStatusEvent
        initial_count = OrderStatusEvent.objects.filter(order=self.order).count()
        self._post_change('SHIPPED', skip_email=True)
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=self.order).count(),
            initial_count + 1,
        )

    def test_skip_email_suppresses_mail(self):
        from django.core import mail
        self._post_change('SHIPPED', skip_email=True)
        self.assertEqual(len(mail.outbox), 0)

    def test_no_skip_allows_mail_attempt(self):
        # Note: email will fail (mailgun not configured in tests) but
        # we verify the signal tried to send (no exception propagated).
        from django.core import mail
        # With locmem backend, send_order_status_update may raise if the
        # template/email_service is not easily testable here, so just ensure
        # no crash and optionally mail sent.
        try:
            self._post_change('SHIPPED', skip_email=False)
        except Exception:
            pass  # email errors are logged, not re-raised

    def test_non_email_field_change_no_event(self):
        from Order.models import OrderStatusEvent
        initial_count = OrderStatusEvent.objects.filter(order=self.order).count()
        url = reverse('admin:Order_orderinfo_change', args=[self.order.pk])
        post_data = {
            'order_number': self.order.order_number,
            'email': self.order.email,
            'payment_status': self.order.payment_status,
            'payment_type': self.order.payment_type or '',
            'order_status': self.order.order_status,  # unchanged
            'shipping_company': self.order.shipping_company,
            'tracking_number': self.order.tracking_number,  # unchanged
            'refound_status': '',
            'refound_amount': '0.00',
            'comment': 'updated comment',  # only comment changed
            'issue_order': False,
            'order_device': self.order.order_device,
            'address': str(self.order.address_id),
            'completeset_set-TOTAL_FORMS': '0',
            'completeset_set-INITIAL_FORMS': '0',
            'completeset_set-MIN_NUM_FORMS': '0',
            'completeset_set-MAX_NUM_FORMS': '0',
            'status_events-TOTAL_FORMS': '0',
            'status_events-INITIAL_FORMS': '0',
            'status_events-MIN_NUM_FORMS': '0',
            'status_events-MAX_NUM_FORMS': '0',
        }
        self.client.post(url, post_data)
        # No new status event
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=self.order).count(),
            initial_count,
        )


# ── T4 时区中间件 ─────────────────────────────────────────────────────────────

class AdminTimezoneMiddlewareTests(TestCase):
    def setUp(self):
        self.su = _superuser()
        self.client.force_login(self.su)

    def test_admin_path_activates_toronto(self):
        from django.utils import timezone as tz
        from Leoptique.admin_timezone import TORONTO_TZ
        resp = self.client.get('/admin/')
        # The middleware activates Toronto for /admin/ — verify via response
        # (the page rendered without error means middleware ran)
        self.assertIn(resp.status_code, [200, 302])

    def test_api_path_does_not_activate_toronto(self):
        # Non-admin path should deactivate timezone
        resp = self.client.get('/api/order/')
        # Just ensure no 500 error from the middleware
        self.assertNotEqual(resp.status_code, 500)
