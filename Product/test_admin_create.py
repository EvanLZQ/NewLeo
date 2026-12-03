"""
Tests for admin product-create simplifications (PR #3).

Covers:
  - Slug auto-generation (save + batch)
  - string_size auto-derivation
  - Image inline type filtering (no images disappear)
  - alt auto-fill
  - Copy product (permissions + field copying)
  - Bulk add colors (permissions + validation + creation)
  - Copy SKU (permissions + field copying)
  - ProductInfo delete protection (OrderLineItem added)
  - API output unchanged
  - Chinese text assertions for new UI strings
"""

from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from Product.models import (
    ProductColorImg, ProductImage, ProductInfo, ProductInstance, ProductTag,
)
from Product.utils import generate_unique_slug, generate_unique_slug_batch

User = get_user_model()


# ================================================================== fixtures

def _supplier():
    from Supplier.models import SupplierInfo
    s, _ = SupplierInfo.objects.get_or_create(name='TestSupplier')
    return s


def _product(model_number='TEST001', price='99.00', **kwargs):
    defaults = dict(
        supplier=_supplier(),
        model_number=model_number,
        price=Decimal(price),
        description='Test product',
        letter_size='M',
        string_size='48-20-142',
        frame_weight=20,
        frame_width=140,
        lens_width=48,
        bridge=20,
        temple_length=142,
        lens_height=45,
        upper_wearable_width=135,
        lower_wearable_width=130,
        gender='Unisex',
        nose_pad='Standard',
        frame_style='Full-Rim',
        pd_upper_range=80,
        pd_lower_range=30,
    )
    defaults.update(kwargs)
    return ProductInfo.objects.create(**defaults)


def _instance(product, sku='TEST001-BLK-001', **kwargs):
    defaults = dict(
        product=product,
        sku=sku,
        slug=None,  # let save() generate it
        color_display_name='Black',
        color_base_name='black',
        price=product.price,
        stock=0,
        online=False,
    )
    defaults.update(kwargs)
    inst = ProductInstance(**defaults)
    inst.save()
    return inst


def _superuser(username='su_create'):
    # Custom user model uses email as username; create_superuser(username, password)
    u = User.objects.create_superuser(f'{username}@test.com', 'pass123')
    return u


def _boss(username='boss_create'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    g, _ = Group.objects.get_or_create(name='老板')
    u.groups.add(g)
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    ct_info = ContentType.objects.get_for_model(ProductInfo)
    ct_inst = ContentType.objects.get_for_model(ProductInstance)
    for perm in Permission.objects.filter(
        content_type__in=[ct_info, ct_inst],
        codename__in=['add_productinfo', 'change_productinfo', 'view_productinfo',
                      'add_productinstance', 'change_productinstance', 'view_productinstance'],
    ):
        u.user_permissions.add(perm)
    return u


def _warehouse(username='wh_create'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    g, _ = Group.objects.get_or_create(name='仓库')
    u.groups.add(g)
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    ct_info = ContentType.objects.get_for_model(ProductInfo)
    ct_inst = ContentType.objects.get_for_model(ProductInstance)
    for perm in Permission.objects.filter(
        content_type__in=[ct_info, ct_inst],
        codename__in=['view_productinfo', 'view_productinstance', 'change_productinstance'],
    ):
        u.user_permissions.add(perm)
    return u


def _cs(username='cs_create'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    g, _ = Group.objects.get_or_create(name='客服')
    u.groups.add(g)
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    ct_info = ContentType.objects.get_for_model(ProductInfo)
    ct_inst = ContentType.objects.get_for_model(ProductInstance)
    for perm in Permission.objects.filter(
        content_type__in=[ct_info, ct_inst],
        codename__in=['view_productinfo', 'view_productinstance'],
    ):
        u.user_permissions.add(perm)
    return u


def _nogroup_staff(username='nogroup_create'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    ct_info = ContentType.objects.get_for_model(ProductInfo)
    ct_inst = ContentType.objects.get_for_model(ProductInstance)
    for perm in Permission.objects.filter(
        content_type__in=[ct_info, ct_inst],
        codename__in=['view_productinfo', 'view_productinstance'],
    ):
        u.user_permissions.add(perm)
    return u


# ================================================================== slug tests

class SlugAutoGenerationTest(TestCase):

    def test_slug_generated_on_save(self):
        """ProductInstance.save() generates slug when field is empty."""
        p = _product(model_number='SLUG001')
        inst = _instance(p, sku='SLUG001-BLK-001')
        self.assertIsNotNone(inst.slug)
        self.assertNotEqual(inst.slug, '')

    def test_slug_format_matches_importer(self):
        """Auto-generated slug is slugify(sku), consistent with plan.py."""
        from django.utils.text import slugify
        p = _product(model_number='SLUG002')
        inst = _instance(p, sku='SLUG002-BLK-001')
        self.assertEqual(inst.slug, slugify('SLUG002-BLK-001'))

    def test_slug_not_overwritten_if_already_set(self):
        """Existing slug is preserved on subsequent saves."""
        p = _product(model_number='SLUG003')
        inst = _instance(p, sku='SLUG003-BLK-001')
        original_slug = inst.slug
        inst.stock = 5
        inst.save()
        self.assertEqual(inst.slug, original_slug)

    def test_slug_conflict_resolved(self):
        """Conflict with existing slug gets -2 suffix."""
        p = _product(model_number='SLUG004')
        inst1 = ProductInstance(
            product=p, sku='SLUG004-BLK-001', slug='slug004-blk-001',
            color_display_name='Black', color_base_name='black',
            price=p.price, stock=0, online=False,
        )
        inst1.save()
        # Force slug to already-taken base, then generate a new one
        inst2 = _instance(p, sku='SLUG004-BLK-001'.replace('001', '002'))
        # Manually set slug to create conflict scenario with same base
        inst2.slug = None
        inst2.sku = 'SLUG004-BLK-001'
        from Product.utils import generate_unique_slug
        slug = generate_unique_slug('SLUG004-BLK-001')
        self.assertEqual(slug, 'slug004-blk-001-2')

    def test_batch_slug_no_duplicates(self):
        """generate_unique_slug_batch creates unique slugs across a batch."""
        p = _product(model_number='SLUGB01')
        taken: set = set()
        s1 = generate_unique_slug_batch('SLUGB01-BLK-001', taken)
        s2 = generate_unique_slug_batch('SLUGB01-BLK-001', taken)
        self.assertNotEqual(s1, s2)
        self.assertEqual(s1, 'slugb01-blk-001')
        self.assertEqual(s2, 'slugb01-blk-001-2')

    def test_cjk_sku_fallback(self):
        """Pure CJK SKU (slugify returns '') falls back to sku.lower()."""
        # '测试' has no ASCII → slugify returns '' → fallback to sku.lower()
        slug = generate_unique_slug('测试')
        self.assertEqual(slug, '测试')


# ================================================================== string_size

class StringSizeAutoDerivationTest(TestCase):
    """Test string_size auto-derivation directly via ProductInfoAdminForm."""

    def _form_data(self, **overrides):
        from Supplier.models import SupplierInfo
        sup, _ = SupplierInfo.objects.get_or_create(name='SS_Supplier2')
        data = dict(
            supplier=sup.pk,
            model_number='STRTEST01',
            price='99.00',
            rmb_price='0',
            description='test',
            letter_size='M',
            string_size='',
            frame_weight='20',
            frame_width='140',
            lens_width='48',
            bridge='20',
            temple_length='142',
            lens_height='45',
            upper_wearable_width='135',
            lower_wearable_width='130',
            gender='Unisex',
            nose_pad='Standard',
            frame_style='Full-Rim',
            pd_upper_range='80',
            pd_lower_range='30',
            highlights='',
        )
        data.update(overrides)
        return data

    def test_string_size_auto_derived_when_empty(self):
        """string_size auto-fills from lens_width-bridge-temple_length when blank."""
        from Product.admin import ProductInfoAdminForm
        form = ProductInfoAdminForm(self._form_data(string_size=''))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['string_size'], '48-20-142')

    def test_string_size_not_overwritten_if_set(self):
        """Existing string_size is preserved when user fills it in."""
        from Product.admin import ProductInfoAdminForm
        form = ProductInfoAdminForm(self._form_data(string_size='50-22-145'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['string_size'], '50-22-145')

    def test_string_size_not_required_on_form(self):
        """string_size field is not required on the form (can be left blank)."""
        from Product.admin import ProductInfoAdminForm
        form = ProductInfoAdminForm(self._form_data(string_size=''))
        self.assertTrue(form.is_valid(), form.errors)


# ================================================================== image inline filtering

class ImageInlineFilteringTest(TestCase):

    def test_all_image_types_covered(self):
        """Every image_type value appears in one of the two inline querysets."""
        from Product.admin import CarouselDetailImageInline, TryonMaskImageInline

        all_types = {c[0] for c in ProductImage._meta.get_field('image_type').choices}
        carousel_detail_types = {'carousel', 'detail'}
        tryon_mask_types = {'tryon', 'mask'}

        self.assertEqual(carousel_detail_types | tryon_mask_types, all_types,
                         'Some image_type value is not covered by either inline filter!')

    def test_no_images_lost_in_filtering(self):
        """The two image inlines together cover all four image_type values."""
        from Product.admin import CarouselDetailImageInline, TryonMaskImageInline

        all_types = {c[0] for c in ProductImage._meta.get_field('image_type').choices}

        site = AdminSite()
        cd_inline = CarouselDetailImageInline(ProductInstance, site)
        tm_inline = TryonMaskImageInline(ProductInstance, site)

        cd_form = cd_inline.form()
        tm_form = tm_inline.form()
        cd_choice_values = {c[0] for c in cd_form.fields['image_type'].choices}
        tm_choice_values = {c[0] for c in tm_form.fields['image_type'].choices}
        self.assertEqual(cd_choice_values, {'carousel', 'detail'})
        self.assertEqual(tm_choice_values, {'tryon', 'mask'})
        self.assertEqual(cd_choice_values | tm_choice_values, all_types)


# ================================================================== alt auto-fill

class AltAutoFillTest(TestCase):

    def test_alt_auto_filled_on_save(self):
        """When alt is empty, save_model fills it from model_number + color_display_name."""
        from Product.admin import CarouselDetailImageInline
        from django.test import RequestFactory
        import io
        from django.core.files.uploadedfile import SimpleUploadedFile

        p = _product(model_number='ALTTEST')
        inst = _instance(p, sku='ALTTEST-BLK-001', color_display_name='Black and Gold')

        # Simulate what save_model does
        img = ProductImage(
            productInstance=inst,
            alt='',
            image_type='carousel',
            sort_order=0,
        )
        CarouselDetailImageInline._fill_alt(img)
        self.assertEqual(img.alt, 'ALTTEST Black and Gold')

    def test_alt_not_overwritten(self):
        """When alt is already set, it is preserved."""
        from Product.admin import CarouselDetailImageInline

        p = _product(model_number='ALTTEST2')
        inst = _instance(p, sku='ALTTEST2-BLK-001', color_display_name='Crystal Blue')
        img = ProductImage(productInstance=inst, alt='Custom alt text',
                           image_type='carousel', sort_order=0)
        CarouselDetailImageInline._fill_alt(img)
        self.assertEqual(img.alt, 'Custom alt text')

    def test_alt_truncated_to_100(self):
        """Auto-generated alt is truncated to 100 chars."""
        from Product.admin import CarouselDetailImageInline

        p = _product(model_number='ALTLNG001')
        inst = _instance(p, sku='ALTLNG001-BLK', color_display_name='B' * 90)
        img = ProductImage(productInstance=inst, alt='', image_type='carousel', sort_order=0)
        CarouselDetailImageInline._fill_alt(img)
        self.assertLessEqual(len(img.alt), 100)


# ================================================================== copy product

class CopyProductPermissionTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='CPTEST')
        self.url = reverse('admin:Product_productinfo_copy', args=[self.product.pk])

    def _get(self, user):
        c = Client()
        c.force_login(user)
        return c.get(self.url)

    def test_superuser_can_access(self):
        self.assertEqual(self._get(_superuser('su_cp')).status_code, 200)

    def test_boss_can_access(self):
        self.assertEqual(self._get(_boss('boss_cp')).status_code, 200)

    def test_warehouse_forbidden(self):
        self.assertEqual(self._get(_warehouse('wh_cp')).status_code, 403)

    def test_cs_forbidden(self):
        self.assertEqual(self._get(_cs('cs_cp')).status_code, 403)

    def test_nogroup_staff_forbidden(self):
        self.assertEqual(self._get(_nogroup_staff('ng_cp')).status_code, 403)


class CopyProductFunctionalTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='CPF001', price='129.00')
        self.inst = _instance(self.product, sku='CPF001-BLK-001', online=False)
        tag = ProductTag.objects.create(name='TestTag', category='Undefined')
        self.product.productTag.add(tag)
        self.su = _superuser('su_cpf')
        self.url = reverse('admin:Product_productinfo_copy', args=[self.product.pk])

    def _post(self, model_number):
        c = Client()
        c.force_login(self.su)
        return c.post(self.url, {'model_number': model_number}, follow=True)

    def test_copy_creates_new_product(self):
        self._post('CPF002')
        self.assertTrue(ProductInfo.objects.filter(model_number='CPF002').exists())

    def test_copy_copies_key_fields(self):
        self._post('CPF002B')
        new = ProductInfo.objects.get(model_number='CPF002B')
        self.assertEqual(new.price, self.product.price)
        self.assertEqual(new.description, self.product.description)
        self.assertEqual(new.letter_size, self.product.letter_size)
        self.assertEqual(new.gender, self.product.gender)
        self.assertEqual(new.nose_pad, self.product.nose_pad)

    def test_copy_does_not_copy_skus(self):
        self._post('CPF002C')
        new = ProductInfo.objects.get(model_number='CPF002C')
        self.assertEqual(new.productInstance.count(), 0)

    def test_copy_copies_tags(self):
        self._post('CPF002D')
        new = ProductInfo.objects.get(model_number='CPF002D')
        self.assertEqual(new.productTag.count(), self.product.productTag.count())

    def test_duplicate_model_number_rejected(self):
        c = Client()
        c.force_login(self.su)
        # 'CPF001' already exists
        response = c.post(self.url, {'model_number': 'CPF001'})
        self.assertEqual(response.status_code, 200)  # stays on form
        self.assertFalse(ProductInfo.objects.filter(model_number='CPF001').count() > 1)


# ================================================================== bulk add colors

class BulkAddColorsPermissionTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='BULKPERM')
        self.url = reverse('admin:Product_productinstance_bulk_add_colors',
                           args=[self.product.pk])

    def _get(self, user):
        c = Client()
        c.force_login(user)
        return c.get(self.url)

    def test_superuser_can_access(self):
        self.assertEqual(self._get(_superuser('su_bk')).status_code, 200)

    def test_boss_can_access(self):
        self.assertEqual(self._get(_boss('boss_bk')).status_code, 200)

    def test_warehouse_forbidden(self):
        self.assertEqual(self._get(_warehouse('wh_bk')).status_code, 403)

    def test_cs_forbidden(self):
        self.assertEqual(self._get(_cs('cs_bk')).status_code, 403)

    def test_nogroup_staff_forbidden(self):
        self.assertEqual(self._get(_nogroup_staff('ng_bk')).status_code, 403)


class BulkAddColorsFunctionalTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='BULK001', price='99.00')
        self.su = _superuser('su_bulk')
        self.url = reverse('admin:Product_productinstance_bulk_add_colors',
                           args=[self.product.pk])

    def _post(self, lines):
        c = Client()
        c.force_login(self.su)
        return c.post(self.url, {'lines': lines}, follow=True)

    def test_valid_lines_create_skus(self):
        self._post('Black and Gold, black, BULK001-BLK-001\nCrystal Blue, blue, BULK001-BLU-001')
        self.assertEqual(ProductInstance.objects.filter(product=self.product).count(), 2)

    def test_created_skus_are_offline_zero_stock(self):
        self._post('Black, black, BULK001-BLK-002')
        inst = ProductInstance.objects.get(sku='BULK001-BLK-002')
        self.assertFalse(inst.online)
        self.assertEqual(inst.stock, 0)

    def test_created_sku_price_from_product(self):
        self._post('White, white, BULK001-WHT-001')
        inst = ProductInstance.objects.get(sku='BULK001-WHT-001')
        self.assertEqual(inst.price, self.product.price)

    def test_created_sku_slug_auto_generated(self):
        self._post('Silver, silver, BULK001-SIL-001')
        inst = ProductInstance.objects.get(sku='BULK001-SIL-001')
        self.assertIsNotNone(inst.slug)
        self.assertNotEqual(inst.slug, '')

    def test_error_line_stops_all_creation(self):
        """One invalid line prevents the entire batch."""
        self._post('Black, black, BULK001-BLK-003\nBad, NOTACOLOR, BULK001-BAD-001\nWhite, white, BULK001-WHT-003')
        self.assertFalse(ProductInstance.objects.filter(sku='BULK001-BLK-003').exists())
        self.assertFalse(ProductInstance.objects.filter(sku='BULK001-WHT-003').exists())

    def test_duplicate_sku_in_batch_rejected(self):
        """Duplicate SKU within one batch is caught."""
        response = self._post('Black, black, BULK001-DUP-001\nBlue, blue, BULK001-DUP-001')
        self.assertFalse(ProductInstance.objects.filter(sku='BULK001-DUP-001').exists())

    def test_existing_sku_rejected(self):
        """SKU that already exists in DB is caught."""
        _instance(self.product, sku='BULK001-EXIST-001')
        response = self._post('Black, black, BULK001-EXIST-001')
        # Form error shown, no new object
        self.assertEqual(ProductInstance.objects.filter(sku='BULK001-EXIST-001').count(), 1)

    def test_invalid_color_base_rejected(self):
        """Invalid color_base_name stops the batch."""
        response = self._post('Black, NOTACOLOR, BULK001-NOCOLOR-001')
        self.assertFalse(ProductInstance.objects.filter(sku='BULK001-NOCOLOR-001').exists())

    def test_case_insensitive_color_base(self):
        """color_base_name is accepted case-insensitively."""
        self._post('Black, BLACK, BULK001-CASE-001')
        inst = ProductInstance.objects.filter(sku='BULK001-CASE-001').first()
        self.assertIsNotNone(inst)
        self.assertEqual(inst.color_base_name, 'black')

    def test_chinese_comma_supported(self):
        """Chinese comma （，）is treated the same as English comma."""
        self._post('Black and Gold，black，BULK001-ZH-001')
        self.assertTrue(ProductInstance.objects.filter(sku='BULK001-ZH-001').exists())

    def test_empty_lines_ignored(self):
        """Empty lines in textarea are silently skipped."""
        self._post('\nBlack, black, BULK001-SKIP-001\n\n')
        self.assertTrue(ProductInstance.objects.filter(sku='BULK001-SKIP-001').exists())


# ================================================================== copy SKU

class CopySkuPermissionTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='CSKUPERM')
        self.inst = _instance(self.product, sku='CSKUPERM-BLK-001')
        self.url = reverse('admin:Product_productinstance_copy', args=[self.inst.pk])

    def _get(self, user):
        c = Client()
        c.force_login(user)
        return c.get(self.url)

    def test_superuser_can_access(self):
        self.assertEqual(self._get(_superuser('su_csku')).status_code, 200)

    def test_boss_can_access(self):
        self.assertEqual(self._get(_boss('boss_csku')).status_code, 200)

    def test_warehouse_forbidden(self):
        self.assertEqual(self._get(_warehouse('wh_csku')).status_code, 403)

    def test_cs_forbidden(self):
        self.assertEqual(self._get(_cs('cs_csku')).status_code, 403)

    def test_nogroup_staff_forbidden(self):
        self.assertEqual(self._get(_nogroup_staff('ng_csku')).status_code, 403)


class CopySkuFunctionalTest(TestCase):

    def setUp(self):
        self.product = _product(model_number='CSKUF01', price='89.00')
        self.inst = _instance(
            self.product, sku='CSKUF01-BLK-001',
            color_display_name='Black Gold', color_base_name='black',
            description='Nice frame',
        )
        self.inst.price = Decimal('89.00')
        self.inst.reduced_price = Decimal('75.00')
        self.inst.save()
        self.su = _superuser('su_cskuf')
        self.url = reverse('admin:Product_productinstance_copy', args=[self.inst.pk])

    def _post(self, new_sku, color_name='Blue', base_color='blue'):
        c = Client()
        c.force_login(self.su)
        return c.post(self.url, {
            'new_sku': new_sku,
            'color_display_name': color_name,
            'color_base_name': base_color,
        }, follow=True)

    def test_creates_new_sku(self):
        self._post('CSKUF01-BLU-001')
        self.assertTrue(ProductInstance.objects.filter(sku='CSKUF01-BLU-001').exists())

    def test_new_sku_offline(self):
        self._post('CSKUF01-BLU-002')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-002')
        self.assertFalse(inst.online)

    def test_new_sku_zero_stock(self):
        self._post('CSKUF01-BLU-003')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-003')
        self.assertEqual(inst.stock, 0)

    def test_new_sku_no_color_img(self):
        self._post('CSKUF01-BLU-004')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-004')
        self.assertIsNone(inst.color_img)

    def test_new_sku_copies_price(self):
        self._post('CSKUF01-BLU-005')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-005')
        self.assertEqual(inst.price, self.inst.price)

    def test_new_sku_copies_reduced_price(self):
        self._post('CSKUF01-BLU-006')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-006')
        self.assertEqual(inst.reduced_price, self.inst.reduced_price)

    def test_new_sku_has_slug(self):
        self._post('CSKUF01-BLU-007')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-007')
        self.assertIsNotNone(inst.slug)

    def test_new_sku_same_product(self):
        self._post('CSKUF01-BLU-008')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-008')
        self.assertEqual(inst.product, self.product)

    def test_duplicate_sku_rejected(self):
        c = Client()
        c.force_login(self.su)
        response = c.post(self.url, {
            'new_sku': 'CSKUF01-BLK-001',  # already exists
            'color_display_name': 'Blue',
            'color_base_name': 'blue',
        })
        self.assertEqual(response.status_code, 200)  # stays on form
        # No second instance with that SKU
        self.assertEqual(ProductInstance.objects.filter(sku='CSKUF01-BLK-001').count(), 1)

    def test_copies_description(self):
        self._post('CSKUF01-BLU-009')
        inst = ProductInstance.objects.get(sku='CSKUF01-BLU-009')
        self.assertEqual(inst.description, 'Nice frame')


# ================================================================== delete protection

class DeleteProtectionTest(TestCase):

    def _make_order(self):
        from Order.models import OrderInfo
        o = OrderInfo(
            email='test@test.com',
            order_number='TESTDEL001',
            comment='',
            sub_total='0',
            total_amount='0',
            shipping_cost='0',
            refound_amount='0',
        )
        o._skip_totals = True
        o.save()
        return o

    def _request_with_messages(self, user):
        from django.test import RequestFactory
        from django.contrib.messages.storage.fallback import FallbackStorage
        request = RequestFactory().post('/')
        request.user = user
        setattr(request, 'session', 'session')
        setattr(request, '_messages', FallbackStorage(request))
        return request

    def test_productinfo_delete_blocked_by_order_line_item(self):
        """ProductInfoAdmin.delete_model checks OrderLineItem (new check)."""
        from Order.models import OrderLineItem
        from Product.admin import ProductInfoAdmin

        p = _product(model_number='DELPROT01')
        inst = _instance(p, sku='DELPROT01-BLK-001')
        order = self._make_order()
        OrderLineItem.objects.create(product=inst, order=order, quantity=1)

        admin_obj = ProductInfoAdmin(ProductInfo, AdminSite())
        request = self._request_with_messages(_superuser('su_del'))
        admin_obj.delete_model(request, p)
        self.assertTrue(ProductInfo.objects.filter(pk=p.pk).exists())

    def test_productinfo_delete_blocked_by_completeset(self):
        """ProductInfoAdmin.delete_model checks CompleteSet (existing check)."""
        from Order.models import CompleteSet
        from Product.admin import ProductInfoAdmin

        p = _product(model_number='DELPROT02')
        inst = _instance(p, sku='DELPROT02-BLK-001')
        order = self._make_order()
        CompleteSet.objects.create(frame=inst, order=order)

        admin_obj = ProductInfoAdmin(ProductInfo, AdminSite())
        request = self._request_with_messages(_superuser('su_del2'))
        admin_obj.delete_model(request, p)
        self.assertTrue(ProductInfo.objects.filter(pk=p.pk).exists())


# ================================================================== API output unchanged

class ApiOutputUnchangedTest(TestCase):
    """Verify /api/products/ endpoint still returns expected structure."""

    def setUp(self):
        self.product = _product(model_number='APITEST01')
        self.inst = _instance(self.product, sku='APITEST01-BLK-001', online=True)
        self.inst.online = True
        self.inst.save()

    def test_api_products_returns_200(self):
        c = Client()
        response = c.get('/api/products/')
        self.assertEqual(response.status_code, 200)

    def test_api_products_contains_sku(self):
        c = Client()
        response = c.get('/api/products/')
        data = response.json()
        # Find our product in results
        found = any(
            any(
                inst.get('sku') == 'APITEST01-BLK-001'
                for inst in p.get('productInstance', [])
            )
            for p in data
        )
        self.assertTrue(found, 'API did not return expected SKU in productInstance list')

    def test_api_product_detail_has_expected_fields(self):
        c = Client()
        response = c.get(f'/api/products/{self.product.model_number}/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # Key fields must be present
        for field in ('model_number', 'price', 'description', 'productInstance'):
            self.assertIn(field, data, f'Field {field!r} missing from API response')


# ================================================================== Chinese text assertions

class ChineseUiTextTest(TestCase):
    """Assert that all new admin UI strings are in Chinese (not English)."""

    EXPECTED_CHINESE_STRINGS = [
        # admin_create.py form labels / help texts
        '新型号编号',
        '必须与所有现有型号不同',
        '颜色列表',
        '每行格式',
        '全部校验通过才创建',
        '新 SKU',
        '全站唯一',
        '颜色英文名',
        '基础色',
        # admin.py field labels
        '留空时自动按',
        '如无色块可留空',
        '轮播/详情图',
        '试戴/遮罩图',
        '原价（只读）',
        '预览',
        # Template titles (checked via HTTP response)
    ]

    def test_form_labels_are_chinese(self):
        from Product.admin_create import (
            CopyProductForm, BulkAddColorsForm, CopySkuForm
        )
        from Product.admin import ProductInfoAdminForm

        cp_form = CopyProductForm()
        self.assertIn('新型号编号', cp_form.fields['model_number'].label)

        bk_form = BulkAddColorsForm()
        self.assertIn('颜色', bk_form.fields['lines'].label)

        sku_form = CopySkuForm()
        self.assertIn('新 SKU', sku_form.fields['new_sku'].label)
        self.assertIn('颜色英文名', sku_form.fields['color_display_name'].label)
        self.assertIn('基础色', sku_form.fields['color_base_name'].label)

    def test_inline_verbose_names_chinese(self):
        from Product.admin import (
            CarouselDetailImageInline, TryonMaskImageInline,
            ProductInstanceInline,
        )
        site = AdminSite()
        cd = CarouselDetailImageInline(ProductInstance, site)
        tm = TryonMaskImageInline(ProductInstance, site)
        self.assertIn('轮播', cd.verbose_name_plural)
        self.assertIn('试戴', tm.verbose_name_plural)

    def test_copy_product_page_title_chinese(self):
        p = _product(model_number='ZHTEST01')
        su = _superuser('su_zh')
        c = Client()
        c.force_login(su)
        url = reverse('admin:Product_productinfo_copy', args=[p.pk])
        response = c.get(url)
        self.assertContains(response, '复制型号')

    def test_bulk_add_page_title_chinese(self):
        p = _product(model_number='ZHTEST02')
        su = _superuser('su_zh2')
        c = Client()
        c.force_login(su)
        url = reverse('admin:Product_productinstance_bulk_add_colors', args=[p.pk])
        response = c.get(url)
        self.assertContains(response, '批量添加颜色')

    def test_copy_sku_page_title_chinese(self):
        p = _product(model_number='ZHTEST03')
        inst = _instance(p, sku='ZHTEST03-BLK-001')
        su = _superuser('su_zh3')
        c = Client()
        c.force_login(su)
        url = reverse('admin:Product_productinstance_copy', args=[inst.pk])
        response = c.get(url)
        self.assertContains(response, '复制 SKU')


# ================================================================== slug form (symptom 2)

class SlugFormTest(TestCase):
    """ProductInstanceAdminForm slug behaviour: optional, preserve-on-clear, editable."""

    def setUp(self):
        self.product = _product(model_number='SLUGFORM01', price='99.00')
        self.su = _superuser('su_sf')
        self.add_url = reverse('admin:Product_productinstance_add')

    def _post_add(self, sku, slug=''):
        """POST to the add page via admin."""
        c = Client()
        c.force_login(self.su)
        data = {
            'product': self.product.pk,
            'sku': sku,
            'slug': slug,
            'color_display_name': 'Black',
            'color_base_name': 'black',
            'stock': '0',
            'price': '99.00',
            'reduced_price': '0.00',
            'online': '',
            'description': '',
            'productImage-TOTAL_FORMS': '0',
            'productImage-INITIAL_FORMS': '0',
            'productImage-MIN_NUM_FORMS': '0',
            'productImage-MAX_NUM_FORMS': '1000',
            'productImage-2-TOTAL_FORMS': '0',
            'productImage-2-INITIAL_FORMS': '0',
            'productImage-2-MIN_NUM_FORMS': '0',
            'productImage-2-MAX_NUM_FORMS': '1000',
        }
        return c.post(self.add_url, data, follow=True)

    def _post_change(self, inst, slug='', new_slug=None):
        """POST to the change page, optionally setting a new slug value."""
        c = Client()
        c.force_login(self.su)
        url = reverse('admin:Product_productinstance_change', args=[inst.pk])
        data = {
            'product': self.product.pk,
            'sku': inst.sku,
            'slug': new_slug if new_slug is not None else slug,
            'color_display_name': inst.color_display_name,
            'color_base_name': inst.color_base_name,
            'stock': str(inst.stock),
            'price': str(inst.price),
            'reduced_price': str(inst.reduced_price),
            'online': '',
            'description': inst.description,
            'productImage-TOTAL_FORMS': '0',
            'productImage-INITIAL_FORMS': '0',
            'productImage-MIN_NUM_FORMS': '0',
            'productImage-MAX_NUM_FORMS': '1000',
            'productImage-2-TOTAL_FORMS': '0',
            'productImage-2-INITIAL_FORMS': '0',
            'productImage-2-MIN_NUM_FORMS': '0',
            'productImage-2-MAX_NUM_FORMS': '1000',
        }
        return c.post(url, data, follow=True)

    def test_new_instance_empty_slug_auto_generated(self):
        """Add a new SKU with empty slug → slug is auto-generated from SKU."""
        self._post_add('SFTEST001-BLK-001', slug='')
        inst = ProductInstance.objects.filter(sku='SFTEST001-BLK-001').first()
        self.assertIsNotNone(inst)
        self.assertIsNotNone(inst.slug)
        self.assertNotEqual(inst.slug, '')

    def test_clear_slug_on_existing_preserves_original(self):
        """Clear slug for an existing SKU → original slug preserved, URL unchanged."""
        inst = _instance(self.product, sku='SFTEST002-BLK-001')
        original_slug = inst.slug
        self.assertIsNotNone(original_slug)

        self._post_change(inst, slug='')  # submit empty slug

        inst.refresh_from_db()
        self.assertEqual(inst.slug, original_slug)

    def test_change_slug_to_new_value_saves(self):
        """Change slug to a new custom value → new slug is saved."""
        inst = _instance(self.product, sku='SFTEST003-BLK-001')
        self._post_change(inst, new_slug='my-custom-slug')
        inst.refresh_from_db()
        self.assertEqual(inst.slug, 'my-custom-slug')

    def test_color_img_not_required(self):
        """color_img can be omitted in add/change views without validation error."""
        resp = self._post_add('SFTEST004-BLK-001', slug='')
        # Should redirect (302 → 200 follow) not stay on form (which would mean error)
        inst = ProductInstance.objects.filter(sku='SFTEST004-BLK-001').first()
        self.assertIsNotNone(inst)
        self.assertIsNone(inst.color_img)


# ================================================================== alt autofill (symptom 3)

class AltAutofillModelSaveTest(TestCase):
    """ProductImage.save() auto-fills empty alt – the definitive path (not dead save_model)."""

    def test_alt_filled_on_model_save(self):
        """Saving ProductImage with empty alt fills it from model_number + color."""
        p = _product(model_number='ALTMDL01')
        inst = _instance(p, sku='ALTMDL01-BLK-001', color_display_name='Black Gold')
        img = ProductImage(
            productInstance=inst,
            image='product_images/fake.jpg',  # fake path; model save doesn't validate file
            alt='',
            image_type='carousel',
            sort_order=0,
        )
        img.save()
        self.assertEqual(img.alt, 'ALTMDL01 Black Gold')

    def test_existing_alt_not_overwritten_on_save(self):
        """Non-empty alt is preserved by ProductImage.save()."""
        p = _product(model_number='ALTMDL02')
        inst = _instance(p, sku='ALTMDL02-BLK-001', color_display_name='Crystal Blue')
        img = ProductImage(
            productInstance=inst,
            image='product_images/fake2.jpg',
            alt='Custom importer alt',
            image_type='carousel',
            sort_order=0,
        )
        img.save()
        self.assertEqual(img.alt, 'Custom importer alt')

    def test_alt_truncated_at_100_on_save(self):
        """Auto-generated alt is truncated to 100 chars by ProductImage.save()."""
        p = _product(model_number='ALTMDL03')
        inst = _instance(p, sku='ALTMDL03-BLK-001', color_display_name='C' * 95)
        img = ProductImage(
            productInstance=inst,
            image='product_images/fake3.jpg',
            alt='',
            image_type='carousel',
            sort_order=0,
        )
        img.save()
        self.assertLessEqual(len(img.alt), 100)


# ================================================================== SKU suggest (symptom 5/B)

class SuggestCopySkuTest(TestCase):
    """_suggest_copy_sku(): no -COPY, ≤20 chars, correct format, conflict-safe."""

    def setUp(self):
        from Product.admin_create import _suggest_copy_sku
        self._suggest = _suggest_copy_sku
        self.product = _product(model_number='A01078', price='99.00')

    def _make_inst(self, sku, base='black', product=None):
        return _instance(product or self.product, sku=sku,
                         color_base_name=base, color_display_name='Test')

    def test_no_copy_suffix(self):
        inst = self._make_inst('A01078-BLK-001')
        suggestion = self._suggest(inst)
        self.assertNotIn('-COPY', suggestion)
        self.assertNotIn('COPY', suggestion)

    def test_max_20_chars(self):
        inst = self._make_inst('A01078-BLK-001')
        suggestion = self._suggest(inst)
        self.assertLessEqual(len(suggestion), 20)

    def test_long_model_number_truncated(self):
        long_product = _product(model_number='AVERYLONGMOD001', price='99.00')
        # SKU must be ≤20 chars; use a short one independent of model_number
        inst = _instance(long_product, sku='LONGMDL-BLK-001',
                         color_base_name='black', color_display_name='Black')
        suggestion = self._suggest(inst)
        self.assertLessEqual(len(suggestion), 20)
        self.assertNotIn('-COPY', suggestion)

    def test_conflict_resolution_increments_sequence(self):
        """If 001 is taken, suggest 002."""
        inst = self._make_inst('A01078-BLK-001')
        suggestion_1 = self._suggest(inst)
        # Create the suggested SKU to force a conflict
        taken = _instance(self.product, sku=suggestion_1,
                          color_base_name='black', color_display_name='Black')
        suggestion_2 = self._suggest(inst)
        self.assertNotEqual(suggestion_1, suggestion_2)
        self.assertLessEqual(len(suggestion_2), 20)
        self.assertFalse(ProductInstance.objects.filter(sku=suggestion_2).exists())

    def test_overflow_fallback_max_20(self):
        """When all 001-999 are taken, fallback is still ≤20 chars."""
        from Product.admin_create import _suggest_copy_sku
        from unittest.mock import patch
        # Patch ProductInstance.objects.filter to always return truthy
        with patch('Product.admin_create.ProductInstance.objects') as mock_mgr:
            mock_mgr.filter.return_value.exists.return_value = True
            inst = self._make_inst('A01078-BLK-001')
            inst.product = self.product
            suggestion = _suggest_copy_sku(inst)
        self.assertLessEqual(len(suggestion), 20)

    def test_color_code_map_used(self):
        """Known color base names produce expected codes (BLK, BLU, GRY…)."""
        from Product.admin_create import _COLOR_CODE_MAP
        for base, expected_code in [('black', 'BLK'), ('blue', 'BLU'), ('gray', 'GRY'),
                                     ('green', 'GRE'), ('red', 'RED'), ('purple', 'PUR')]:
            inst = _instance(self.product, sku=f'A01078-{expected_code}-TST',
                             color_base_name=base, color_display_name='Test')
            suggestion = self._suggest(inst)
            self.assertIn(f'-{expected_code}-', suggestion,
                          f'Expected code {expected_code} for base={base}, got {suggestion!r}')
            inst.delete()

    def test_copy_sku_page_suggestion_no_copy(self):
        """copy_sku_view renders initial new_sku without -COPY."""
        inst = self._make_inst('A01078-BLK-050')
        su = _superuser('su_sug')
        c = Client()
        c.force_login(su)
        url = reverse('admin:Product_productinstance_copy', args=[inst.pk])
        resp = c.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertNotIn('-COPY', content)
        # Suggested value must appear somewhere in the form
        suggestion = self._suggest(inst)
        self.assertIn(suggestion, content)


# ================================================================== role permissions POST (symptom 7)

def _add_order_perm(user):
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    from Order.models import OrderInfo
    ct = ContentType.objects.get_for_model(OrderInfo)
    for perm in Permission.objects.filter(content_type=ct,
                                          codename__in=['view_orderinfo', 'change_orderinfo']):
        user.user_permissions.add(perm)


def _warehouse_with_order_perm(username='wh_rp'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    g, _ = Group.objects.get_or_create(name='仓库')
    u.groups.add(g)
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.auth.models import Permission
    ct_inst = ContentType.objects.get_for_model(ProductInstance)
    for perm in Permission.objects.filter(
        content_type=ct_inst,
        codename__in=['view_productinstance', 'change_productinstance'],
    ):
        u.user_permissions.add(perm)
    return u


def _cs_with_order_perm(username='cs_rp'):
    u = User.objects.create_user(f'{username}@test.com', 'pass123', is_staff=True)
    g, _ = Group.objects.get_or_create(name='客服')
    u.groups.add(g)
    _add_order_perm(u)
    return u


def _make_order(email='rp_test@test.com', order_number='RPTORD001'):
    from Order.models import OrderInfo
    from decimal import Decimal
    o = OrderInfo(
        email=email,
        order_number=order_number,
        order_status='PROCESSING',
        payment_status='PAID',
        shipping_company='Canada Post',
        tracking_number='',
        shipping_cost=Decimal('8.95'),
        sub_total=Decimal('100.00'),
        total_amount=Decimal('108.95'),
        refound_amount=Decimal('0'),
        comment='',
    )
    o._skip_totals = True
    o.save()
    return o


_INST_MGMT_FORMS = {
    'productImage-TOTAL_FORMS': '0',
    'productImage-INITIAL_FORMS': '0',
    'productImage-MIN_NUM_FORMS': '0',
    'productImage-MAX_NUM_FORMS': '1000',
    'productImage-2-TOTAL_FORMS': '0',
    'productImage-2-INITIAL_FORMS': '0',
    'productImage-2-MIN_NUM_FORMS': '0',
    'productImage-2-MAX_NUM_FORMS': '1000',
}

_ORDER_MGMT_FORMS = {
    'completeset_set-TOTAL_FORMS': '0',
    'completeset_set-INITIAL_FORMS': '0',
    'completeset_set-MIN_NUM_FORMS': '0',
    'completeset_set-MAX_NUM_FORMS': '0',
    'status_events-TOTAL_FORMS': '0',
    'status_events-INITIAL_FORMS': '0',
    'status_events-MIN_NUM_FORMS': '0',
    'status_events-MAX_NUM_FORMS': '0',
}


class WarehouseStockEditPostTest(TestCase):
    """Warehouse user: real admin POST changes stock, tampered fields ignored."""

    def setUp(self):
        self.product = _product(model_number='WHROLE01', price='99.00')
        self.inst = _instance(self.product, sku='WHROLE01-BLK-001')
        self.inst.price = Decimal('99.00')
        self.inst.stock = 5
        self.inst.online = False
        self.inst.save()
        self.wh = _warehouse_with_order_perm('wh_rp1')
        self.url = reverse('admin:Product_productinstance_change', args=[self.inst.pk])

    def _post(self, overrides=None):
        c = Client()
        c.force_login(self.wh)
        post_data = {**_INST_MGMT_FORMS, 'stock': '10'}
        if overrides:
            post_data.update(overrides)
        return c.post(self.url, post_data, follow=True)

    def test_stock_saved_successfully(self):
        """Warehouse user can POST a new stock value and it is saved."""
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.stock, 10)

    def test_tampered_price_ignored(self):
        """price field in POST is ignored (readonly for warehouse)."""
        self._post({'price': '999.00'})
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.price, Decimal('99.00'))

    def test_tampered_online_ignored(self):
        """online field in POST is ignored (readonly for warehouse)."""
        self._post({'online': 'on'})
        self.inst.refresh_from_db()
        self.assertFalse(self.inst.online)

    def test_tampered_sku_ignored(self):
        """sku field in POST is ignored (readonly for warehouse)."""
        self._post({'sku': 'HACKED-SKU-999'})
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.sku, 'WHROLE01-BLK-001')

    def test_tampered_reduced_price_ignored(self):
        """reduced_price field in POST is ignored (readonly for warehouse)."""
        self._post({'reduced_price': '0.01'})
        self.inst.refresh_from_db()
        self.assertEqual(self.inst.reduced_price, Decimal('0.00'))


class CsOrderEditPostTest(TestCase):
    """CS user: real admin POST changes allowed order fields; amount untouched."""

    def setUp(self):
        self.order = _make_order(order_number='CSROLE001')
        self.cs = _cs_with_order_perm('cs_rp2')
        self.url = reverse('admin:Order_orderinfo_change', args=[self.order.pk])

    def _post(self, overrides=None):
        c = Client()
        c.force_login(self.cs)
        post_data = {
            **_ORDER_MGMT_FORMS,
            'order_status': 'SHIPPED',
            'refound_status': '',
            'refound_amount': '0.00',
            'comment': 'CS note',
            'issue_order': '',
            '_skip_status_email': 'on',
        }
        if overrides:
            post_data.update(overrides)
        return c.post(self.url, post_data, follow=True)

    def test_order_status_saved(self):
        """CS user can POST order_status change."""
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, 'SHIPPED')

    def test_comment_saved(self):
        """CS user can POST comment change."""
        self._post({'comment': 'CS note updated'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.comment, 'CS note updated')

    def test_tampered_total_amount_ignored(self):
        """total_amount in POST is always ignored (readonly at admin class level)."""
        original_total = self.order.total_amount
        self._post({'total_amount': '0.01'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_amount, original_total)

    def test_tampered_shipping_company_ignored(self):
        """shipping_company not in CS whitelist → readonly → POST value ignored."""
        original_sc = self.order.shipping_company
        self._post({'shipping_company': 'HACKED COURIER'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.shipping_company, original_sc)
