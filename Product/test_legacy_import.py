import io
from decimal import Decimal
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch
import urllib.error

from PIL import Image
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from Product.models import (
    ProductColorImg,
    ProductImage,
    ProductImportBatch,
    ProductInfo,
    ProductInstance,
    ProductTag,
)
from Product.services.product_import import legacy, rollback_batch

FIXTURE_FILE = Path(__file__).resolve().parent / 'tests_data' / 'legacy_links.txt'
FIXTURE_LINKS = [line.strip() for line in FIXTURE_FILE.read_text(encoding='utf-8').splitlines() if line.strip()]
JQ1015_LINK, SPR_LINK, CG_BLUE_LINK, CG_TORTOISE_LINK = FIXTURE_LINKS


def _jpg_bytes(bg=(255, 255, 255), size=(240, 120)):
    im = Image.new('RGB', size, bg)
    w, h = size
    for y in range(h // 4, 3 * h // 4):
        for x in range(w // 4, 3 * w // 4):
            im.putpixel((x, y), (30, 30, 30))
    buf = io.BytesIO()
    im.save(buf, format='JPEG')
    return buf.getvalue()


def _png_bytes(with_alpha=True, size=(200, 90)):
    if with_alpha:
        im = Image.new('RGBA', size, (0, 0, 0, 0))
        w, h = size
        for y in range(h // 4, 3 * h // 4):
            for x in range(w // 4, 3 * w // 4):
                im.putpixel((x, y), (40, 40, 40, 255))
    else:
        im = Image.new('RGB', size, (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format='PNG')
    return buf.getvalue()


class LegacyLinkParserAndSecurityTests(TestCase):
    def test_parse_all_four_verbatim_fixtures(self):
        # 1. JQ1015: all 57 params, repeated keys, Chinese, multiline desc
        jq = legacy.parse_legacy_line(JQ1015_LINK, 1)
        self.assertEqual(jq['param_count'], 57)
        self.assertEqual(jq['sku_code'], 'JQ1015')
        self.assertEqual(jq['sku_name'], 'JQ1015 Matte Gray')
        self.assertEqual(jq['sku_original_color'], 'C2磨砂灰玳瑁腿')
        self.assertEqual(jq['c_id'], '1')
        self.assertEqual(jq['materials'], ['Acetate'])
        self.assertEqual(jq['shapes'], ['Rectangle'])
        self.assertIn('\r\n', jq['sku_desc'])
        self.assertEqual(len(jq['carousel_paths']), 4)
        self.assertEqual(jq['try_path'], 'try/2026-04-13/69dcc3511823c.png')
        unmapped_keys = {u['key'] for u in jq['unmapped']}
        self.assertIn('conditions[]', unmapped_keys)
        self.assertIn('style', unmapped_keys)
        self.assertIn('$sync_cn', unmapped_keys)
        self.assertIn('sku_ext', unmapped_keys)
        self.assertIn('sku_list_img', unmapped_keys)

        # 2. SPR-S660001 sunglasses (empty batch_number/title, zero wearable measurements, 2017 paths)
        spr = legacy.parse_legacy_line(SPR_LINK, 2)
        self.assertEqual(spr['sku_code'], 'SPR-S660001')
        self.assertEqual(spr['c_id'], '2')
        self.assertEqual(spr['sku_discount'], '5.00')
        self.assertEqual(spr['matche_standard'], '0')
        self.assertEqual(spr['matched_max'], '0')
        self.assertEqual(spr['shapes'], ['Cat-eye'])

        # 3 & 4. CG3201 clip-on set (bare path & full URL with admin.lookgorg.com, unknown params)
        cg1 = legacy.parse_legacy_line(CG_BLUE_LINK, 3)
        cg2 = legacy.parse_legacy_line(CG_TORTOISE_LINK, 4)
        self.assertEqual(cg1['sku_code'], 'CG3201 Clip-on Set')
        self.assertEqual(cg2['sku_code'], 'CG3201 Clip-on Set')
        self.assertEqual(cg1['c_id'], '3')
        self.assertEqual(cg1['materials'], ['TR90', 'Metal', 'Mixed_Materials'])
        self.assertEqual(cg1['shapes'], ['Rectangle', 'Square', 'Geometric'])
        cg_unmapped = {u['key']: u['value'] for u in cg1['unmapped']}
        self.assertEqual(cg_unmapped['recommend_id[]'], '3405, 3408, 3414')
        self.assertEqual(cg_unmapped['frame_attributes[]'], '4, 14')

        # Bare query string without /sku/add?
        bare_qs = JQ1015_LINK.split('?', 1)[1]
        bare = legacy.parse_legacy_line(bare_qs, 5)
        self.assertEqual(bare['sku_code'], 'JQ1015')
        self.assertEqual(bare['param_count'], 57)

    def test_clean_model_number_and_color_extraction(self):
        self.assertEqual(legacy.clean_model_number('CG3201 Clip-on Set'), 'CG3201')
        self.assertEqual(legacy.clean_model_number('JQ1015'), 'JQ1015')
        self.assertEqual(legacy.clean_model_number('SPR-S660001'), 'SPR-S660001')
        self.assertEqual(legacy.extract_color_display_name('JQ1015 Matte Gray', 'JQ1015'), 'Matte Gray')
        self.assertEqual(legacy.extract_color_display_name('SPR-S660001-translucent', 'SPR-S660001'), 'Translucent')
        self.assertEqual(legacy.extract_color_display_name('CG3201 Clip-on Set Blue', 'CG3201 Clip-on Set'), 'Blue')
        self.assertEqual(legacy.extract_color_display_name('CG3201 Clip-on Set Tortoise', 'CG3201 Clip-on Set'), 'Tortoise')

    def test_image_download_allowlist_and_redirect_rejection(self):
        # Reject other hosts, absolute paths, traversal, backslashes, query strings
        for bad in (
            'https://evil.example/uploads/a.jpg',
            'http://cdn.leoptique.com/uploads/a.jpg',
            '/etc/passwd',
            'carousel/../secret.jpg',
            'carousel/2026-04-13/a.jpg?token=1',
            'carousel\\2026\\a.jpg',
            '',
        ):
            with self.assertRaises(ValueError, msg=f'should reject {bad!r}'):
                legacy.validate_legacy_image_path(bad)

        # Valid path builds strict cdn.leoptique.com URL
        self.assertEqual(
            legacy.build_legacy_image_url('carousel/2026-04-13/69dcc359c6b96.jpg'),
            'https://cdn.leoptique.com/uploads/carousel/2026-04-13/69dcc359c6b96.jpg',
        )

        # Redirect is rejected by _NoRedirectHandler / status >= 300
        class _RedirectOpener:
            def open(self, req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 302, 'Found', {}, None)

        with self.assertRaises(ValueError) as ctx:
            legacy.download_legacy_image('carousel/2026-04-13/a.jpg', opener=_RedirectOpener())
        self.assertIn('禁止跳转', str(ctx.exception))

        # Oversize payload (>10 MB) is rejected while streaming
        class _HugeResp:
            status = 200
            def __init__(self):
                self._sent = 0
            def geturl(self):
                return 'https://cdn.leoptique.com/uploads/carousel/big.jpg'
            def read(self, n):
                if self._sent > 2048:
                    return b''
                self._sent += n
                return b'x' * n
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class _HugeOpener:
            def open(self, req, timeout=None):
                return _HugeResp()

        with self.assertRaises(ValueError) as ctx2:
            legacy.download_legacy_image('carousel/big.jpg', max_bytes=1024, opener=_HugeOpener())
        self.assertIn('上限', str(ctx2.exception))

        # Total download deadline exceeded is rejected even if each chunk is small
        class _SlowResp:
            status = 200
            def geturl(self):
                return 'https://cdn.leoptique.com/uploads/carousel/slow.jpg'
            def read(self, n):
                return b'x' * 16
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class _SlowOpener:
            def open(self, req, timeout=None):
                return _SlowResp()

        with patch.object(legacy.time, 'monotonic', side_effect=[100.0, 100.5, 105.0]):
            with self.assertRaises(ValueError) as ctx3:
                legacy.download_legacy_image(
                    'carousel/slow.jpg', deadline_seconds=2.0, opener=_SlowOpener(),
                )
        self.assertIn('超时', str(ctx3.exception))


class LegacyImportFlowAndRollbackTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='elw_legacy_test_')
        self.media_dir = Path(self.tmpdir) / 'media'
        self.priv_dir = Path(self.tmpdir) / 'private'
        self.media_dir.mkdir()
        self.priv_dir.mkdir()
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.settings_cm = override_settings(
            MEDIA_ROOT=str(self.media_dir),
            PRIVATE_MEDIA_ROOT=str(self.priv_dir),
        )
        self.settings_cm.enable()
        self.addCleanup(self.settings_cm.disable)

        User = get_user_model()
        self.superuser = User.objects.create_superuser(username='boss@example.com', password='pw')
        self.staff = User.objects.create_user(username='staff@example.com', password='pw', is_staff=True)

        SupplierInfo = apps.get_model('Supplier', 'SupplierInfo')
        self.supplier = SupplierInfo.objects.create(name='Test Factory')

        # Existing Material & Shape tags matching the new DB vocabulary
        for name in ('Acetate', 'Metal(Alloy)', 'TR90(PC,Ultem)', 'Titanium(Alloy)', 'Mixed-Materials'):
            ProductTag.objects.create(category='Material', name=name, slug=f'mat-{name.lower()[:12]}')
        for name in ('Rectangle', 'Cat-Eye', 'Square', 'Geometric'):
            ProductTag.objects.create(category='Shape', name=name, slug=f'shp-{name.lower()}')

        self.swatch_grey = ProductColorImg.objects.create(
            title='Matte Gray',
            color_img=SimpleUploadedFile('grey.png', _png_bytes(with_alpha=False), content_type='image/png'),
        )

        # Existing JQ1015 ("Dexter") model with 3 SKUs matching live catalog
        self.jq_model = ProductInfo.objects.create(
            supplier=self.supplier,
            model_number='JQ1015',
            name='Dexter',
            category=ProductInfo.CATEGORY_OPTICAL,
            price=Decimal('25.00'),
            rmb_price=Decimal('28.00'),
            description='Original Dexter description',
            letter_size='M',
            string_size='53-17-148',
            frame_weight=29,
            frame_width=133,
            lens_width=53,
            bridge=17,
            temple_length=148,
            lens_height=37,
            upper_wearable_width=134,
            lower_wearable_width=126,
            gender='Unisex',
            nose_pad='Standard',
            frame_style='Full-Rim',
        )
        self.jq_blk = ProductInstance.objects.create(
            product=self.jq_model, sku='JQ1015-BLK-001', price=Decimal('25.00'),
            color_base_name='black', color_display_name='Black', stock=5, online=True,
        )
        self.jq_gry = ProductInstance.objects.create(
            product=self.jq_model, sku='JQ1015-GRY-002', price=Decimal('25.00'),
            color_base_name='gray', color_display_name='Matte Gray', stock=10, online=True,
            color_img=self.swatch_grey,
        )
        self.jq_gry3 = ProductInstance.objects.create(
            product=self.jq_model, sku='JQ1015-GRY-003', price=Decimal('25.00'),
            color_base_name='gray', color_display_name='Translucent Gray', stock=3, online=True,
        )
        self.old_carousel = ProductImage.objects.create(
            productInstance=self.jq_gry,
            image=SimpleUploadedFile('old_front.jpg', _jpg_bytes(bg=(245, 245, 245)), content_type='image/jpeg'),
            alt='old front', image_type='carousel', sort_order=0, white_background=False,
        )
        self.old_tryon = ProductImage.objects.create(
            productInstance=self.jq_gry,
            image=SimpleUploadedFile('old_tryon.png', _png_bytes(with_alpha=True), content_type='image/png'),
            alt='old tryon', image_type='tryon', sort_order=0, white_background=False,
        )

    def _mock_fetcher(self, white_bg=True, tryon_alpha=True):
        fetched_paths = []
        def _fetch(rel_path):
            fetched_paths.append(rel_path)
            if rel_path.startswith('try/'):
                return _png_bytes(with_alpha=tryon_alpha)
            return _jpg_bytes(bg=(255, 255, 255) if white_bg else (245, 245, 245))
        return _fetch, fetched_paths

    def test_jq1015_existing_color_defaults_skip_and_replace_images_with_rollback(self):
        fetcher, fetched = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        token, meta = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher)

        # sku_list_img must NEVER be downloaded
        self.assertTrue(all(not p.startswith('list/') for p in fetched))
        self.assertEqual(len(fetched), 5)  # 4 carousel + 1 tryon

        m = meta['models'][0]
        self.assertEqual(m['existing_product_id'], self.jq_model.pk)
        self.assertEqual(m['name'], 'Dexter')  # existing model keeps its name
        self.assertEqual(m['lower_wearable_width'], 126)  # matche_standard 130 - 4
        r = m['rows'][0]
        self.assertEqual(r['matched_sku'], 'JQ1015-GRY-002')
        self.assertEqual(r['action'], 'skip')  # default = SKIP
        self.assertEqual(len(r['carousel_images']), 4)
        self.assertTrue(all(img['white_background'] for img in r['carousel_images']))

        # Choose "只换图片" (replace_images)
        post = QueryDict(mutable=True)
        post['r_0_0_action'] = 'replace_images'
        post['r_0_0_target_instance_id'] = str(self.jq_gry.pk)
        batch, res = legacy.apply_legacy_batch(token, post, user=self.superuser)

        self.jq_model.refresh_from_db()
        self.jq_gry.refresh_from_db()
        # Prices, stock, online, name, description remain UNCHANGED
        self.assertEqual(self.jq_model.name, 'Dexter')
        self.assertEqual(self.jq_model.description, 'Original Dexter description')
        self.assertEqual(self.jq_gry.price, Decimal('25.00'))
        self.assertEqual(self.jq_gry.stock, 10)
        self.assertTrue(self.jq_gry.online)

        new_carousels = list(self.jq_gry.productImage.filter(image_type='carousel'))
        self.assertEqual(len(new_carousels), 4)
        self.assertTrue(all(img.white_background for img in new_carousels))
        new_tryons = list(self.jq_gry.productImage.filter(image_type='tryon'))
        self.assertEqual(len(new_tryons), 1)
        self.assertFalse(new_tryons[0].white_background)

        # Old image file was preserved on disk for rollback
        old_name = self.old_carousel.image.name
        self.assertTrue(default_storage.exists(old_name))

        # Rollback restores the original carousel + tryon rows and removes the new ones
        rollback_batch(batch, user=self.superuser)
        restored_carousels = list(self.jq_gry.productImage.filter(image_type='carousel'))
        self.assertEqual(len(restored_carousels), 1)
        self.assertEqual(restored_carousels[0].image.name, old_name)
        self.assertFalse(restored_carousels[0].white_background)
        restored_tryons = list(self.jq_gry.productImage.filter(image_type='tryon'))
        self.assertEqual(len(restored_tryons), 1)
        self.assertEqual(restored_tryons[0].image.name, self.old_tryon.image.name)

    def test_sunglasses_and_clipon_fixtures_create_offline_and_rollback(self):
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        raw_text = '\n'.join([SPR_LINK, CG_BLUE_LINK, CG_TORTOISE_LINK])
        token, meta = legacy.stage_legacy_batch(raw_text, user_id=self.superuser.pk, fetcher=fetcher)

        # 2 models: SPR-S660001 (1 colour) and CG3201 Clip-on Set (2 colours under ONE model)
        self.assertEqual(len(meta['models']), 2)
        spr_m, cg_m = meta['models']

        # Sunglasses checks
        self.assertEqual(spr_m['category'], ProductInfo.CATEGORY_SUNGLASSES)
        self.assertEqual(spr_m['model_number'], 'SPR-S660001')
        self.assertEqual(spr_m['supplier_id'], '')  # never guessed
        self.assertEqual(spr_m['nose_pad'], '')  # nosepad_type=2 requires choice
        self.assertEqual(spr_m['upper_wearable_width'], 0)
        self.assertTrue(any('请确认' in w for w in spr_m['warnings']))
        spr_r = spr_m['rows'][0]
        self.assertEqual(spr_r['reduced_price'], '0')  # default NOT applied
        self.assertEqual(spr_r['discount_suggestion'], '19.95')

        # Clip-on set checks (2 colours grouped under 1 model)
        self.assertEqual(cg_m['category'], ProductInfo.CATEGORY_CLIPON)
        self.assertEqual(cg_m['model_number'], 'CG3201')  # cleaned, <=20 chars
        self.assertEqual(cg_m['name'], 'CG3201 Clip-on Set')  # keeps original name
        self.assertEqual(len(cg_m['rows']), 2)
        self.assertEqual(cg_m['rows'][0]['color_display_name'], 'Blue')
        self.assertEqual(cg_m['rows'][0]['color_base_name'], 'blue')
        self.assertEqual(cg_m['rows'][0]['sku'], 'CG3201-BLU-001')
        self.assertEqual(cg_m['rows'][1]['color_display_name'], 'Tortoise')
        self.assertEqual(cg_m['rows'][1]['color_base_name'], 'yellow')
        self.assertEqual(cg_m['rows'][1]['sku'], 'CG3201-TOR-001')

        # Attempting apply without supplier/nosepad/color_base MUST fail validation
        with self.assertRaises(legacy.LegacyImportError) as ctx:
            legacy.apply_legacy_batch(token, QueryDict(''), user=self.superuser)
        err_text = ' '.join(ctx.exception.errors)
        self.assertIn('供应商', err_text)
        self.assertIn('鼻托', err_text)
        self.assertIn('基础色', err_text)

        # Now supply required admin selections (including required swatch) and apply
        post = QueryDict(mutable=True)
        post['m_0_supplier_id'] = str(self.supplier.pk)
        post['m_0_nose_pad'] = 'Standard'
        post['r_0_0_color_base_name'] = 'white'
        post['r_0_0_color_img_id'] = str(self.swatch_grey.pk)
        post['r_0_0_sku'] = 'SPR-S660001-CLR-001'
        post['m_1_supplier_id'] = str(self.supplier.pk)
        post['m_1_nose_pad'] = 'Adjustable'
        post['r_1_0_color_img_id'] = str(self.swatch_grey.pk)
        post['r_1_1_color_img_id'] = str(self.swatch_grey.pk)
        batch, result = legacy.apply_legacy_batch(token, post, user=self.superuser)

        self.assertEqual(batch.summary['models_create'], 2)
        self.assertEqual(batch.summary['skus_create'], 3)

        # Verify SPR sunglasses created offline with category='sunglasses' and reduced_price=0
        spr_obj = ProductInfo.objects.get(model_number='SPR-S660001')
        self.assertEqual(spr_obj.category, 'sunglasses')
        self.assertEqual(spr_obj.rmb_price, Decimal('33.00'))
        spr_inst = spr_obj.productInstance.get()
        self.assertFalse(spr_inst.online)
        self.assertEqual(spr_inst.reduced_price, Decimal('0'))
        self.assertEqual(spr_inst.stock, 2)
        self.assertEqual(set(spr_obj.productTag.values_list('name', flat=True)), {'Acetate', 'Cat-Eye'})

        # Verify CG3201 clip-on created as ONE model with TWO offline colours
        cg_obj = ProductInfo.objects.get(model_number='CG3201')
        self.assertEqual(cg_obj.category, 'clipon')
        self.assertEqual(cg_obj.name, 'CG3201 Clip-on Set')
        cg_skus = list(cg_obj.productInstance.order_by('sku'))
        self.assertEqual([i.sku for i in cg_skus], ['CG3201-BLU-001', 'CG3201-TOR-001'])
        self.assertTrue(all(not i.online for i in cg_skus))
        self.assertEqual(
            set(cg_obj.productTag.values_list('name', flat=True)),
            {'TR90(PC,Ultem)', 'Metal(Alloy)', 'Mixed-Materials', 'Rectangle', 'Square', 'Geometric'},
        )

        # Rollback removes both models, all 3 SKUs, and all created images
        rollback_batch(batch, user=self.superuser)
        self.assertFalse(ProductInfo.objects.filter(model_number='SPR-S660001').exists())
        self.assertFalse(ProductInfo.objects.filter(model_number='CG3201').exists())
        self.assertEqual(ProductImportBatch.objects.get(pk=batch.pk).status, ProductImportBatch.STATUS_ROLLED_BACK)

    def test_tryon_without_alpha_and_grey_white_bg_detection(self):
        # Grey 245 carousel -> white_background=False; opaque try-on -> rejected with row error
        fetcher, _ = self._mock_fetcher(white_bg=False, tryon_alpha=False)
        token, meta = legacy.stage_legacy_batch(SPR_LINK, user_id=self.superuser.pk, fetcher=fetcher)
        row = meta['models'][0]['rows'][0]
        self.assertTrue(all(not img['white_background'] for img in row['carousel_images']))
        self.assertIsNone(row['tryon_image'])
        self.assertTrue(any('透明' in e for e in row['errors']))

        # Cannot apply a row that has image errors
        post = QueryDict(mutable=True)
        post['m_0_supplier_id'] = str(self.supplier.pk)
        post['m_0_nose_pad'] = 'Standard'
        post['r_0_0_color_base_name'] = 'white'
        with self.assertRaises(legacy.LegacyImportError) as ctx:
            legacy.apply_legacy_batch(token, post, user=self.superuser)
        self.assertTrue(any('透明' in e for e in ctx.exception.errors))

    def test_kids_gender_and_unknown_category_and_stock_clamping_and_duplicates(self):
        link = (
            'sku_name=KID100+Blue&sku_code=KID100&c_id=99&p_id=5&original_price=10.00'
            '&sku_sale_price=19.95&sku_discount=0&nosepad_type=1&gender=4&size=S'
            '&bridge=16&lens_width=46&frame_width=120&temple_length=130&lens_height=34'
            '&frame_weight=15&pd_range=50-62&featrue=No&matche_standard=118&matched_max=122'
            '&matched_min=0&rim=2&material%5B%5D=Wood&cur_stock_num=150&id=999'
        )
        # Paste the same link twice to verify in-batch duplicate detection
        token, meta = legacy.stage_legacy_batch(f'{link}\n{link}', user_id=self.superuser.pk, fetcher=self._mock_fetcher()[0])
        m = meta['models'][0]
        self.assertEqual(m['category'], '')  # unknown c_id -> must pick
        self.assertEqual(m['gender'], '')  # Kids (4) -> must pick
        self.assertEqual(m['nose_pad'], 'Standard')  # nosepad_type=1 auto-prefilled
        self.assertEqual(m['frame_style'], 'Semi-Rimless')  # rim=2
        self.assertEqual(m['material_unknown'], ['Wood'])  # never auto-created
        self.assertFalse(ProductTag.objects.filter(name='Wood').exists())
        self.assertEqual(m['rows'][0]['stock'], 100)  # clamped from 150 -> 100
        self.assertEqual(m['rows'][1]['action'], 'skip')  # duplicate defaults to skip
        self.assertIn('重复', m['rows'][1]['duplicate_reason'])

    def test_admin_permissions_and_end_to_end_http_flow(self):
        url = reverse('admin:Product_productinfo_import_legacy')

        # Non-superuser staff gets 403
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'step': 'parse', 'links_text': JQ1015_LINK}).status_code, 403)

        # Superuser GET
        self.client.force_login(self.superuser)
        res_get = self.client.get(url)
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, '旧网站链接导入')

        # Superuser POST parse (mocking download_legacy_image so zero network calls)
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        with patch.object(legacy, 'download_legacy_image', side_effect=fetcher):
            res_parse = self.client.post(url, {'step': 'parse', 'links_text': SPR_LINK})
        self.assertEqual(res_parse.status_code, 200)
        self.assertContains(res_parse, '成本价（币种未确认，可能是人民币）')
        self.assertContains(res_parse, '未导入的旧站字段')
        self.assertContains(res_parse, '白底 ✓')

        # Preview thumbnail URL works for owning superuser with nosniff, 403 for non-superuser
        token = res_parse.context['token']
        staged_file = res_parse.context['preview']['models'][0]['rows'][0]['carousel_images'][0]['staged_file']
        prev_url = reverse('admin:Product_productinfo_import_legacy_preview', args=[token, staged_file])
        res_img = self.client.get(prev_url)
        self.assertEqual(res_img.status_code, 200)
        self.assertEqual(res_img['Content-Type'], 'image/jpeg')
        self.assertEqual(res_img['X-Content-Type-Options'], 'nosniff')

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(prev_url).status_code, 403)

        # Superuser POST apply -> result page with admin links
        self.client.force_login(self.superuser)
        res_apply = self.client.post(url, {
            'step': 'apply',
            'token': token,
            'm_0_supplier_id': str(self.supplier.pk),
            'm_0_nose_pad': 'Standard',
            'r_0_0_color_base_name': 'white',
            'r_0_0_color_img_id': str(self.swatch_grey.pk),
            'r_0_0_sku': 'SPR-S660001-CLR-001',
        })
        self.assertEqual(res_apply.status_code, 200)
        self.assertContains(res_apply, '导入成功')
        self.assertContains(res_apply, 'SPR-S660001-CLR-001')
        self.assertContains(res_apply, '回滚本批次')

    def test_update_data_preserves_online_and_reduced_price_updates_tags_and_rolls_back(self):
        # Give existing JQ1015 an active reduced_price and initial tags
        self.jq_gry.reduced_price = Decimal('19.95')
        self.jq_gry.save()
        mat_metal = ProductTag.objects.get(category='Material', name='Metal(Alloy)')
        mat_ace = ProductTag.objects.get(category='Material', name='Acetate')
        shp_sq = ProductTag.objects.get(category='Shape', name='Square')
        shp_rect = ProductTag.objects.get(category='Shape', name='Rectangle')
        mat_metal.product.add(self.jq_model)
        shp_sq.product.add(self.jq_model)

        # Confirm page must show clear red warning for currently online SKU
        url = reverse('admin:Product_productinfo_import_legacy')
        self.client.force_login(self.superuser)
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        with patch.object(legacy, 'download_legacy_image', side_effect=fetcher):
            res_parse = self.client.post(url, {'step': 'parse', 'links_text': JQ1015_LINK})
        self.assertEqual(res_parse.status_code, 200)
        self.assertContains(res_parse, '该颜色正在销售，更新会立即生效')
        token = res_parse.context['token']
        # Preview prefills existing reduced_price rather than 0
        self.assertEqual(res_parse.context['preview']['models'][0]['rows'][0]['reduced_price'], '19.95')

        # Invalid supplier or invalid swatch or wrong-category tag must be rejected
        bad_post = QueryDict(mutable=True)
        bad_post['m_0_supplier_id'] = '999999'
        bad_post['m_0_tags_present'] = '1'
        bad_post.setlist('m_0_material_tags', [str(shp_rect.pk)])  # Shape tag in Material slot!
        bad_post['r_0_0_action'] = 'update'
        bad_post['r_0_0_target_instance_id'] = str(self.jq_gry.pk)
        bad_post['r_0_0_color_img_id'] = '999999'
        with self.assertRaises(legacy.LegacyImportError) as bad_ctx:
            legacy.apply_legacy_batch(token, bad_post, user=self.superuser)
        bad_text = ' '.join(bad_ctx.exception.errors)
        self.assertIn('供应商无效', bad_text)
        self.assertIn('色块无效', bad_text)
        self.assertIn('Material', bad_text)

        # Update without touching reduced_price -> keeps existing 19.95 AND keeps online=True
        post1 = QueryDict(mutable=True)
        post1['m_0_supplier_id'] = str(self.supplier.pk)
        post1['m_0_nose_pad'] = 'Standard'
        post1['m_0_tags_present'] = '1'
        post1.setlist('m_0_material_tags', [str(mat_ace.pk)])
        post1.setlist('m_0_shape_tags', [str(shp_rect.pk)])
        post1['r_0_0_action'] = 'update'
        post1['r_0_0_target_instance_id'] = str(self.jq_gry.pk)
        post1['r_0_0_color_img_id'] = str(self.swatch_grey.pk)
        post1['r_0_0_price'] = '27.95'
        post1['r_0_0_stock'] = '18'
        batch1, _ = legacy.apply_legacy_batch(token, post1, user=self.superuser)

        self.jq_gry.refresh_from_db()
        self.jq_model.refresh_from_db()
        self.assertTrue(self.jq_gry.online)  # online status preserved!
        self.assertEqual(self.jq_gry.price, Decimal('27.95'))
        self.assertEqual(self.jq_gry.reduced_price, Decimal('19.95'))  # preserved!
        self.assertEqual(self.jq_gry.stock, 18)
        self.assertEqual(set(self.jq_model.productTag.values_list('name', flat=True)), {'Acetate', 'Rectangle'})

        # Rollback restores tags, price, stock, and model fields
        rollback_batch(batch1, user=self.superuser)
        self.jq_gry.refresh_from_db()
        self.jq_model.refresh_from_db()
        self.assertTrue(self.jq_gry.online)
        self.assertEqual(self.jq_gry.price, Decimal('25.00'))
        self.assertEqual(self.jq_gry.reduced_price, Decimal('19.95'))
        self.assertEqual(self.jq_gry.stock, 10)
        self.assertEqual(set(self.jq_model.productTag.values_list('name', flat=True)), {'Metal(Alloy)', 'Square'})

        # Now explicitly change reduced_price, validate >= price rejection, then rollback
        token2, _ = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher)
        bad_disc = QueryDict(mutable=True)
        bad_disc['m_0_supplier_id'] = str(self.supplier.pk)
        bad_disc['m_0_nose_pad'] = 'Standard'
        bad_disc['r_0_0_action'] = 'update'
        bad_disc['r_0_0_target_instance_id'] = str(self.jq_gry.pk)
        bad_disc['r_0_0_color_img_id'] = str(self.swatch_grey.pk)
        bad_disc['r_0_0_price'] = '25.00'
        bad_disc['r_0_0_reduced_price'] = '25.00'
        with self.assertRaises(legacy.LegacyImportError) as disc_ctx:
            legacy.apply_legacy_batch(token2, bad_disc, user=self.superuser)
        self.assertIn('折后价', ' '.join(disc_ctx.exception.errors))

        good_disc = bad_disc.copy()
        good_disc['r_0_0_reduced_price'] = '17.50'
        batch2, _ = legacy.apply_legacy_batch(token2, good_disc, user=self.superuser)
        self.jq_gry.refresh_from_db()
        self.assertEqual(self.jq_gry.reduced_price, Decimal('17.50'))

        rollback_batch(batch2, user=self.superuser)
        self.jq_gry.refresh_from_db()
        self.assertEqual(self.jq_gry.reduced_price, Decimal('19.95'))

    def test_cross_model_target_tampering_rejected(self):
        other_model = ProductInfo.objects.create(
            supplier=self.supplier, model_number='OTHER99', name='Other Frame',
            price=Decimal('30.00'), letter_size='M', string_size='52-18-140',
            frame_weight=20, frame_width=136, lens_width=52, bridge=18,
            temple_length=140, lens_height=40, upper_wearable_width=140,
            lower_wearable_width=132, gender='Unisex', nose_pad='Standard',
            frame_style='Full-Rim',
        )
        other_inst = ProductInstance.objects.create(
            product=other_model, sku='OTHER99-BLK-001', price=Decimal('30.00'),
            color_base_name='black', color_display_name='Black', stock=5, online=True,
            color_img=self.swatch_grey,
        )
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        token, _ = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher)

        for action in ('replace_images', 'update'):
            post = QueryDict(mutable=True)
            post['m_0_supplier_id'] = str(self.supplier.pk)
            post['r_0_0_action'] = action
            post['r_0_0_target_instance_id'] = str(other_inst.pk)
            post['r_0_0_color_img_id'] = str(self.swatch_grey.pk)
            with self.assertRaises(legacy.LegacyImportError) as ctx:
                legacy.apply_legacy_batch(token, post, user=self.superuser)
            self.assertIn('不属于当前型号', ' '.join(ctx.exception.errors))

        other_inst.refresh_from_db()
        self.assertEqual(other_inst.productImage.count(), 0)
        self.assertEqual(other_inst.price, Decimal('30.00'))

    def test_other_superuser_cannot_access_staging_token(self):
        User = get_user_model()
        other_su = User.objects.create_superuser(username='other_su@example.com', password='pw')
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        token, meta = legacy.stage_legacy_batch(SPR_LINK, user_id=self.superuser.pk, fetcher=fetcher)
        staged_file = meta['models'][0]['rows'][0]['carousel_images'][0]['staged_file']

        self.client.force_login(other_su)
        prev_url = reverse('admin:Product_productinfo_import_legacy_preview', args=[token, staged_file])
        self.assertEqual(self.client.get(prev_url).status_code, 404)

        with self.assertRaises(legacy.LegacyImportError) as ctx:
            legacy.apply_legacy_batch(token, QueryDict(''), user=other_su)
        self.assertIn('不存在', ' '.join(ctx.exception.errors))

    def test_csrf_enforced_on_legacy_import_post(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.superuser)
        url = reverse('admin:Product_productinfo_import_legacy')
        res = csrf_client.post(url, {'step': 'parse', 'links_text': JQ1015_LINK})
        self.assertEqual(res.status_code, 403)

    def test_malicious_legacy_text_is_escaped_in_confirm_html(self):
        xss_link = (
            'sku_name=XSS1+%3Cscript%3Ealert(1)%3C%2Fscript%3E&sku_code=XSS1&c_id=1&p_id=1'
            '&original_price=10&sku_sale_price=25&sku_discount=0&nosepad_type=1&gender=1&size=M'
            '&bridge=18&lens_width=52&frame_width=138&temple_length=140&lens_height=40'
            '&frame_weight=20&pd_range=58-72&featrue=No&matche_standard=136&matched_max=140'
            '&matched_min=130&rim=1&cur_stock_num=5'
            '&sku_desc=%3Cimg+src%3Dx+onerror%3Dalert(2)%3E'
            '&evil_param=%3Csvg+onload%3Dalert(3)%3E'
        )
        url = reverse('admin:Product_productinfo_import_legacy')
        self.client.force_login(self.superuser)
        res = self.client.post(url, {'step': 'parse', 'links_text': xss_link})
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('<img src=x onerror=alert(2)>', html)
        self.assertNotIn('<svg onload=alert(3)>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertIn('&lt;svg onload=alert(3)&gt;', html)

    def test_ambiguous_color_defaults_skip_and_duplicate_cleaned_models_and_targets_rejected(self):
        # Create a second SKU with identical display name "Matte Gray" -> ambiguous match
        ProductInstance.objects.create(
            product=self.jq_model, sku='JQ1015-GRY-004', price=Decimal('25.00'),
            color_base_name='gray', color_display_name='Matte Gray', stock=4, online=True,
        )
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        _, meta_ambig = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher)
        # Ambiguous colour match MUST default to skip (never add_color)
        self.assertEqual(meta_ambig['models'][0]['rows'][0]['action'], 'skip')
        self.assertIsNone(meta_ambig['models'][0]['rows'][0]['matched_instance_id'])

        # Two distinct raw model codes cleaning to the same final model_number "DUP100"
        base_qs = (
            'c_id=1&p_id=1&original_price=10&sku_sale_price=25&sku_discount=0&nosepad_type=1'
            '&gender=1&size=M&bridge=18&lens_width=52&frame_width=138&temple_length=140'
            '&lens_height=40&frame_weight=20&pd_range=58-72&featrue=No&matche_standard=136'
            '&matched_max=140&matched_min=130&rim=1&cur_stock_num=5'
        )
        link_a = f'sku_name=DUP100+Set+A+Blue&sku_code=DUP100+Set+A&{base_qs}'
        link_b = f'sku_name=DUP100+Set+B+Red&sku_code=DUP100+Set+B&{base_qs}'
        token_dup, meta_dup = legacy.stage_legacy_batch(f'{link_a}\n{link_b}', user_id=self.superuser.pk, fetcher=fetcher)
        self.assertEqual(len(meta_dup['models']), 2)
        self.assertEqual(meta_dup['models'][0]['model_number'], 'DUP100')
        self.assertEqual(meta_dup['models'][1]['model_number'], 'DUP100')

        post_dup = QueryDict(mutable=True)
        for idx in (0, 1):
            post_dup[f'm_{idx}_supplier_id'] = str(self.supplier.pk)
            post_dup[f'r_{idx}_0_color_img_id'] = str(self.swatch_grey.pk)
        with self.assertRaises(legacy.LegacyImportError) as ctx_dup:
            legacy.apply_legacy_batch(token_dup, post_dup, user=self.superuser)
        self.assertIn('重复', ' '.join(ctx_dup.exception.errors))

        # Repeated mutation target within one batch must be rejected
        token_rep, _ = legacy.stage_legacy_batch(f'{JQ1015_LINK}\n{JQ1015_LINK}', user_id=self.superuser.pk, fetcher=fetcher)
        post_rep = QueryDict(mutable=True)
        for r_idx in (0, 1):
            post_rep[f'r_0_{r_idx}_action'] = 'replace_images'
            post_rep[f'r_0_{r_idx}_target_instance_id'] = str(self.jq_gry.pk)
        with self.assertRaises(legacy.LegacyImportError) as ctx_rep:
            legacy.apply_legacy_batch(token_rep, post_rep, user=self.superuser)
        self.assertIn('重复修改', ' '.join(ctx_rep.exception.errors))

    def test_two_successive_image_replacements_and_two_rollbacks(self):
        orig_c_id = self.old_carousel.pk
        orig_c_name = self.old_carousel.image.name
        orig_t_id = self.old_tryon.pk
        orig_t_name = self.old_tryon.image.name

        # Replacement Batch A
        fetcher_a, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        tok_a, _ = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher_a)
        post = QueryDict(mutable=True)
        post['r_0_0_action'] = 'replace_images'
        post['r_0_0_target_instance_id'] = str(self.jq_gry.pk)
        batch_a, _ = legacy.apply_legacy_batch(tok_a, post, user=self.superuser)
        batch_a_imgs = list(self.jq_gry.productImage.filter(image_type='carousel').order_by('sort_order', 'id'))
        batch_a_ids = [i.pk for i in batch_a_imgs]
        batch_a_files = [i.image.name for i in batch_a_imgs]
        self.assertEqual(len(batch_a_imgs), 4)

        # Replacement Batch B
        fetcher_b, _ = self._mock_fetcher(white_bg=False, tryon_alpha=True)
        tok_b, _ = legacy.stage_legacy_batch(JQ1015_LINK, user_id=self.superuser.pk, fetcher=fetcher_b)
        batch_b, _ = legacy.apply_legacy_batch(tok_b, post, user=self.superuser)
        batch_b_files = list(self.jq_gry.productImage.filter(image_type='carousel').values_list('image', flat=True))
        self.assertEqual(len(batch_b_files), 4)

        # Rollback Batch B -> restores Batch A with its ORIGINAL PKs and intact files
        rollback_batch(batch_b, user=self.superuser)
        after_rb_b = list(self.jq_gry.productImage.filter(image_type='carousel').order_by('sort_order', 'id'))
        self.assertEqual([i.pk for i in after_rb_b], batch_a_ids)
        self.assertEqual([i.image.name for i in after_rb_b], batch_a_files)
        self.assertTrue(all(default_storage.exists(f) for f in batch_a_files))

        # Rollback Batch A -> cleanly deletes Batch A rows/files and restores original rows + files
        rollback_batch(batch_a, user=self.superuser)
        after_rb_a = list(self.jq_gry.productImage.filter(image_type='carousel'))
        self.assertEqual(len(after_rb_a), 1)
        self.assertEqual(after_rb_a[0].pk, orig_c_id)
        self.assertEqual(after_rb_a[0].image.name, orig_c_name)
        self.assertTrue(default_storage.exists(orig_c_name))
        after_rb_a_tryon = list(self.jq_gry.productImage.filter(image_type='tryon'))
        self.assertEqual(len(after_rb_a_tryon), 1)
        self.assertEqual(after_rb_a_tryon[0].pk, orig_t_id)
        self.assertTrue(default_storage.exists(orig_t_name))

    def test_mid_transaction_failure_cleans_up_written_files(self):
        fetcher, _ = self._mock_fetcher(white_bg=True, tryon_alpha=True)
        token, _ = legacy.stage_legacy_batch(SPR_LINK, user_id=self.superuser.pk, fetcher=fetcher)
        post = QueryDict(mutable=True)
        post['m_0_supplier_id'] = str(self.supplier.pk)
        post['m_0_nose_pad'] = 'Standard'
        post['r_0_0_color_base_name'] = 'white'
        post['r_0_0_color_img_id'] = str(self.swatch_grey.pk)

        real_save = ProductImage.save
        call_count = {'n': 0}

        def _boom_on_second(img_self, *args, **kwargs):
            call_count['n'] += 1
            if call_count['n'] == 2:
                raise RuntimeError('simulated DB failure mid-images')
            return real_save(img_self, *args, **kwargs)

        before_files = set(str(p) for p in self.media_dir.rglob('*') if p.is_file())
        with patch.object(ProductImage, 'save', _boom_on_second):
            with self.assertRaises(RuntimeError):
                legacy.apply_legacy_batch(token, post, user=self.superuser)

        after_files = set(str(p) for p in self.media_dir.rglob('*') if p.is_file())
        self.assertEqual(after_files, before_files)
        self.assertFalse(ProductInfo.objects.filter(model_number='SPR-S660001').exists())

    def test_full_50_model_post_submission_under_default_field_limit(self):
        lines = []
        for idx in range(50):
            mn = f'BULK{idx:03d}'
            lines.append(
                f'sku_name={mn}+Black&sku_code={mn}&c_id=1&p_id=1&original_price=12.00'
                f'&sku_sale_price=24.95&sku_discount=0&nosepad_type=1&gender=1&size=M'
                f'&bridge=18&lens_width=52&frame_width=136&temple_length=140&lens_height=40'
                f'&frame_weight=20&pd_range=58-72&featrue=No&matche_standard=134&matched_max=138'
                f'&matched_min=130&rim=1&cur_stock_num=10'
            )
        url = reverse('admin:Product_productinfo_import_legacy')
        self.client.force_login(self.superuser)
        res_parse = self.client.post(url, {'step': 'parse', 'links_text': '\n'.join(lines)})
        self.assertEqual(res_parse.status_code, 200)
        token = res_parse.context['token']
        self.assertEqual(len(res_parse.context['preview']['models']), 50)

        payload = {
            'models': {str(i): {'supplier_id': str(self.supplier.pk)} for i in range(50)},
            'rows': {f'{i}_0': {'color_img_id': str(self.swatch_grey.pk)} for i in range(50)},
        }
        # Submits as 3 fields (well under Django's default DATA_UPLOAD_MAX_NUMBER_FIELDS=1000)
        res_apply = self.client.post(url, {
            'step': 'apply',
            'token': token,
            'payload_json': json.dumps(payload),
        })
        self.assertEqual(res_apply.status_code, 200)
        self.assertContains(res_apply, '导入成功')
        self.assertEqual(ProductInfo.objects.filter(model_number__startswith='BULK').count(), 50)
        self.assertEqual(ProductInstance.objects.filter(sku__startswith='BULK', online=False).count(), 50)

    def test_polyglot_extension_derived_from_pillow_and_limits_and_non_finite_guards(self):
        # 1. URL ending in .html containing valid JPEG bytes -> staged as .jpg, served as image/jpeg + nosniff
        poly_link = (
            'sku_name=POLY1+Black&sku_code=POLY1&c_id=1&p_id=1&original_price=10&sku_sale_price=25'
            '&sku_discount=0&nosepad_type=1&gender=1&size=M&bridge=18&lens_width=52&frame_width=136'
            '&temple_length=140&lens_height=40&frame_weight=20&pd_range=58-72&featrue=No'
            '&matche_standard=134&matched_max=138&matched_min=130&rim=1&cur_stock_num=5'
            '&carousel_img=carousel/polyglot.html'
        )
        token, meta = legacy.stage_legacy_batch(
            poly_link, user_id=self.superuser.pk, fetcher=lambda _: _jpg_bytes(),
        )
        staged = meta['models'][0]['rows'][0]['carousel_images'][0]['staged_file']
        self.assertTrue(staged.endswith('.jpg'))
        self.client.force_login(self.superuser)
        prev_url = reverse('admin:Product_productinfo_import_legacy_preview', args=[token, staged])
        res = self.client.get(prev_url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'image/jpeg')
        self.assertEqual(res['X-Content-Type-Options'], 'nosniff')

        # 2. Unsupported Pillow format (BMP) rejected
        bmp_buf = io.BytesIO()
        Image.new('RGB', (60, 40), (255, 255, 255)).save(bmp_buf, format='BMP')
        _, meta_bmp = legacy.stage_legacy_batch(
            poly_link, user_id=self.superuser.pk, fetcher=lambda _: bmp_buf.getvalue(),
        )
        self.assertTrue(any('不支持的图片格式' in e for e in meta_bmp['models'][0]['rows'][0]['errors']))

        # 3. Per-row image count limit (>20) rejected
        many_imgs = ','.join(f'carousel/img{i}.jpg' for i in range(25))
        many_link = poly_link.replace('carousel/polyglot.html', many_imgs)
        _, meta_many = legacy.stage_legacy_batch(
            many_link, user_id=self.superuser.pk, fetcher=lambda _: _jpg_bytes(),
        )
        self.assertTrue(any('超过单行上限' in e for e in meta_many['models'][0]['rows'][0]['errors']))

        # 4. Aggregate staging byte budget exceeded -> raises LegacyImportError
        with self.assertRaises(legacy.LegacyImportError) as bud_ctx:
            legacy.stage_legacy_batch(
                poly_link, user_id=self.superuser.pk,
                fetcher=lambda _: _jpg_bytes(), max_batch_bytes=10,
            )
        self.assertIn('总大小超过上限', ' '.join(bud_ctx.exception.errors))

        # 5. Non-finite decimals & exhausted SKU suffixes
        self.assertIsNone(legacy._parse_decimal('NaN'))
        self.assertIsNone(legacy._parse_decimal('Infinity'))
        self.assertIsNone(legacy._parse_int('NaN'))
        self.assertIsNone(legacy._parse_int('Infinity'))
        taken = {f'EXH-BLK-{i:03d}' for i in range(1, 1000)}
        self.assertEqual(legacy.suggest_sku('EXH', 'black', taken), '')
