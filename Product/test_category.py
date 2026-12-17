import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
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


class ProductMigration0017To0019Tests(TransactionTestCase):
    """Verify migrating existing rows from 0017 -> 0019 preserves data and applies defaults."""

    def test_migrate_0017_to_0019_defaults_and_relationships(self):
        executor = MigrationExecutor(connection)
        latest_targets = executor.loader.graph.leaf_nodes('Product')
        migrate_from = [('Product', '0017_protect_productreview')]
        migrate_to = [('Product', '0019_productinfo_category')]

        try:
            executor.migrate(migrate_from)
            old_apps = executor.loader.project_state(migrate_from).apps
            OldProductInfo = old_apps.get_model('Product', 'ProductInfo')
            OldProductInstance = old_apps.get_model('Product', 'ProductInstance')
            OldProductImage = old_apps.get_model('Product', 'ProductImage')
            OldProductTag = old_apps.get_model('Product', 'ProductTag')

            product = OldProductInfo.objects.create(
                model_number='MIG0017',
                name='Legacy Optical Frame',
                price=Decimal('29.95'),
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
            tag = OldProductTag.objects.create(category='Material', name='Acetate', slug='mig-acetate')
            tag.product.add(product)
            inst = OldProductInstance.objects.create(
                product=product,
                sku='MIG0017-BLK-001',
                slug='mig0017-blk-001',
                price=Decimal('29.95'),
                color_base_name='black',
                color_display_name='Black',
                stock=8,
                online=True,
            )
            img = OldProductImage.objects.create(
                productInstance=inst,
                image='product_images/legacy_01.jpg',
                alt='legacy',
                image_type='carousel',
                sort_order=0,
            )

            # Migrate forward through 0018 (white_background) and 0019 (category)
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(migrate_to)
            new_apps = executor.loader.project_state(migrate_to).apps

            NewProductInfo = new_apps.get_model('Product', 'ProductInfo')
            NewProductInstance = new_apps.get_model('Product', 'ProductInstance')
            NewProductImage = new_apps.get_model('Product', 'ProductImage')

            migrated_product = NewProductInfo.objects.get(pk=product.pk)
            self.assertEqual(migrated_product.model_number, 'MIG0017')
            self.assertEqual(migrated_product.category, 'optical')
            self.assertEqual(
                list(migrated_product.productTag.values_list('name', flat=True)),
                ['Acetate'],
            )

            migrated_inst = NewProductInstance.objects.get(pk=inst.pk)
            self.assertEqual(migrated_inst.sku, 'MIG0017-BLK-001')
            self.assertEqual(migrated_inst.product_id, product.pk)

            migrated_img = NewProductImage.objects.get(pk=img.pk)
            self.assertEqual(migrated_img.productInstance_id, inst.pk)
            self.assertEqual(migrated_img.image.name, 'product_images/legacy_01.jpg')
            self.assertFalse(migrated_img.white_background)
        finally:
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(latest_targets)
