"""Review system: eligibility, uniqueness, moderation, resubmission,
invitations (idempotency, token security), API permissions."""
import re
from datetime import timedelta
from io import StringIO

from django.contrib.admin.sites import site as admin_site
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from General.models import Address
from Order.models import CompleteSet, OrderInfo, OrderStatusEvent
from Order.tests import _frame
from Product.models import ProductReview

from .admin import ProductReviewAdmin, ProductReviewAdminForm
from .invites import hash_token, optout_token, send_invite_for_order
from .models import ReviewInvite, ReviewInviteOptOut

User = get_user_model()

GOOD = {'rating': 5, 'title': 'Love these frames', 'content': 'Light, comfortable and the color is exactly as pictured.'}

_seq = [0]


def _client():
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    return c


def make_order(frame, *, customer=None, email='buyer@example.com', status='DELIVERED', paid=True,
               delivered_days_ago=None, full_name='Jamie Rivera'):
    _seq[0] += 1
    address = Address.objects.create(customer=customer, full_name=full_name, phone='1', address='1 Main',
                                     city='X', province_state='ON', country='Canada', post_code='A1A1A1')
    order = OrderInfo.objects.create(
        email=email, customer=customer, order_number=f'ELW-T{_seq[0]:04d}', refound_amount=0, comment='',
        payment_status='PAID' if paid else 'UNPAID', order_status='PROCESSING', address=address)
    item = CompleteSet.objects.create(order=order, frame=frame)
    if status != 'PROCESSING':
        order.order_status = status
        order.save()
    if delivered_days_ago is not None:
        OrderStatusEvent.objects.filter(order=order, status__in=['DELIVERED', 'COMPLETE']).update(
            created_at=timezone.now() - timedelta(days=delivered_days_ago))
    return order, item


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.frame = _frame('RV-1-BLK', '30.00')
        self.product = self.frame.product
        self.product.name = 'Maddox'
        self.product.save()
        self.user = User.objects.create_user(username='ann@example.com', email='ann@example.com', password='x',
                                             first_name='Ann', last_name='Lee')
        self.other = User.objects.create_user(username='bob@example.com', email='bob@example.com', password='x')
        self.c = _client()
        mail.outbox = []

    def login(self, user=None):
        self.c.force_login(user or self.user)

    def submit(self, model=None, data=None):
        return self.c.post(f'/api/reviews/product/{model or self.product.model_number}', data or GOOD, format='json')

    def elig(self):
        return self.c.get(f'/api/reviews/eligibility/{self.product.model_number}').json()


class EligibilityTests(Base):
    def test_anonymous_must_log_in(self):
        self.assertEqual(self.elig()['reason'], 'login_required')
        self.assertEqual(self.submit().status_code, 401)

    def test_not_purchased(self):
        self.login()
        self.assertEqual(self.elig(), {**self.elig(), 'eligible': False, 'reason': 'not_purchased'})
        self.assertEqual(self.submit().status_code, 403)

    def test_paid_but_not_delivered(self):
        make_order(self.frame, customer=self.user, status='SHIPPED')
        self.login()
        self.assertEqual(self.elig()['reason'], 'not_delivered')
        self.assertEqual(self.submit().status_code, 403)

    def test_unpaid_or_refunded_orders_do_not_count(self):
        make_order(self.frame, customer=self.user, status='DELIVERED', paid=False)
        make_order(self.frame, customer=self.user, status='REFUND')
        self.login()
        self.assertEqual(self.elig()['reason'], 'not_purchased')

    def test_guest_order_with_same_email_does_not_count_for_account(self):
        make_order(self.frame, customer=None, email='ann@example.com')
        self.login()
        self.assertFalse(self.elig()['eligible'])

    def test_delivered_and_complete_qualify(self):
        for status in ('DELIVERED', 'COMPLETE'):
            ProductReview.objects.all().delete()
            CompleteSet.objects.all().delete()
            make_order(self.frame, customer=self.user, status=status)
            self.login()
            data = self.elig()
            self.assertTrue(data['eligible'], status)
            self.assertEqual(data['reason'], 'ok')

    def test_other_colour_of_same_model_qualifies(self):
        from Product.models import ProductInstance
        red = ProductInstance.objects.create(product=self.product, sku='RV-1-RED', price='30.00',
                                             color_base_name='red', color_display_name='Red')
        make_order(red, customer=self.user)
        self.login()
        self.assertTrue(self.elig()['eligible'])


class SubmitAndModerationTests(Base):
    def setUp(self):
        super().setUp()
        self.order, self.item = make_order(self.frame, customer=self.user)
        self.login()

    def product_api(self):
        return _client().get(f'/api/products/{self.product.model_number}/').json()['productReview']

    def test_new_review_is_pending_verified_and_linked(self):
        res = self.submit()
        self.assertEqual(res.status_code, 201)
        body = res.json()['review']
        self.assertEqual(body['status'], 'pending')
        r = ProductReview.objects.get()
        self.assertTrue(r.verified_buyer)
        self.assertEqual((r.customer, r.order, r.order_item), (self.user, self.order, self.item))
        self.assertEqual(r.display_name, 'Ann L.')
        self.assertFalse(r.online)

    def test_only_approved_reviews_are_public(self):
        self.submit()
        r = ProductReview.objects.get()
        self.assertEqual(self.product_api(), [])
        self.assertEqual(_client().get(f'/api/reviews/product/{self.product.model_number}').json()['count'], 0)
        r.status = 'approved'
        r.save()
        public = self.product_api()
        self.assertEqual(len(public), 1)
        self.assertEqual(public[0]['author'], 'Ann L.')
        self.assertTrue(public[0]['verified_buyer'])
        self.assertEqual(public[0]['variant'], 'Black')
        self.assertNotIn('reviewer_email', public[0])
        summary = _client().get(f'/api/reviews/product/{self.product.model_number}').json()
        self.assertEqual((summary['count'], summary['average']), (1, 5))
        r.status = 'rejected'
        r.rejection_reason = 'Off topic'
        r.save()
        self.assertEqual(self.product_api(), [])

    def test_one_review_per_customer_and_product(self):
        make_order(self.frame, customer=self.user)  # bought it twice
        self.submit()
        res = self.submit(data={**GOOD, 'rating': 3})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ProductReview.objects.count(), 1)
        self.assertEqual(ProductReview.objects.get().rating, 3)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductReview.objects.create(product=self.product, customer=self.user, verified_buyer=True,
                                         title='dup', content='dup', rating=1)

    def test_rejection_reason_shown_to_author_and_resubmit_goes_back_to_pending(self):
        self.submit()
        r = ProductReview.objects.get()
        r.status, r.rejection_reason = 'rejected', 'Please describe the frame, not the delivery.'
        r.save()
        mine = self.c.get('/api/reviews/mine').json()['reviews'][0]
        self.assertEqual(mine['status'], 'rejected')
        self.assertEqual(mine['rejection_reason'], 'Please describe the frame, not the delivery.')
        res = self.submit(data={**GOOD, 'content': 'The frame itself is light and sits well on my nose.'})
        self.assertEqual(res.json()['review']['status'], 'pending')
        r.refresh_from_db()
        self.assertEqual((r.status, r.rejection_reason), ('pending', ''))

    def test_editing_an_approved_review_needs_new_approval_but_identical_save_does_not(self):
        self.submit()
        r = ProductReview.objects.get()
        r.status = 'approved'
        r.save()
        res = self.submit()  # same text
        self.assertFalse(res.json()['changed'])
        r.refresh_from_db()
        self.assertEqual(r.status, 'approved')
        self.submit(data={**GOOD, 'rating': 4})
        r.refresh_from_db()
        self.assertEqual(r.status, 'pending')
        self.assertFalse(r.online)

    def test_validation(self):
        cases = [
            ({**GOOD, 'rating': 0}, 'rating'),
            ({**GOOD, 'rating': None}, 'rating'),
            ({**GOOD, 'title': ''}, 'title'),
            ({**GOOD, 'content': 'too short'}, 'content'),
            ({**GOOD, 'content': 'x' * 2001}, 'content'),
            ({**GOOD, 'content': 'Great deal, see https://spam.example now!!'}, 'content'),
            ({**GOOD, 'content': 'Buy cheap frames at cheap-glasses.shop today ok'}, 'content'),
            ({**GOOD, 'content': 'Write to me at spam@example.com for more info'}, 'content'),
            ({**GOOD, 'title': 'www.spam.com'}, 'title'),
            ({**GOOD, 'content': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}, 'content'),
        ]
        for data, field in cases:
            res = self.submit(data=data)
            self.assertEqual(res.status_code, 400, data)
            self.assertIn(field, res.json()['fields'], data)
        self.assertEqual(ProductReview.objects.count(), 0)

    def test_html_is_stripped(self):
        self.submit(data={**GOOD, 'title': '<b>Great</b> fit', 'content': '<script>x</script>Really comfortable frames, '
                                                                            'I wear them all day.'})
        r = ProductReview.objects.get()
        self.assertEqual(r.title, 'Great fit')
        self.assertNotIn('<', r.content)

    def test_submissions_are_rate_limited(self):
        codes = [self.submit(data={**GOOD, 'rating': 1 + i % 5}).status_code for i in range(11)]
        self.assertEqual(codes[-1], 429)
        self.assertNotIn(429, codes[:10])

    def test_my_reviews_lists_own_reviews_and_waiting_products(self):
        other_frame = _frame('RV-2-BLK', '30.00')
        make_order(other_frame, customer=self.user)
        self.submit()
        data = self.c.get('/api/reviews/mine').json()
        self.assertEqual([r['product']['model_number'] for r in data['reviews']], ['RV-1-BLK'])
        self.assertEqual([a['product']['model_number'] for a in data['awaiting']], ['RV-2-BLK'])
        # Another customer sees none of it.
        self.c.force_login(self.other)
        self.assertEqual(self.c.get('/api/reviews/mine').json(), {'reviews': [], 'awaiting': []})

    def test_my_reviews_requires_login(self):
        self.assertIn(_client().get('/api/reviews/mine').status_code, (401, 403))

    def test_eligibility_returns_own_review_for_editing(self):
        self.submit()
        data = self.elig()
        self.assertEqual(data['reason'], 'already_reviewed')
        self.assertEqual(data['review']['title'], GOOD['title'])


class AdminTests(Base):
    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_superuser(username='staff@example.com', email='staff@example.com',
                                                   password='x')
        _, item = make_order(self.frame, customer=self.user)
        self.review = ProductReview.objects.create(product=self.product, customer=self.user, verified_buyer=True,
                                                   order_item=item, title='t', content='c' * 30, rating=4)
        self.admin = ProductReviewAdmin(ProductReview, admin_site)

    def _request(self, data=None):
        req = RequestFactory().post('/', data or {})
        req.user = self.staff
        req._messages = type('M', (), {'add': lambda *a, **k: None})()
        return req

    def test_reject_without_reason_is_refused_in_the_form(self):
        form = ProductReviewAdminForm(instance=self.review, data={
            'status': 'rejected', 'rejection_reason': '', 'product': self.product.pk, 'rating': 4,
            'title': 't', 'content': 'c' * 30, 'display_name': ''})
        self.assertFalse(form.is_valid())
        self.assertIn('rejection_reason', form.errors)

    def test_bulk_reject_asks_for_reason_then_records_moderator(self):
        qs = ProductReview.objects.all()
        res = self.admin.reject_reviews(self._request(), qs)
        self.assertEqual(res.status_code, 200)  # intermediate page
        res = self.admin.reject_reviews(self._request({'apply': '1', 'rejection_reason': ''}), qs)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, 'pending')  # empty reason refused
        self.admin.reject_reviews(self._request({'apply': '1', 'rejection_reason': 'Not about the frame.'}), qs)
        self.review.refresh_from_db()
        self.assertEqual((self.review.status, self.review.rejection_reason, self.review.moderated_by),
                         ('rejected', 'Not about the frame.', self.staff))
        self.assertIsNotNone(self.review.moderated_at)

    def test_bulk_approve_publishes(self):
        self.admin.approve_reviews(self._request(), ProductReview.objects.all())
        self.review.refresh_from_db()
        self.assertEqual((self.review.status, self.review.online, self.review.moderated_by),
                         ('approved', True, self.staff))

    def test_changelist_and_reject_page_render(self):
        c = _client()
        c.force_login(self.staff)
        res = c.get('/admin/Product/productreview/?status__exact=pending')
        self.assertEqual(res.status_code, 200)
        res = c.post('/admin/Product/productreview/', {'action': 'reject_reviews', '_selected_action': [self.review.pk]})
        self.assertContains(res, 'Reason (shown to the customer)')


@override_settings(REVIEW_INVITE_DELAY_DAYS=7, REVIEW_INVITE_MAX_AGE_DAYS=30, REVIEW_INVITE_LINK_DAYS=90,
                   SITE_BASE_URL='https://www.eyelovewear.com')
class InviteTests(Base):
    def run_cmd(self, *args):
        out = StringIO()
        call_command('send_review_invites', *args, stdout=out)
        return out.getvalue()

    def invites(self):
        return [m for m in mail.outbox if 'review' in m.body.lower() and '/review/invite/' in m.body]

    def token_from(self, message):
        return re.search(r'/review/invite/([A-Za-z0-9_-]+)', message.body).group(1)

    def test_due_after_delay_and_sent_only_once(self):
        make_order(self.frame, customer=self.user, delivered_days_ago=3)   # too early
        o2, _ = make_order(self.frame, customer=self.user, email='ann@example.com', delivered_days_ago=8)
        make_order(self.frame, customer=self.user, delivered_days_ago=60)  # too old
        make_order(self.frame, customer=self.user, status='SHIPPED')
        mail.outbox = []
        self.run_cmd()
        self.assertEqual(len(self.invites()), 1)
        self.assertEqual(self.invites()[0].to, ['ann@example.com'])
        self.run_cmd()
        self.run_cmd('--days', '0')  # the early one becomes due, o2 not again
        self.assertEqual(len(self.invites()), 2)
        self.assertEqual(ReviewInvite.objects.get(order=o2).status, 'sent')
        self.assertEqual(send_invite_for_order(o2), 'already')

    def test_email_content(self):
        make_order(self.frame, customer=self.user, delivered_days_ago=8)
        mail.outbox = []
        self.run_cmd()
        msg = self.invites()[0]
        html = msg.alternatives[0][0]
        self.assertIn('Maddox', msg.subject)
        self.assertIn('https://www.eyelovewear.com/review/invite/', html)
        self.assertIn('/review/unsubscribe/', html)
        self.assertIn('List-Unsubscribe', msg.extra_headers)

    def test_token_is_only_stored_hashed(self):
        make_order(self.frame, customer=self.user, delivered_days_ago=8)
        mail.outbox = []
        self.run_cmd()
        raw = self.token_from(self.invites()[0])
        invite = ReviewInvite.objects.get()
        self.assertGreaterEqual(len(raw), 40)
        self.assertEqual(invite.token_hash, hash_token(raw))
        self.assertNotIn(raw, invite.token_hash)

    def _sent_token(self, **kw):
        order, item = make_order(self.frame, delivered_days_ago=8, **kw)
        mail.outbox = []
        self.assertEqual(send_invite_for_order(order), 'sent')
        return order, item, self.token_from(self.invites()[0])

    def test_guest_can_review_through_the_link(self):
        order, item, token = self._sent_token(customer=None, email='Guest@Example.com', full_name='Sam Park')
        c = _client()
        data = c.get(f'/api/reviews/invite/{token}').json()
        self.assertEqual([i['order_item_id'] for i in data['items']], [item.id])
        res = c.post(f'/api/reviews/invite/{token}', {**GOOD, 'order_item': item.id}, format='json')
        self.assertEqual(res.status_code, 201)
        r = ProductReview.objects.get()
        self.assertEqual((r.customer, r.reviewer_email, r.status, r.verified_buyer, r.display_name),
                         (None, 'guest@example.com', 'pending', True, 'Sam P.'))
        # Editing through the same link updates the same review.
        c.post(f'/api/reviews/invite/{token}', {**GOOD, 'rating': 2, 'order_item': item.id}, format='json')
        self.assertEqual(ProductReview.objects.get().rating, 2)
        self.assertIsNotNone(ReviewInvite.objects.get().used_at)

    def test_link_for_account_order_files_review_under_the_account(self):
        order, item, token = self._sent_token(customer=self.user, email='ann@example.com')
        _client().post(f'/api/reviews/invite/{token}', {**GOOD, 'order_item': item.id}, format='json')
        self.assertEqual(ProductReview.objects.get().customer, self.user)

    def test_bad_expired_and_foreign_tokens(self):
        order, item, token = self._sent_token(customer=None)
        c = _client()
        self.assertEqual(c.get('/api/reviews/invite/' + 'x' * 43).status_code, 404)
        bad_char = 'B' if token[-1] == 'A' else 'A'
        self.assertEqual(c.get(f'/api/reviews/invite/{token[:-1] + bad_char}').status_code, 404)
        # An item of another order can't be reviewed with this link.
        other_order, other_item = make_order(_frame('RV-9-BLK', '30.00'), customer=None, email='x@example.com')
        res = c.post(f'/api/reviews/invite/{token}', {**GOOD, 'order_item': other_item.id}, format='json')
        self.assertEqual(res.status_code, 404)
        # Refunded order: link stops working.
        order.order_status = 'REFUND'
        order.save()
        self.assertEqual(c.get(f'/api/reviews/invite/{token}').status_code, 404)
        order.order_status = 'DELIVERED'
        order.save()
        ReviewInvite.objects.update(sent_at=timezone.now() - timedelta(days=91))
        self.assertEqual(c.get(f'/api/reviews/invite/{token}').status_code, 404)

    def test_opt_out_is_respected(self):
        make_order(self.frame, customer=None, email='quiet@example.com', delivered_days_ago=8)
        res = _client().post('/api/reviews/unsubscribe', {'token': optout_token('Quiet@example.com')}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(_client().post('/api/reviews/unsubscribe', {'token': 'forged:token'},
                                        format='json').status_code, 400)
        mail.outbox = []
        self.run_cmd()
        self.assertEqual(self.invites(), [])
        self.assertEqual(ReviewInvite.objects.get().skip_reason, 'opted_out')
        self.assertTrue(ReviewInviteOptOut.objects.filter(email='quiet@example.com').exists())

    def test_already_reviewed_order_is_skipped(self):
        order, item = make_order(self.frame, customer=self.user, delivered_days_ago=8)
        self.login()
        self.submit()
        mail.outbox = []
        self.run_cmd()
        self.assertEqual(self.invites(), [])
        self.assertEqual(ReviewInvite.objects.get().skip_reason, 'nothing_to_review')

    def test_send_failure_is_retried(self):
        from unittest import mock
        order, _ = make_order(self.frame, customer=self.user, delivered_days_ago=8)
        with mock.patch('django.core.mail.EmailMultiAlternatives.send', side_effect=OSError('smtp down')), \
                self.assertLogs('Review.invites', 'ERROR'):
            self.run_cmd()
        inv = ReviewInvite.objects.get()
        self.assertEqual((inv.status, inv.attempts), ('failed', 1))
        mail.outbox = []
        self.run_cmd()
        self.assertEqual(len(self.invites()), 1)
        self.assertEqual(ReviewInvite.objects.get().status, 'sent')

    def test_dry_run_sends_nothing(self):
        make_order(self.frame, customer=self.user, delivered_days_ago=8)
        mail.outbox = []
        out = self.run_cmd('--dry-run')
        self.assertIn('dry-run=1', out)
        self.assertEqual(self.invites(), [])
        self.assertFalse(ReviewInvite.objects.exists())

    def test_guest_review_moves_to_new_account(self):
        order, item, token = self._sent_token(customer=None, email='new@example.com')
        _client().post(f'/api/reviews/invite/{token}', {**GOOD, 'order_item': item.id}, format='json')
        res = _client().post('/api/user/create_from_guest', {
            'email': 'new@example.com', 'password': 'S3cure-pass-123', 'order_number': order.order_number},
            format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(ProductReview.objects.get().customer.username, 'new@example.com')
