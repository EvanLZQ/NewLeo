import json
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient


def _make_product(model, price, created_at=None):
    from Product.models import ProductInfo, ProductInstance
    info = ProductInfo.objects.create(
        model_number=model, price=Decimal(price), letter_size='M',
        string_size='50-18-140', frame_weight=15, frame_width=133,
        lens_width=50, bridge=18, temple_length=140, lens_height=42,
        upper_wearable_width=133, lower_wearable_width=137,
        nose_pad='Adjustable', frame_style='Full-Rim')
    if created_at is not None:
        ProductInfo.objects.filter(pk=info.pk).update(created_at=created_at)
        info.refresh_from_db()
    ProductInstance.objects.create(
        product=info, sku=f'QA-SORT-{model}', price=Decimal(price),
        color_base_name='black', color_display_name='Black', online=True)
    return info


class FilterProductSortPriceTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        from django.utils import timezone
        now = timezone.now()
        cls.p_cheap  = _make_product('SORT-35', '35.00', now - timedelta(days=10))
        cls.p_mid    = _make_product('SORT-45', '45.00', now - timedelta(days=5))
        cls.p_pricey = _make_product('SORT-55', '55.00', now - timedelta(days=1))

    def _get(self, **params):
        return APIClient().get('/api/products/filter', params)

    # --- sort ---

    def test_price_asc(self):
        res = self._get(sort='price_asc')
        self.assertEqual(res.status_code, 200)
        prices = [float(p['price']) for p in res.data['results']]
        self.assertEqual(prices, sorted(prices))
        self.assertEqual(prices[0], 35.0)

    def test_price_desc(self):
        res = self._get(sort='price_desc')
        self.assertEqual(res.status_code, 200)
        prices = [float(p['price']) for p in res.data['results']]
        self.assertEqual(prices, sorted(prices, reverse=True))
        self.assertEqual(prices[0], 55.0)

    def test_newest(self):
        res = self._get(sort='newest')
        self.assertEqual(res.status_code, 200)
        model_numbers = [p['model_number'] for p in res.data['results']]
        self.assertEqual(model_numbers[0], 'SORT-55')

    def test_unknown_sort_ignored_no_error(self):
        res = self._get(sort='popularity')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 3)

    def test_no_sort_param_returns_all(self):
        res = self._get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 3)

    # --- price range ---

    def test_min_price(self):
        res = self._get(min_price='40')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 2)

    def test_max_price(self):
        res = self._get(max_price='50')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 2)

    def test_price_range(self):
        res = self._get(min_price='40', max_price='50')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 1)
        self.assertEqual(res.data['results'][0]['model_number'], 'SORT-45')

    def test_invalid_min_price_returns_400(self):
        res = self._get(min_price='cheap')
        self.assertEqual(res.status_code, 400)
        self.assertIn('min_price', res.data['error'])

    def test_invalid_max_price_returns_400(self):
        res = self._get(max_price='expensive')
        self.assertEqual(res.status_code, 400)
        self.assertIn('max_price', res.data['error'])

    def test_price_range_with_facet_filter(self):
        res = self._get(
            min_price='30', max_price='60',
            filter=json.dumps({'Search': 'SORT-45'}))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 1)

    def test_sort_and_price_range_combined(self):
        res = self._get(sort='price_desc', min_price='40')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 2)
        prices = [float(p['price']) for p in res.data['results']]
        self.assertEqual(prices, sorted(prices, reverse=True))

    def test_total_count_matches_filtered_results(self):
        res = self._get(min_price='40', max_price='50', number='1', page='1')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_count'], 1)
        self.assertEqual(res.data['total_pages'], 1)
