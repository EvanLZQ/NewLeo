"""P2-1: the product listing endpoints must not issue per-product queries,
must paginate in a stable order, and must cap ?number=."""
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from Product.models import (ProductColorImg, ProductImage, ProductInfo, ProductInstance,
                            ProductPromotion, ProductReview, ProductTag)


def _make(model, n_instances=2):
    info = ProductInfo.objects.create(
        model_number=model, name=model, price=Decimal('40.00'), letter_size='M',
        string_size='50-18-140', frame_weight=15, frame_width=133,
        lens_width=50, bridge=18, temple_length=140, lens_height=42,
        upper_wearable_width=133, lower_wearable_width=137,
        nose_pad='Adjustable', frame_style='Full-Rim')
    tag, _ = ProductTag.objects.get_or_create(name='Round', category='Shape')
    tag.product.add(info)
    promo, _ = ProductPromotion.objects.get_or_create(
        code='BOGO-Q', defaults={'name': 'bogo', 'slug': 'bogo-q', 'is_active': True,
                                 'promo_type': 'buy_one_get_one_free', 'promo_value': 0})
    for i in range(n_instances):
        color = ProductColorImg.objects.create(title='c', color_img='c.jpg')
        inst = ProductInstance.objects.create(
            product=info, sku=f'{model}-{i}', price=Decimal('40.00'),
            color_base_name='black', color_display_name=f'Black{i}', online=True,
            color_img=color)
        ProductImage.objects.create(productInstance=inst, image_type='carousel', image='x.jpg')
        promo.productInstance.add(inst)
    # one offline instance and one pending review must stay hidden
    ProductInstance.objects.create(product=info, sku=f'{model}-off', price=Decimal('40'),
                                   color_base_name='black', color_display_name='Hidden', online=False)
    ProductReview.objects.create(product=info, rating=5, title='t', content='c',
                                 status=ProductReview.STATUS_APPROVED)
    ProductReview.objects.create(product=info, rating=1, title='bad', content='c',
                                 status=ProductReview.STATUS_PENDING)
    return info


class ListingQueryCountTests(TestCase):

    def _count(self, url):
        with CaptureQueriesContext(connection) as ctx:
            res = APIClient().get(url)
        self.assertEqual(res.status_code, 200)
        return len(ctx), res

    def test_query_count_does_not_grow_with_products(self):
        _make('Q1')
        _make('Q2')
        urls = self._urls()
        small = {u: self._count(u)[0] for u in urls}
        for i in range(3, 9):
            _make(f'Q{i}')
        for u in urls:
            big, res = self._count(u)
            self.assertLessEqual(big, small[u] + 1, f'{u}: {small[u]} -> {big} queries')

    def test_hidden_data_stays_hidden(self):
        _make('Q1')
        res = APIClient().get('/api/products/filter')
        row = res.data['results'][0]
        self.assertEqual(len(row['productInstance']), 2)
        self.assertNotIn('Hidden', [i['color_display_name'] for i in row['productInstance']])
        self.assertEqual([r['title'] for r in row['productReview']], ['t'])

    def _urls(self):
        return ['/api/products/filter', '/api/products/paged_product',
                '/api/products/', '/api/products/search?search=Q']


class ListingPaginationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        for i in range(7):
            _make(f'P{i}', n_instances=1)

    def test_pages_do_not_repeat_or_skip(self):
        seen = []
        for page in (1, 2, 3, 4):
            res = APIClient().get('/api/products/filter', {'number': 2, 'page': page})
            seen += [p['model_number'] for p in res.data['results']]
        self.assertEqual(sorted(seen), sorted(set(seen)))
        self.assertEqual(len(seen), 7)

    def test_number_is_capped(self):
        from Product.views import MAX_PAGE_SIZE
        res = APIClient().get('/api/products/filter', {'number': 100000})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['total_pages'], 1)
        for bad in ('abc', '-3', '0'):
            self.assertEqual(APIClient().get('/api/products/filter', {'number': bad}).status_code, 200)
        self.assertEqual(MAX_PAGE_SIZE, 100)
