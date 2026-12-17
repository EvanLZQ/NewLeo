"""Product import v1 (Product/services/product_import): check -> apply ->
rollback, retiring re-imported models, permissions, storefront lookups."""
import io
import shutil
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook
from PIL import Image
from rest_framework.test import APIClient

from Product.models import (ProductColorImg, ProductImage, ProductImportBatch, ProductInfo,
                            ProductInstance, ProductTag)
from Product.services import product_import as pi
from Product.services.product_import import report
from Product.services.product_import.schema import COLUMNS
from Product.services.product_import.validate import split_tags
from Supplier.models import SupplierInfo

KEYS = [c.key for c in COLUMNS]

BASE = {
    'supplier': '名迪-丹阳', 'description': 'The Urban Titan | Frames &quot;nice&quot;',
    'price': '24.95', 'rmb_price': '26', 'letter_size': 'M', 'lens_width': '54', 'bridge': '18',
    'temple_length': '150', 'lens_height': '42', 'frame_width': '148',
    'upper_wearable_width': '158', 'lower_wearable_width': '148', 'frame_weight': '15',
    'pd_lower_range': '60', 'pd_upper_range': '75', 'gender': 'Unisex', 'nose_pad': 'Adjustable',
    'frame_style': 'Full-Rim', 'bifocal': 'FALSE', 'shapes': 'Rectangle',
    'materials': 'TR90(PC,Ultem); Metal(Alloy)', 'color_base': 'black', 'stock': '15',
}


def row(model, sku, colour='Black', **kw):
    r = dict(BASE, model_number=model, sku=sku, color_display_name=colour, name=f'N{model}')
    r.update(kw)
    return r


def xlsx(rows, keys=KEYS, chinese_row=True):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Products'
    ws.append(keys)
    if chinese_row:
        zh = {c.key: c.zh for c in COLUMNS}
        ws.append([zh.get(k, k) for k in keys])
    for r in rows:
        ws.append([r.get(k) for k in keys])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = 'Products.xlsx'
    return buf


def img_bytes(size=(1200, 600), alpha=False, fmt='PNG'):
    if alpha:
        im = Image.new('RGBA', size, (0, 0, 0, 0))
        im.putpixel((1, 1), (0, 0, 0, 255))
    else:
        im = Image.new('RGB', size, (245, 245, 245))
        for x in range(size[0] // 6, size[0] * 5 // 6):
            im.putpixel((x, size[1] // 2), (0, 0, 0))
    buf = io.BytesIO()
    im.save(buf, fmt)
    return buf.getvalue()


def zipped(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    buf.seek(0)
    buf.name = 'images.zip'
    return buf


def run(rows, files=None, **opts):
    result = pi.check(xlsx(rows), zipped(files) if files else None, pi.Options(**opts))
    return result


class ImportTestBase(TestCase):
    def setUp(self):
        super().setUp()
        self._media = tempfile.mkdtemp()
        self._private = tempfile.mkdtemp()
        self._override = override_settings(MEDIA_ROOT=self._media, PRIVATE_MEDIA_ROOT=self._private)
        self._override.enable()
        SupplierInfo.objects.create(name='名迪-丹阳')
        for name, cat in [('Rectangle', 'Shape'), ('Oval', 'Shape'), ('Acetate', 'Material'),
                          ('TR90(PC,Ultem)', 'Material'), ('Metal(Alloy)', 'Material'),
                          ('Titanium(Alloy)', 'Material'), ('Sunglasses', 'Usage')]:
            ProductTag.objects.create(name=name, category=cat, slug=name.lower())

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media, ignore_errors=True)
        shutil.rmtree(self._private, ignore_errors=True)
        super().tearDown()

    def apply(self, rows, files=None, **opts):
        result = run(rows, files, **opts)
        self.assertTrue(result.ok, [i.message for i in result.issues.errors])
        return pi.apply(result)

    def media_files(self):
        return sorted(str(p.relative_to(self._media)) for p in Path(self._media).rglob('*')
                      if p.is_file() and 'product_imports' not in p.parts)

    def old_product(self, model='1450', skus=('1450-BLK-001',), tryon=True):
        p = ProductInfo.objects.create(
            model_number=model, name='Harlow', price='24.95', letter_size='M',
            string_size='50-20-145', frame_weight=30, frame_width=140, lens_width=50, bridge=20,
            temple_length=145, lens_height=40, upper_wearable_width=0, lower_wearable_width=0,
            pd_upper_range=88, nose_pad='Standard', frame_style='Full-Rim')
        for sku in skus:
            inst = ProductInstance.objects.create(product=p, sku=sku, slug=sku.lower(),
                                                  color_base_name='black',
                                                  color_display_name='Black-ash', online=True)
            if tryon:
                img = ProductImage(productInstance=inst, image_type='tryon', alt='t')
                img.image.save(f'tryon_{sku}.png', ContentFile(img_bytes((40, 20), alpha=True)))
        return p


class ParseValidateTests(ImportTestBase):
    def test_split_tags_keeps_tr90_together(self):
        self.assertEqual(split_tags('Rectangle,TR90(PC,Ultem),Metal(Alloy)'),
                         ['Rectangle', 'TR90(PC,Ultem)', 'Metal(Alloy)'])
        self.assertEqual(split_tags('TR90(PC,Ultem); Titanium (Alloy)'),
                         ['TR90(PC,Ultem)', 'Titanium (Alloy)'])

    def test_tr90_and_spaced_titanium_bind(self):
        batch = self.apply([row('3206', '3206-BLK-001',
                                materials='TR90(PC,Ultem),Titanium (Alloy)')])
        p = ProductInfo.objects.get(model_number='3206')
        self.assertEqual(sorted(t.name for t in p.productTag.all()),
                         ['Rectangle', 'TR90(PC,Ultem)', 'Titanium(Alloy)'])
        self.assertEqual(batch.summary['models_create'], 1)

    def test_html_entities_unescaped_and_string_size_built(self):
        self.apply([row('3206', '3206-BLK-001')])
        p = ProductInfo.objects.get(model_number='3206')
        self.assertIn('"nice"', p.description)
        self.assertEqual(p.string_size, '54-18-150')

    def test_long_multi_value_colour_is_an_error_and_nothing_is_written(self):
        result = run([row('3206', '3206-BLK-001', color_base='Yellow,Purple,Gold,Warm')])
        self.assertFalse(result.ok)
        self.assertTrue(any(i.column == 'color_base' for i in result.issues.errors))
        with self.assertRaises(ValueError):
            pi.apply(result)
        self.assertFalse(ProductInfo.objects.exists())

    def test_errors_are_per_row(self):
        result = run([row('3206', '3206-BLK-001', letter_size='XXL'),
                      row('3206', '3206-BLK-002', stock='500'),
                      row('3206', '3206-BLK-002')])
        cols = {(i.row, i.column) for i in result.issues.errors}
        self.assertIn((3, 'letter_size'), cols)
        self.assertIn((4, 'stock'), cols)
        self.assertIn((5, 'sku'), cols)            # duplicate SKU

    def test_unknown_supplier_and_tag_are_errors(self):
        result = run([row('3206', '3206-BLK-001', supplier='名迪', shapes='Hexagon')])
        cols = {i.column for i in result.issues.errors}
        self.assertEqual(cols, {'supplier', 'shapes'})

    def test_model_level_conflict_warns_and_takes_most_common(self):
        result = run([row('LS234', 'LS234-BLK-001', rmb_price='20'),
                      row('LS234', 'LS234-FLR-002', rmb_price='20', gender='Female'),
                      row('LS234', 'LS234-RED-003', rmb_price='24')])
        self.assertTrue(result.ok)
        conflicts = {c.column: c.chosen for c in result.validated.conflicts}
        self.assertEqual(conflicts, {'rmb_price': '20.00', 'gender': 'Unisex'})
        self.assertEqual(len([w for w in result.issues.warnings if '不一致' in w.message]), 2)
        pi.apply(result)
        self.assertEqual(ProductInfo.objects.get().rmb_price, Decimal('20'))

    def test_chinese_header_only_sheet(self):
        zh = [c.zh for c in COLUMNS]
        rows = [{c.zh: row('3206', '3206-BLK-001').get(c.key) for c in COLUMNS}]
        result = pi.check(xlsx(rows, keys=zh, chinese_row=False))
        self.assertTrue(result.ok, [i.message for i in result.issues.errors])


class ApplyTests(ImportTestBase):
    def files(self, sku, tryon=False):
        f = {f'{sku}/01-front.webp': img_bytes(fmt='WEBP'),
             f'{sku}/02-angle.webp': img_bytes(fmt='WEBP'),
             f'{sku}/03-side.webp': img_bytes(fmt='WEBP')}
        if tryon:
            f[f'{sku}/tryon.png'] = img_bytes((400, 120), alpha=True)
        return f

    def test_create_defaults_offline_and_images_in_order(self):
        self.apply([row('3206', '3206-BLK-001')], self.files('3206-BLK-001', tryon=True))
        inst = ProductInstance.objects.get(sku='3206-BLK-001')
        self.assertFalse(inst.online)
        self.assertEqual(inst.stock, 15)
        self.assertEqual(inst.price, Decimal('24.95'))
        self.assertEqual(inst.product.model_number, '3206')
        imgs = list(inst.productImage.all())
        self.assertEqual([(i.image_type, i.sort_order) for i in imgs],
                         [('tryon', 0), ('carousel', 1), ('carousel', 2), ('carousel', 3)])
        self.assertIn('01', inst.productImage.filter(image_type='carousel').first().image.name)

    def test_tryon_without_transparency_is_an_error(self):
        files = self.files('3206-BLK-001')
        files['3206-BLK-001/tryon.png'] = img_bytes((400, 120))
        result = run([row('3206', '3206-BLK-001')], files)
        self.assertFalse(result.ok)

    def test_empty_cells_do_not_change_existing_values(self):
        self.apply([row('3206', '3206-BLK-001')])
        update = {k: None for k in KEYS}
        update.update(model_number='3206', sku='3206-BLK-001', price='29.95')
        batch = self.apply([update])
        p = ProductInfo.objects.get(model_number='3206')
        self.assertEqual(p.name, 'N3206')
        self.assertEqual(p.price, Decimal('29.95'))
        self.assertEqual(batch.summary['models_update'], 1)
        self.assertEqual(sorted(t.name for t in p.productTag.all()),
                         ['Metal(Alloy)', 'Rectangle', 'TR90(PC,Ultem)'])

    def test_reimport_is_idempotent_and_keeps_tryon(self):
        files = self.files('3206-BLK-001', tryon=True)
        self.apply([row('3206', '3206-BLK-001')], files)
        inst = ProductInstance.objects.get()
        slug, images = inst.slug, sorted(inst.productImage.values_list('id', flat=True))
        result = run([row('3206', '3206-BLK-001')], files)
        self.assertEqual(result.plan.summary()['skus_unchanged'], 1)
        self.assertEqual(result.plan.summary()['models_unchanged'], 1)
        pi.apply(result)
        inst.refresh_from_db()
        self.assertEqual(inst.slug, slug)
        self.assertEqual(sorted(inst.productImage.values_list('id', flat=True)), images)
        self.assertEqual(ProductInfo.objects.count(), 1)

    def test_failure_rolls_back_database_and_files(self):
        files = self.files('3206-BLK-001')
        result = run([row('3206', '3206-BLK-001'), row('3206', '3206-BLK-002', 'Gold')], files)
        before = self.media_files()
        real = ProductInstance.objects.create

        def boom(**kw):
            if kw.get('sku') == '3206-BLK-002':
                raise RuntimeError('disk full')
            return real(**kw)
        with mock.patch.object(ProductInstance.objects, 'create', side_effect=boom):
            with self.assertRaises(RuntimeError):
                pi.apply(result)
        self.assertFalse(ProductInfo.objects.exists())
        self.assertFalse(ProductImportBatch.objects.exists())
        self.assertEqual(self.media_files(), before)

    def test_swatch_only_patch_for_existing_sku(self):
        # 1226 batch follow-up: SKUs imported without a swatch get one from a
        # sheet with only model_number / sku / swatch. Nothing else changes.
        self.apply([row('7115', '7115-FLR-003', 'Floral')], self.files('7115-FLR-003'))
        inst = ProductInstance.objects.get()
        self.assertIsNone(inst.color_img)
        product_before = ProductInfo.objects.values().get()
        images_before = list(inst.productImage.values_list('id', flat=True))
        patch = {k: None for k in KEYS}
        patch.update(model_number='7115', sku='7115-FLR-003', swatch='7115-flr-003.webp')
        files = {'_swatches/7115-flr-003.webp': img_bytes((80, 80), fmt='WEBP')}
        result = run([patch], files)
        s = result.plan.summary()
        self.assertEqual((s['skus_update'], s['swatches_new'], s['models_unchanged']), (1, 1, 1))
        batch = pi.apply(result)
        inst.refresh_from_db()
        self.assertEqual(inst.color_img.title, '7115-flr-003')
        self.assertEqual(inst.color_display_name, 'Floral')
        self.assertEqual(ProductInfo.objects.values().get(), product_before)
        self.assertEqual(list(inst.productImage.values_list('id', flat=True)), images_before)
        # same patch again: nothing to do, no second swatch
        again = run([patch], files).plan.summary()
        self.assertEqual((again['skus_unchanged'], again['swatches_new']), (1, 0))
        with self.captureOnCommitCallbacks(execute=True):
            pi.rollback_batch(batch)
        inst.refresh_from_db()
        self.assertIsNone(inst.color_img)
        self.assertEqual(ProductColorImg.objects.count(), 0)

    def test_swatch_from_zip_and_reuse_by_title(self):
        ProductColorImg.objects.create(title='Gold', color_img='product_color_images/gold.webp')
        files = {'_swatches/black-and-gold.webp': img_bytes((40, 40), fmt='WEBP')}
        self.apply([row('3206', '3206-BLK-001', swatch='black-and-gold.webp'),
                    row('3206', '3206-GLD-002', 'Gold')], files)
        a = ProductInstance.objects.get(sku='3206-BLK-001')
        b = ProductInstance.objects.get(sku='3206-GLD-002')
        self.assertEqual(a.color_img.title, 'Black')
        self.assertEqual(b.color_img.title, 'Gold')


class RetireTests(ImportTestBase):
    def test_retire_renames_old_skus_and_copies_tryon(self):
        old = self.old_product(skus=('1450-BLK-001', '1450-GRY-002'))
        result = run([row('1450', '1450-BLK-001')], retire='auto')
        self.assertTrue(result.ok)
        s = result.plan.summary()
        self.assertEqual((s['models_create'], s['skus_create'], s['retire_skus'], s['tryon_copies']),
                         (1, 1, 2, 1))
        batch = pi.apply(result)
        self.assertEqual(sorted(old.productInstance.values_list('sku', 'online')),
                         [('1450-BLK-001-V1', False), ('1450-GRY-002-V1', False)])
        new = ProductInstance.objects.get(sku='1450-BLK-001')
        self.assertNotEqual(new.product_id, old.pk)
        self.assertEqual(new.slug, '1450-blk-001')
        self.assertEqual(new.productImage.filter(image_type='tryon').count(), 1)
        # old record untouched apart from the SKU rename (try-on kept)
        old.refresh_from_db()
        self.assertEqual((old.name, old.pd_upper_range), ('Harlow', 88))
        self.assertEqual(ProductImage.objects.filter(productInstance__product=old,
                                                     image_type='tryon').count(), 2)

        # same file + same options again: nothing to do, old product not retired twice
        again = run([row('1450', '1450-BLK-001')], retire='auto')
        self.assertEqual(again.plan.summary()['retire_skus'], 0)
        self.assertEqual(again.plan.summary()['skus_unchanged'], 1)

        pi.rollback_batch(batch)
        self.assertEqual(sorted(old.productInstance.values_list('sku', 'online')),
                         [('1450-BLK-001', True), ('1450-GRY-002', True)])
        self.assertEqual(ProductInfo.objects.count(), 1)

    def test_without_retire_existing_sku_updates_old_product_with_warning(self):
        old = self.old_product()
        result = run([row('1450', '1450-BLK-001')])
        self.assertEqual(result.plan.summary()['models_update'], 1)
        self.assertTrue(any('将【更新】该产品' in w.message for w in result.issues.warnings))
        self.assertEqual(result.plan.models[0].product, old)

    def test_retire_only_listed_models(self):
        self.old_product('1450', ('1450-BLK-001',))
        self.old_product('1453', ('1453-BLK-001',))
        result = run([row('1450', '1450-BLK-001'), row('1453', '1453-BLK-001')], retire=('1450',))
        s = result.plan.summary()
        self.assertEqual((s['retire_skus'], s['models_create'], s['models_update']), (1, 1, 1))

    def test_storefront_picks_online_record_for_shared_model_number(self):
        self.old_product()
        batch = self.apply([row('1450', '1450-BLK-001', online='TRUE')], retire='auto')
        self.assertEqual(ProductInfo.objects.filter(model_number='1450').count(), 2)
        client = APIClient()
        r = client.get('/api/products/1450/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i['sku'] for i in r.json()['productInstance']], ['1450-BLK-001'])
        self.assertEqual(client.get('/api/reviews/product/1450').status_code, 200)
        self.assertEqual(client.get('/api/products/sku1450-BLK-001-V1/').status_code, 200)
        self.assertEqual(batch.status, 'applied')


class RollbackTests(ImportTestBase):
    def test_rollback_restores_updates_and_deletes_created(self):
        self.apply([row('3206', '3206-BLK-001')])
        before_files = self.media_files()
        files = {'3206-BLK-002/01-front.webp': img_bytes(fmt='WEBP')}
        update = row('3206', '3206-BLK-001', price='29.95', shapes='Oval', name='Sterling')
        batch = self.apply([update, row('3206', '3206-BLK-002', 'Gold')], files)
        p = ProductInfo.objects.get()
        self.assertEqual((p.name, [t.name for t in p.productTag.filter(category='Shape')]),
                         ('Sterling', ['Oval']))
        with self.captureOnCommitCallbacks(execute=True):
            pi.rollback_batch(batch)
        p.refresh_from_db()
        self.assertEqual((p.name, p.price), ('N3206', Decimal('24.95')))
        self.assertEqual([t.name for t in p.productTag.filter(category='Shape')], ['Rectangle'])
        self.assertFalse(ProductInstance.objects.filter(sku='3206-BLK-002').exists())
        self.assertEqual(self.media_files(), before_files)
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'rolled_back')

    def test_only_latest_batch(self):
        first = self.apply([row('3206', '3206-BLK-001')])
        self.apply([row('3207', '3207-BLK-001')])
        with self.assertRaises(pi.RollbackRefused):
            pi.rollback_batch(first)

    def test_refused_when_orders_use_new_sku(self):
        from Order.models import CompleteSet
        batch = self.apply([row('3206', '3206-BLK-001')])
        CompleteSet.objects.create(frame=ProductInstance.objects.get())
        self.assertTrue(pi.blockers(batch))
        with self.assertRaises(pi.RollbackRefused):
            pi.rollback_batch(batch)
        self.assertTrue(ProductInstance.objects.exists())


class CommandTests(ImportTestBase):
    def test_check_apply_rollback(self):
        path = Path(self._private) / 'p.xlsx'
        path.write_bytes(xlsx([row('3206', '3206-BLK-001')]).getvalue())
        out = io.StringIO()
        call_command('import_products', 'check', str(path), stdout=out)
        self.assertIn('新建 SKU: 1', out.getvalue())
        self.assertFalse(ProductInfo.objects.exists())
        with self.assertRaises(CommandError):
            call_command('import_products', 'apply', str(path), stdout=out)   # no --yes
        call_command('import_products', 'apply', str(path), '--yes', stdout=out)
        self.assertTrue(ProductInfo.objects.exists())
        call_command('import_products', 'rollback', '--yes', stdout=out)
        self.assertFalse(ProductInfo.objects.exists())

    def test_template_round_trips(self):
        path = Path(self._private) / 't.xlsx'
        call_command('import_products', 'template', str(path), stdout=io.StringIO())
        result = pi.check(io.BytesIO(path.read_bytes()))
        # every column is recognised, row 2 (Chinese headers) is skipped and the
        # example row is read; only its sample tag / swatch are unknown here
        self.assertFalse([i for i in result.issues.items if i.row in (1, 2)])
        self.assertEqual(list(result.validated.models), ['3206'])
        self.assertEqual({i.column for i in result.issues.errors}, {'shapes', 'swatch'})


class AdminTests(ImportTestBase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.su = User.objects.create_superuser('root@example.com', 'pw')
        self.staff = User.objects.create_user('staff@example.com', 'pw', is_staff=True)
        self.staff.user_permissions.set(
            __import__('django.contrib.auth.models', fromlist=['Permission']).Permission.objects.all())

    def test_staff_cannot_import(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('admin:Product_productinfo_import')).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin:Product_productinfo_import_template')).status_code, 403)
        # generic "Import from Excel" is superuser-only everywhere
        self.assertEqual(self.client.get(reverse('admin:Supplier_supplierinfo_import_xlsx')).status_code, 403)
        page = self.client.get(reverse('admin:Product_productinfo_changelist')).content.decode()
        self.assertNotIn('导入产品', page)
        self.assertNotIn('from Excel', page)

    def test_product_admins_have_no_generic_import(self):
        from django.urls import NoReverseMatch
        for name in ('productinfo', 'productinstance', 'producttag', 'productcolorimg'):
            with self.assertRaises(NoReverseMatch):
                reverse(f'admin:Product_{name}_import_xlsx')
        self.client.force_login(self.su)
        page = self.client.get(reverse('admin:Product_productinfo_changelist')).content.decode()
        self.assertEqual(page.count('导入产品'), 1)
        self.assertNotIn('from Excel', page)

    def test_check_then_apply_then_rollback(self):
        self.client.force_login(self.su)
        url = reverse('admin:Product_productinfo_import')
        r = self.client.post(url, {'action': 'check', 'excel_file': xlsx([row('3206', '3206-BLK-001')]),
                                   'retire': 'none', 'copy_tryon': 'on'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context['report']['ok'])
        self.assertFalse(ProductInfo.objects.exists())
        token = r.context['token']
        r = self.client.post(url, {'action': 'apply', 'token': token, 'retire': 'none'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ProductInstance.objects.get().sku, '3206-BLK-001')
        batch = ProductImportBatch.objects.get()
        rb = reverse('admin:Product_productinfo_import_rollback', args=[batch.pk])
        self.assertEqual(self.client.get(rb).status_code, 200)
        self.client.post(rb)
        self.assertFalse(ProductInfo.objects.exists())

    def test_report_markdown(self):
        md = report.to_markdown(report.build(run([row('3206', '3206-BLK-001')])))
        self.assertIn('新建 SKU | 1', md)


class SortOrderTests(ImportTestBase):
    def test_images_ordered_by_sort_order_then_id(self):
        p = self.old_product(tryon=False)
        inst = p.productInstance.get()
        second = ProductImage.objects.create(productInstance=inst, image='b.png', alt='b', sort_order=2)
        first = ProductImage.objects.create(productInstance=inst, image='a.png', alt='a', sort_order=1)
        self.assertEqual(list(inst.productImage.all()), [first, second])


class ConcurrencyLockTests(ImportTestBase):
    def test_excel_apply_and_rollback_acquire_shared_import_lock_and_revalidate(self):
        import importlib
        apply_mod = importlib.import_module('Product.services.product_import.apply')
        rollback_mod = importlib.import_module('Product.services.product_import.rollback')

        result = run([row('3206', '3206-BLK-001')])
        self.assertTrue(result.ok)

        # 1. pi.apply() and pi.rollback_batch() acquire the shared advisory lock
        with mock.patch.object(pi, 'acquire_import_lock', wraps=rollback_mod.acquire_import_lock) as lock_init, \
             mock.patch.object(apply_mod, 'acquire_import_lock', wraps=rollback_mod.acquire_import_lock) as lock_apply, \
             mock.patch.object(rollback_mod, 'acquire_import_lock', wraps=rollback_mod.acquire_import_lock) as lock_rb:
            batch = pi.apply(result)
            self.assertGreaterEqual(lock_init.call_count, 1)
            self.assertGreaterEqual(lock_apply.call_count, 1)
            pi.rollback_batch(batch)
            self.assertGreaterEqual(lock_rb.call_count, 1)

        # 2. Direct apply_plan() revalidates stale plan inside the locked transaction
        stale = run([row('3206', '3206-BLK-001')])
        self.assertTrue(stale.ok)
        # Concurrent write creates the same SKU after planning
        p = self.old_product('3206', skus=('3206-BLK-001',), tryon=False)
        with self.assertRaises(ValueError) as ctx:
            apply_mod.apply_plan(stale.plan, None)
        self.assertIn('已', str(ctx.exception))
        # Ensure original DB state untouched (no extra batch or model created)
        self.assertEqual(ProductInfo.objects.filter(pk=p.pk).count(), 1)
        self.assertEqual(ProductImportBatch.objects.filter(status='applied').count(), 0)

    def test_direct_apply_plan_rejects_renamed_sku_on_stale_update(self):
        import importlib
        apply_mod = importlib.import_module('Product.services.product_import.apply')

        self.apply([row('3206', '3206-BLK-001', 'Black', price='24.95')])
        inst = ProductInstance.objects.get(sku='3206-BLK-001')

        # Build a plan that updates 3206-BLK-001
        stale = run([row('3206', '3206-BLK-001', 'Matte Black', price='29.95')])
        self.assertTrue(stale.ok)
        self.assertEqual(stale.plan.summary()['skus_update'], 1)

        # Concurrently retire/rename the instance before direct apply_plan() runs
        ProductInstance.objects.filter(pk=inst.pk).update(
            sku='3206-BLK-001-V1', slug='3206-blk-001-v1', online=False,
        )

        with self.assertRaises(ValueError) as ctx:
            apply_mod.apply_plan(stale.plan, None)
        self.assertIn('3206-BLK-001', str(ctx.exception))
        self.assertIn('3206-BLK-001-V1', str(ctx.exception))

        # Renamed instance must remain untouched
        inst.refresh_from_db()
        self.assertEqual(inst.sku, '3206-BLK-001-V1')
        self.assertEqual(inst.color_display_name, 'Black')
        self.assertEqual(inst.product.price, Decimal('24.95'))
