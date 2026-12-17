import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Product.admin import ProductInfoAdmin
from Product.models import ProductInfo, ProductInstance


def _make_product(model, category=None, price='29.95'):
    kwargs = dict(
        model_number=model,
        name=f'Model {model}',
        price=Decimal(price),
        letter_size='M',
        string_size='52-18-140',
        frame_weight=20,
        frame_width=136,
        lens_width=52,
        bridge=18,
        temple_length=140,
        lens_height=40,
        upper_wearable_width=140,
        lower_wearable_width=132,
        nose_pad='Standard',
        frame_style='Full-Rim',
    )
    if category is not None:
        kwargs['category'] = category
    info = ProductInfo.objects.create(**kwargs)
    ProductInstance.objects.create(
        product=info,
        sku=f'{model}-BLK-001',
        price=Decimal(price),
        color_base_name='black',
        color_display_name='Black',
        stock=5,
        online=True,
    )
    return info


class ProductCategoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.p_opt = _make_product('CAT-OPT')  # relies on default='optical'
        cls.p_sun = _make_product('CAT-SUN', category=ProductInfo.CATEGORY_SUNGLASSES)
        cls.p_clip = _make_product('CAT-CLIP', category=ProductInfo.CATEGORY_CLIPON)
        User = get_user_model()
        cls.superuser = User.objects.create_superuser(username='cat@example.com', password='pass1234')

    def test_default_category_is_optical(self):
        self.assertEqual(self.p_opt.category, 'optical')
        field = ProductInfo._meta.get_field('category')
        self.assertEqual(field.default, 'optical')
        self.assertTrue(field.db_index)
        self.assertEqual(
            [choice[0] for choice in field.choices],
            ['optical', 'sunglasses', 'clipon'],
        )

    def test_admin_list_display_and_filter(self):
        self.assertIn('category', ProductInfoAdmin.list_display)
        self.assertIn('category', ProductInfoAdmin.list_filter)
        self.client.force_login(self.superuser)
        url = reverse('admin:Product_productinfo_changelist')
        res = self.client.get(url, {'category__exact': 'sunglasses'})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'CAT-SUN')
        self.assertNotContains(res, 'CAT-OPT')

    def test_api_serializers_expose_category(self):
        api = APIClient()
        res_model = api.get(f'/api/products/{self.p_sun.model_number}/')
        self.assertEqual(res_model.status_code, 200)
        self.assertEqual(res_model.data['category'], 'sunglasses')

        res_sku_model = api.get(f'/api/products/skumodel/{self.p_clip.model_number}-BLK-001/')
        self.assertEqual(res_sku_model.status_code, 200)
        self.assertEqual(res_sku_model.data['category'], 'clipon')

    def test_filter_api_default_unchanged_and_optional_category_param(self):
        api = APIClient()
        # Default (no category param): returns all 3 products
        res_all = api.get('/api/products/filter')
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(res_all.data['total_count'], 3)
        by_model = {p['model_number']: p['category'] for p in res_all.data['results']}
        self.assertEqual(by_model, {
            'CAT-OPT': 'optical',
            'CAT-SUN': 'sunglasses',
            'CAT-CLIP': 'clipon',
        })

        # Query param ?category=sunglasses
        res_sun = api.get('/api/products/filter', {'category': 'sunglasses'})
        self.assertEqual(res_sun.status_code, 200)
        self.assertEqual([p['model_number'] for p in res_sun.data['results']], ['CAT-SUN'])

        # Query param comma list ?category=sunglasses,clipon
        res_both = api.get('/api/products/filter', {'category': 'sunglasses,clipon'})
        self.assertEqual(res_both.status_code, 200)
        self.assertEqual(
            sorted(p['model_number'] for p in res_both.data['results']),
            ['CAT-CLIP', 'CAT-SUN'],
        )

        # JSON filter {"Category": ["clipon"]}
        res_json = api.get('/api/products/filter', {'filter': json.dumps({'Category': ['clipon']})})
        self.assertEqual(res_json.status_code, 200)
        self.assertEqual([p['model_number'] for p in res_json.data['results']], ['CAT-CLIP'])

    def test_paged_products_default_unchanged_and_optional_category(self):
        api = APIClient()
        res_all = api.get('/api/products/paged_product')
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(res_all.data['total_count'], 3)

        res_clip = api.get('/api/products/paged_product', {'category': 'clipon'})
        self.assertEqual(res_clip.status_code, 200)
        self.assertEqual([p['model_number'] for p in res_clip.data['results']], ['CAT-CLIP'])
