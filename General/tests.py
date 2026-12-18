import importlib
import tempfile

from django.apps import apps
from django.test import TestCase, override_settings

from General.models import FAQ

_faq_migration = importlib.import_module('General.migrations.0013_seed_launch_faqs')
LAUNCH_FAQS = _faq_migration.LAUNCH_FAQS
seed_launch_faqs = _faq_migration.seed_launch_faqs


class LaunchFAQTests(TestCase):
    def test_seed_is_idempotent_and_matches_policy(self):
        titles = [title for _order, title, _content in LAUNCH_FAQS]
        self.assertEqual(
            list(FAQ.objects.filter(title__in=titles).values_list('title', flat=True)),
            titles,
        )

        by_title = {row.title: row.content for row in FAQ.objects.filter(title__in=titles)}
        shipping = by_title["How much is shipping?"]
        delivery = by_title["How long does delivery take?"]
        self.assertIn("Canada and the United States only", by_title["Where do you ship?"])
        self.assertIn("$69.00", shipping)
        self.assertIn("fewer than 3 pairs", shipping)
        self.assertIn("$8.95", shipping)
        self.assertIn("$24.95", shipping)
        self.assertIn("Canada only", shipping)
        self.assertIn("United States ship by Priority Shipping", shipping)
        self.assertIn("7–15", delivery)
        self.assertIn("5–10", delivery)
        self.assertIn("3–7", delivery)
        self.assertIn("6.00D", by_title["What is the maximum cylinder (CYL)?"])
        customs = by_title["Do US orders have a customs or import fee?"]
        self.assertIn("15%", customs)
        self.assertIn("$9.00", customs)
        self.assertIn("Canada do not include this fee", customs)
        payment = by_title["How can I pay?"]
        self.assertIn("PayPal", payment)
        self.assertIn("Pay Later", payment)
        self.assertIn("debit or credit card", payment)
        blob = "\n".join(by_title.values()).lower()
        self.assertNotIn("worldwide", blob)
        self.assertNotIn("virtual try-on", blob)
        self.assertNotIn("warranty", blob)

        seed_launch_faqs(apps, None)
        self.assertEqual(FAQ.objects.filter(title__in=titles).count(), len(titles))

        edited = FAQ.objects.get(title="Where do you ship?")
        edited.content = "Edited by staff."
        edited.save(update_fields=['content'])
        seed_launch_faqs(apps, None)
        edited.refresh_from_db()
        self.assertEqual(edited.content, "Edited by staff.")
        self.assertEqual(FAQ.objects.filter(title="Where do you ship?").count(), 1)

        FAQ.objects.filter(title="How can I pay?").delete()
        seed_launch_faqs(apps, None)
        self.assertEqual(
            FAQ.objects.get(title="How can I pay?").content,
            dict((title, content) for _order, title, content in LAUNCH_FAQS)["How can I pay?"],
        )

        response = self.client.get('/api/general/faq')
        self.assertEqual(response.status_code, 200)
        # Launch FAQs keep their order; later migrations (0016) append after them.
        self.assertEqual([row['title'] for row in response.json()][:len(titles)], titles)


class ContactFormTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_message_is_stored_for_staff(self):
        from rest_framework.test import APIClient
        from Customer.models import CustomerMessage
        res = APIClient().post('/api/general/contact', {
            'name': 'QA', 'email': 'QA@Example.com', 'order_number': 'ELW-1',
            'message': 'Where is my order?',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        msg = CustomerMessage.objects.get()
        self.assertIsNone(msg.customer)
        self.assertIn('qa@example.com', msg.content)
        self.assertIn('ELW-1', msg.content)
        self.assertIn('Where is my order?', msg.content)

    def test_requires_valid_email_and_message(self):
        from rest_framework.test import APIClient
        client = APIClient()
        self.assertEqual(client.post('/api/general/contact',
                                     {'email': 'nope', 'message': 'hi'}, format='json').status_code, 400)
        self.assertEqual(client.post('/api/general/contact',
                                     {'email': 'a@example.com', 'message': ''}, format='json').status_code, 400)

    def test_rate_limited_per_ip(self):
        from rest_framework.test import APIClient
        client = APIClient()
        body = {'email': 'a@example.com', 'message': 'hi'}
        for _ in range(5):
            self.assertEqual(client.post('/api/general/contact', body, format='json').status_code, 201)
        self.assertEqual(client.post('/api/general/contact', body, format='json').status_code, 429)


class ProductSearchFilterTests(TestCase):
    def test_search_sent_as_list_matches(self):
        import json
        from decimal import Decimal
        from rest_framework.test import APIClient
        from Product.models import ProductInfo, ProductInstance
        product = ProductInfo.objects.create(
            model_number='63027', name='Cosima', price=Decimal('35'), letter_size='M',
            string_size='50-18-140', frame_weight=15, frame_width=133, lens_width=50,
            bridge=18, temple_length=140, lens_height=42, upper_wearable_width=133,
            lower_wearable_width=137, nose_pad='Adjustable', frame_style='Full-Rim')
        ProductInstance.objects.create(product=product, sku='QA-SRCH-1', price=Decimal('35'),
                                       color_base_name='red', color_display_name='Red', online=True)
        client = APIClient()
        for search in (['cos'], 'cos', ['COSIMA']):
            res = client.get('/api/products/filter', {'filter': json.dumps({'Search': search})})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.data['total_count'], 1, search)
        res = client.get('/api/products/filter', {'filter': json.dumps({'Search': ['zzz']})})
        self.assertEqual(res.data['total_count'], 0)


_TINY_PNG = (
    b'\x89PNG\r\n\x1a\n'
    b'\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00'
    b'\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00'
    b'\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82'
)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ContentCardAPITest(TestCase):
    """GET /api/general/content_cards — placement filter, time window, sort, permissions."""

    def _make_card(self, placement='listing_banner', is_active=True,
                   start_at=None, end_at=None, sort_order=0, title='Test Card'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from General.models import ContentCard
        img = SimpleUploadedFile('x.png', _TINY_PNG, content_type='image/png')
        return ContentCard.objects.create(
            title=title, placement=placement, is_active=is_active,
            start_at=start_at, end_at=end_at, sort_order=sort_order, image=img)

    def test_active_card_no_window_is_returned(self):
        self._make_card()
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 1)

    def test_inactive_card_not_returned(self):
        self._make_card(is_active=False)
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 0)

    def test_card_before_start_not_returned(self):
        from django.utils import timezone
        from datetime import timedelta
        self._make_card(start_at=timezone.now() + timedelta(hours=1))
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(len(res.json()), 0)

    def test_card_after_end_not_returned(self):
        from django.utils import timezone
        from datetime import timedelta
        self._make_card(end_at=timezone.now() - timedelta(hours=1))
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(len(res.json()), 0)

    def test_card_in_window_is_returned(self):
        from django.utils import timezone
        from datetime import timedelta
        now = timezone.now()
        self._make_card(start_at=now - timedelta(hours=1), end_at=now + timedelta(hours=1))
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(len(res.json()), 1)

    def test_placement_filter_isolates_cards(self):
        self._make_card(placement='listing_banner', title='Banner')
        self._make_card(placement='mega_menu_promo', title='Mega')
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        self.assertEqual(len(res.json()), 1)
        self.assertEqual(res.json()[0]['title'], 'Banner')

    def test_category_banner_placements_are_isolated_from_shared_banner(self):
        # Sunglasses / clip-on have their own placements; the shared BOGO
        # listing_banner must never leak into them (and vice versa).
        self._make_card(placement='listing_banner', title='Shared')
        self._make_card(placement='listing_banner_sunglasses', title='Sun')
        self._make_card(placement='listing_banner_clipon', title='Clip')
        url = '/api/general/content_cards?placement='
        self.assertEqual([c['title'] for c in self.client.get(url + 'listing_banner').json()], ['Shared'])
        self.assertEqual([c['title'] for c in self.client.get(url + 'listing_banner_sunglasses').json()], ['Sun'])
        self.assertEqual([c['title'] for c in self.client.get(url + 'listing_banner_clipon').json()], ['Clip'])

    def test_category_banner_unset_returns_empty_not_shared(self):
        self._make_card(placement='listing_banner', title='Shared')
        for p in ('listing_banner_sunglasses', 'listing_banner_clipon'):
            self.assertEqual(self.client.get('/api/general/content_cards?placement=' + p).json(), [])

    def test_category_banner_placements_are_admin_choices(self):
        from General.models import ContentCard
        keys = [k for k, _ in ContentCard.PLACEMENT_CHOICES]
        self.assertIn('listing_banner_sunglasses', keys)
        self.assertIn('listing_banner_clipon', keys)
        self.assertIn('listing_banner', keys)
        card = self._make_card(placement='listing_banner_clipon')
        card.full_clean()  # valid choice (image blank check aside, placement ok)

    def test_unknown_placement_returns_empty_list(self):
        self._make_card(placement='listing_banner')
        res = self.client.get('/api/general/content_cards?placement=does_not_exist')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 0)

    def test_no_placement_returns_all_active_cards(self):
        self._make_card(placement='listing_banner', title='Banner')
        self._make_card(placement='mega_menu_promo', title='Mega')
        res = self.client.get('/api/general/content_cards')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 2)

    def test_sort_order_ascending(self):
        self._make_card(title='Second', sort_order=10)
        self._make_card(title='First', sort_order=1)
        res = self.client.get('/api/general/content_cards?placement=listing_banner')
        titles = [c['title'] for c in res.json()]
        self.assertEqual(titles, ['First', 'Second'])

    def test_response_does_not_expose_internal_fields(self):
        self._make_card()
        data = self.client.get('/api/general/content_cards?placement=listing_banner').json()[0]
        for field in ('is_active', 'start_at', 'end_at'):
            self.assertNotIn(field, data)

    def test_response_includes_link_label(self):
        from General.models import ContentCard
        from django.core.files.uploadedfile import SimpleUploadedFile
        img = SimpleUploadedFile('y.png', _TINY_PNG, content_type='image/png')
        ContentCard.objects.create(
            title='CTA Card', placement='listing_banner', link_label='Shop now', image=img)
        data = self.client.get('/api/general/content_cards?placement=listing_banner').json()[0]
        self.assertEqual(data['link_label'], 'Shop now')

    def test_anonymous_access_allowed(self):
        from rest_framework.test import APIClient
        res = APIClient().get('/api/general/content_cards')
        self.assertEqual(res.status_code, 200)


class Dec8FAQTests(TestCase):
    """Boss's four FAQs (migration 0016)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mod = importlib.import_module('General.migrations.0016_add_dec8_faqs')

    def test_migration_seeded_the_four_faqs_once(self):
        for _order, title, content in self.mod.DEC8_FAQS:
            rows = FAQ.objects.filter(title=title)
            self.assertEqual(rows.count(), 1, title)
            self.assertEqual(rows.get().content, content)
        # existing launch FAQs are still there
        self.assertTrue(FAQ.objects.filter(title="How can I pay?").exists())

    def test_shipping_answer_matches_live_rule(self):
        from Order.service.order_service import FREE_SHIPPING_MAX_PAIRS, FREE_SHIPPING_THRESHOLD
        content = FAQ.objects.get(title="Do you ship across the United States?").content
        self.assertIn(f"${FREE_SHIPPING_THRESHOLD:.0f}+", content)
        self.assertIn(f"up to {FREE_SHIPPING_MAX_PAIRS - 1} pairs", content)

    def test_rerun_is_idempotent(self):
        before = FAQ.objects.count()
        self.mod.add_faqs(apps, None)
        self.assertEqual(FAQ.objects.count(), before)

    def test_equivalent_existing_question_is_updated_not_duplicated(self):
        FAQ.objects.filter(title="What is your return policy?").delete()
        old = FAQ.objects.create(title="  what is your return policy ", content="old", sort_order=5)
        other = FAQ.objects.get(title="How can I pay?")
        self.mod.add_faqs(apps, None)
        self.assertEqual(FAQ.objects.filter(title__icontains="return policy").count(), 1)
        old.refresh_from_db()
        self.assertIn("30-Day Wear Test", old.content)
        self.assertEqual(old.sort_order, 5)
        other.refresh_from_db()
        self.assertEqual(other.content, "Checkout is through PayPal. You can pay with PayPal, Pay Later, or a "
                                        "debit or credit card.")

    def test_reverse_removes_only_seeded_rows(self):
        self.mod.remove_faqs(apps, None)
        for _order, title, _content in self.mod.DEC8_FAQS:
            self.assertFalse(FAQ.objects.filter(title=title).exists())
        self.assertTrue(FAQ.objects.filter(title="How can I pay?").exists())
        self.mod.add_faqs(apps, None)
        self.assertEqual(FAQ.objects.filter(title="What is your return policy?").count(), 1)

    def test_api_returns_them(self):
        data = self.client.get('/api/general/faq').json()
        titles = [f['title'] for f in data]
        self.assertIn("Do I need a valid prescription to order?", titles)
        self.assertIn("What is the Digital Relax lens for?", titles)


class SitemapStaticPagesTests(TestCase):
    def test_lowercase_faq_and_policy_pages_listed(self):
        body = self.client.get('/api/general/sitemap.xml').content.decode()
        for path in ('/faq', '/terms', '/privacy', '/return-policy',
                     '/shipping-policy', '/intellectual-property', '/pd-measure'):
            self.assertIn(f'{path}</loc>', body)
        self.assertNotIn('/FAQ</loc>', body)
