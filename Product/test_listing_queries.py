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


class BogoListingFilterAndSerializerTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.bogo, _ = ProductPromotion.objects.get_or_create(
            slug='buy_one_get_one_free',
            defaults={'name': 'Buy 1 Get 1 Free', 'code': 'BOGO', 'promo_type': '1+1', 'is_active': True},
        )
        cls.other, _ = ProductPromotion.objects.get_or_create(
            slug='summer-sale',
            defaults={'name': 'Summer Sale', 'code': 'SUM', 'promo_type': 'Percentage-Off', 'promo_value': 10, 'is_active': True},
        )
        cls.inactive_promo, _ = ProductPromotion.objects.get_or_create(
            slug='inactive-promo',
            defaults={'name': 'Inactive', 'code': 'INACT', 'promo_type': '1+1', 'is_active': False},
        )
        cls.opt_bogo = cls._create_product('OPT-BOGO', ProductInfo.CATEGORY_OPTICAL, [cls.bogo])
        cls.opt_bogo2 = cls._create_product('OPT-BOGO-2', ProductInfo.CATEGORY_OPTICAL, [cls.bogo, cls.other])
        cls.sun_bogo = cls._create_product('SUN-BOGO', ProductInfo.CATEGORY_SUNGLASSES, [cls.bogo])
        cls.sun_both = cls._create_product('SUN-BOTH', ProductInfo.CATEGORY_SUNGLASSES, [cls.bogo, cls.other])
        cls.clip_bogo = cls._create_product('CLIP-BOGO', ProductInfo.CATEGORY_CLIPON, [cls.bogo])
        cls.clip_other = cls._create_product('CLIP-OTHER', ProductInfo.CATEGORY_CLIPON, [cls.other])
        cls.opt_inactive = cls._create_product('OPT-INACT', ProductInfo.CATEGORY_OPTICAL, [cls.inactive_promo])

    @staticmethod
    def _create_product(model, category, promos, online=True):
        info = ProductInfo.objects.create(
            model_number=model, name=model, category=category, price=Decimal('45.00'),
            letter_size='M', string_size='50-18-140', frame_weight=15, frame_width=133,
            lens_width=50, bridge=18, temple_length=140, lens_height=42,
            upper_wearable_width=133, lower_wearable_width=137,
            nose_pad='Adjustable', frame_style='Full-Rim',
        )
        inst = ProductInstance.objects.create(
            product=info, sku=f'{model}-01', price=Decimal('45.00'),
            color_base_name='black', color_display_name='Black', online=online, stock=5,
        )
        for p in promos:
            p.productInstance.add(inst)
        return info

    def _filter(self, payload, **extra):
        import json
        params = {'filter': json.dumps(payload)}
        params.update(extra)
        res = APIClient().get('/api/products/filter', params)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def test_bogo_filter_returns_optical_only_and_excludes_manually_promoted_sunglasses_and_clipon(self):
        data = self._filter({'Promotion': ['buy_one_get_one_free']})
        models = [r['model_number'] for r in data['results']]
        self.assertEqual(set(models), {'OPT-BOGO', 'OPT-BOGO-2'})
        self.assertEqual(data['total_count'], 2)

    def test_bogo_filter_excludes_inactive_or_wrong_type_canonical_promo(self):
        # Flip canonical BOGO to wrong promo_type → excluded
        ProductPromotion.objects.filter(pk=self.bogo.pk).update(promo_type='Price-Off')
        try:
            self.assertEqual(self._filter({'Promotion': ['buy_one_get_one_free']})['total_count'], 0)
        finally:
            ProductPromotion.objects.filter(pk=self.bogo.pk).update(promo_type='1+1')

        # Flip canonical BOGO to inactive → excluded
        ProductPromotion.objects.filter(pk=self.bogo.pk).update(is_active=False)
        try:
            self.assertEqual(self._filter({'Promotion': ['buy_one_get_one_free']})['total_count'], 0)
        finally:
            ProductPromotion.objects.filter(pk=self.bogo.pk).update(is_active=True)

    def test_mixed_promotion_or_filter_and_category_intersections(self):
        # BOGO OR summer-sale: optical BOGO + any product with active summer-sale;
        # sunglasses/clipon carrying ONLY BOGO stay excluded.
        data = self._filter({'Promotion': ['buy_one_get_one_free', 'summer-sale']})
        models = {r['model_number'] for r in data['results']}
        self.assertEqual(models, {'OPT-BOGO', 'OPT-BOGO-2', 'SUN-BOTH', 'CLIP-OTHER'})
        self.assertEqual(data['total_count'], 4)

        # Contradictory intersection: sunglasses + BOGO → 0 results
        sun_bogo = self._filter({'Category': ['sunglasses'], 'Promotion': ['buy_one_get_one_free']})
        self.assertEqual(sun_bogo['total_count'], 0)
        self.assertEqual(sun_bogo['results'], [])

        # Pagination count accuracy on BOGO filter
        p1 = self._filter({'Promotion': ['buy_one_get_one_free']}, number=1, page=1)
        p2 = self._filter({'Promotion': ['buy_one_get_one_free']}, number=1, page=2)
        self.assertEqual(p1['total_count'], 2)
        self.assertEqual(p1['total_pages'], 2)
        self.assertEqual({p1['results'][0]['model_number'], p2['results'][0]['model_number']}, {'OPT-BOGO', 'OPT-BOGO-2'})

    def test_serializer_exposes_category_strips_bogo_on_excluded_and_preserves_other_promos(self):
        from Product.serializer import ProductInstanceSerializer
        data = self._filter({'Category': ['sunglasses', 'clipon', 'optical']})
        by_model = {r['model_number']: r for r in data['results']}

        # Optical keeps BOGO + other promos
        opt_sku = by_model['OPT-BOGO-2']['productInstance'][0]
        self.assertEqual(opt_sku['category'], 'optical')
        self.assertEqual({p['slug'] for p in opt_sku['productPromotion']}, {'buy_one_get_one_free', 'summer-sale'})

        # Sunglasses strips BOGO, preserves summer-sale
        sun_both_sku = by_model['SUN-BOTH']['productInstance'][0]
        self.assertEqual(sun_both_sku['category'], 'sunglasses')
        self.assertEqual([p['slug'] for p in sun_both_sku['productPromotion']], ['summer-sale'])

        sun_bogo_sku = by_model['SUN-BOGO']['productInstance'][0]
        self.assertEqual(sun_bogo_sku['category'], 'sunglasses')
        self.assertEqual(sun_bogo_sku['productPromotion'], [])

        # Clip-on strips BOGO
        clip_bogo_sku = by_model['CLIP-BOGO']['productInstance'][0]
        self.assertEqual(clip_bogo_sku['category'], 'clipon')
        self.assertEqual(clip_bogo_sku['productPromotion'], [])

        # Orphan SKU (product=None): category is None and BOGO is stripped
        orphan = ProductInstance.objects.create(
            product=None, sku='ORPHAN-SER', price=Decimal('30.00'),
            color_base_name='black', color_display_name='Black', online=True, stock=3,
        )
        self.bogo.productInstance.add(orphan)
        self.other.productInstance.add(orphan)
        orphan_data = ProductInstanceSerializer(orphan).data
        self.assertIsNone(orphan_data['category'])
        self.assertEqual([p['slug'] for p in orphan_data['productPromotion']], ['summer-sale'])

    def test_bogo_listing_query_count_stays_bounded(self):
        import json
        url = '/api/products/filter?filter=' + json.dumps({'Promotion': ['buy_one_get_one_free']})
        with CaptureQueriesContext(connection) as ctx1:
            r1 = APIClient().get(url)
        self.assertEqual(r1.status_code, 200)
        for i in range(5):
            self._create_product(f'OPT-SCALE-{i}', ProductInfo.CATEGORY_OPTICAL, [self.bogo])
        with CaptureQueriesContext(connection) as ctx2:
            r2 = APIClient().get(url)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data['total_count'], 7)
        self.assertLessEqual(len(ctx2), len(ctx1) + 1)

    def test_alternate_slug_bogo_promotion_aligns_listing_and_serializer(self):
        alt_bogo = ProductPromotion.objects.create(
            slug='alt-bogo-promo',
            name='Alternate 1+1',
            code='ALTBOGO',
            promo_type='1+1',
            is_active=True,
        )
        self._create_product('OPT-ALT-BOGO', ProductInfo.CATEGORY_OPTICAL, [alt_bogo])
        self._create_product('SUN-ALT-BOGO', ProductInfo.CATEGORY_SUNGLASSES, [alt_bogo])
        self._create_product('SUN-ALT-BOTH', ProductInfo.CATEGORY_SUNGLASSES, [alt_bogo, self.other])
        self._create_product('CLIP-ALT-BOGO', ProductInfo.CATEGORY_CLIPON, [alt_bogo])

        # Alternate-slug 1+1 listing matches optical only (matches serializer stripping)
        alt_data = self._filter({'Promotion': ['alt-bogo-promo']})
        self.assertEqual(alt_data['total_count'], 1)
        self.assertEqual([r['model_number'] for r in alt_data['results']], ['OPT-ALT-BOGO'])

        # Combined canonical + alternate 1+1 stays optical-only
        both_bogo = self._filter({'Promotion': ['buy_one_get_one_free', 'alt-bogo-promo']})
        self.assertEqual(
            {r['model_number'] for r in both_bogo['results']},
            {'OPT-BOGO', 'OPT-BOGO-2', 'OPT-ALT-BOGO'},
        )

        # Non-1+1 promotion on the same excluded SKU is NOT hidden by the attached 1+1 promo
        other_data = self._filter({'Promotion': ['summer-sale']})
        self.assertIn('SUN-ALT-BOTH', {r['model_number'] for r in other_data['results']})

        # Serializer keeps alternate 1+1 on optical, strips on sunglasses/clip-on, preserves summer-sale
        all_data = self._filter({'Category': ['optical', 'sunglasses', 'clipon']}, number=50)
        by_model = {r['model_number']: r for r in all_data['results']}
        self.assertEqual(
            [p['slug'] for p in by_model['OPT-ALT-BOGO']['productInstance'][0]['productPromotion']],
            ['alt-bogo-promo'],
        )
        self.assertEqual(by_model['SUN-ALT-BOGO']['productInstance'][0]['productPromotion'], [])
        self.assertEqual(by_model['CLIP-ALT-BOGO']['productInstance'][0]['productPromotion'], [])
        self.assertEqual(
            [p['slug'] for p in by_model['SUN-ALT-BOTH']['productInstance'][0]['productPromotion']],
            ['summer-sale'],
        )
