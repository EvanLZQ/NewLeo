import io
import shutil
import tempfile
import zipfile
from decimal import Decimal

from openpyxl import Workbook
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from Product.admin import CarouselDetailImageInline, TryonMaskImageInline
from Product.models import ProductImage, ProductInfo, ProductInstance, ProductTag
from Product.serializer import ProductInstanceSerializer, ProductSerializer, storefront_prefetches
from Product.services import product_import as pi
from Product.services.product_import.images import detect_white_background, inspect
from Product.services.product_import.schema import COLUMNS
from Supplier.models import SupplierInfo


def _make_image_bytes(size=(200, 100), bg=(255, 255, 255), fmt='JPEG', center_rect=True):
    im = Image.new('RGB', size, bg)
    if center_rect:
        w, h = size
        for y in range(h // 4, 3 * h // 4):
            for x in range(w // 4, 3 * w // 4):
                im.putpixel((x, y), (30, 30, 30))
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


def _make_alpha_png_bytes(size=(200, 100), palette=False):
    im = Image.new('RGBA', size, (255, 255, 255, 0))
    w, h = size
    for y in range(h // 4, 3 * h // 4):
        for x in range(w // 4, 3 * w // 4):
            im.putpixel((x, y), (20, 20, 20, 255))
    buf = io.BytesIO()
    if palette:
        im = im.convert('P', palette=Image.ADAPTIVE)
        im.info['transparency'] = 0
        im.save(buf, format='PNG', transparency=0)
    else:
        im.save(buf, format='PNG')
    return buf.getvalue()


class DetectWhiteBackgroundTests(TestCase):
    def test_pure_white_jpeg_is_detected(self):
        data = _make_image_bytes(bg=(255, 255, 255), fmt='JPEG')
        self.assertTrue(detect_white_background(data))
        info, err = inspect(data)
        self.assertIsNone(err)
        self.assertTrue(info['white_background'])

    def test_near_white_251_is_detected(self):
        data = _make_image_bytes(bg=(251, 251, 251), fmt='PNG')
        self.assertTrue(detect_white_background(data))

    def test_legacy_grey_245_returns_false(self):
        data = _make_image_bytes(bg=(245, 245, 245), fmt='JPEG')
        self.assertFalse(detect_white_background(data))
        info, err = inspect(data)
        self.assertIsNone(err)
        self.assertFalse(info['white_background'])

    def test_white_corners_with_dark_border_returns_false(self):
        im = Image.new('RGB', (200, 100), (200, 200, 200))
        for x, y in ((1, 1), (198, 1), (1, 98), (198, 98)):
            im.putpixel((x, y), (255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        self.assertFalse(detect_white_background(buf.getvalue()))

    def test_transparent_png_returns_false(self):
        self.assertFalse(detect_white_background(_make_alpha_png_bytes(palette=False)))
        self.assertFalse(detect_white_background(_make_alpha_png_bytes(palette=True)))

    def test_invalid_bytes_returns_false(self):
        self.assertFalse(detect_white_background(b''))
        self.assertFalse(detect_white_background(b'not-an-image'))


class ProductImageWhiteBackgroundSerializerTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='elw_whitebg_test_')
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.product = ProductInfo.objects.create(
            model_number='WB1001',
            name='WhiteBg Test',
            price=Decimal('29.95'),
            description='Test',
            letter_size='M',
            string_size='52-18-140',
            frame_weight=25,
            frame_width=138,
            lens_width=52,
            bridge=18,
            temple_length=140,
            lens_height=40,
            upper_wearable_width=142,
            lower_wearable_width=134,
            gender='Unisex',
            nose_pad='Standard',
            frame_style='Full-Rim',
        )
        self.inst = ProductInstance.objects.create(
            product=self.product,
            sku='WB1001-BLK-001',
            price=Decimal('29.95'),
            color_base_name='black',
            color_display_name='Matte Black',
            stock=5,
            online=True,
        )

    def _upload(self, name):
        return SimpleUploadedFile(name, _make_image_bytes(fmt='PNG'), content_type='image/png')

    def test_default_is_false_and_admin_inline_exposes_field(self):
        with override_settings(MEDIA_ROOT=self.tmpdir):
            img = ProductImage.objects.create(
                productInstance=self.inst,
                image=self._upload('default.png'),
                alt='default',
                image_type='carousel',
            )
        self.assertFalse(img.white_background)
        self.assertIn('white_background', CarouselDetailImageInline.fields)
        self.assertNotIn('white_background', TryonMaskImageInline.fields)

    def test_parallel_flag_lists_match_urls_order_and_filtering(self):
        with override_settings(MEDIA_ROOT=self.tmpdir):
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('c_second.png'),
                alt='c2', image_type='carousel', sort_order=2, white_background=True,
            )
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('c_first.png'),
                alt='c0', image_type='carousel', sort_order=0, white_background=False,
            )
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('c_mid.png'),
                alt='c1', image_type='carousel', sort_order=1, white_background=True,
            )
            # Empty image row should be excluded from both URLs and flags
            ProductImage.objects.create(
                productInstance=self.inst, image='',
                alt='empty', image_type='carousel', sort_order=3, white_background=True,
            )
            # Detail images
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('d_1.png'),
                alt='d1', image_type='detail', sort_order=1, white_background=True,
            )
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('d_0.png'),
                alt='d0', image_type='detail', sort_order=0, white_background=False,
            )
            # Non-gallery images must not leak into carousel/detail lists
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('tryon.png'),
                alt='tryon', image_type='tryon', sort_order=0, white_background=True,
            )
            ProductImage.objects.create(
                productInstance=self.inst, image=self._upload('mask.png'),
                alt='mask', image_type='mask', sort_order=0, white_background=True,
            )

        data = ProductInstanceSerializer(self.inst).data
        self.assertEqual(len(data['carousel_img']), 3)
        self.assertEqual(len(data['carousel_img_white_bg']), 3)
        self.assertTrue(data['carousel_img'][0].endswith('c_first.png'))
        self.assertTrue(data['carousel_img'][1].endswith('c_mid.png'))
        self.assertTrue(data['carousel_img'][2].endswith('c_second.png'))
        self.assertEqual(data['carousel_img_white_bg'], [False, True, True])

        self.assertEqual(len(data['detail_img']), 2)
        self.assertEqual(len(data['detail_img_white_bg']), 2)
        self.assertTrue(data['detail_img'][0].endswith('d_0.png'))
        self.assertTrue(data['detail_img'][1].endswith('d_1.png'))
        self.assertEqual(data['detail_img_white_bg'], [False, True])

        # Also verify via ProductSerializer with storefront_prefetches()
        qs = ProductInfo.objects.filter(pk=self.product.pk).prefetch_related(*storefront_prefetches())
        serialized = ProductSerializer(qs.first()).data
        inst_data = serialized['productInstance'][0]
        self.assertEqual(inst_data['carousel_img_white_bg'], [False, True, True])
        self.assertEqual(inst_data['detail_img_white_bg'], [False, True])

        # Verify non-prefetched ProductInstanceSerializer queries ProductImage only once
        fresh = ProductInstance.objects.select_related('product', 'color_img').prefetch_related('productPromotion').get(pk=self.inst.pk)
        with self.assertNumQueries(1):
            non_prefetched = ProductInstanceSerializer(fresh).data
        self.assertEqual(non_prefetched['carousel_img_white_bg'], [False, True, True])
        self.assertEqual(non_prefetched['detail_img_white_bg'], [False, True])

    def test_excel_importer_persists_white_background_to_serializer(self):
        priv_dir = tempfile.mkdtemp(prefix='elw_whitebg_priv_')
        self.addCleanup(lambda: shutil.rmtree(priv_dir, ignore_errors=True))
        SupplierInfo.objects.get_or_create(name='WhiteBg Factory')
        ProductTag.objects.get_or_create(name='Rectangle', category='Shape', defaults={'slug': 'wb-rect'})
        ProductTag.objects.get_or_create(name='Acetate', category='Material', defaults={'slug': 'wb-ace'})

        keys = [c.key for c in COLUMNS]
        wb = Workbook()
        ws = wb.active
        ws.title = 'Products'
        ws.append(keys)
        ws.append([c.zh for c in COLUMNS])
        row = {
            'model_number': 'WB-XL-01', 'sku': 'WB-XL-01-BLK-001',
            'color_display_name': 'Black', 'name': 'WhiteBg Excel Frame',
            'supplier': 'WhiteBg Factory', 'description': 'Desc',
            'price': '29.95', 'rmb_price': '25', 'letter_size': 'M',
            'lens_width': '52', 'bridge': '18', 'temple_length': '140',
            'lens_height': '40', 'frame_width': '138',
            'upper_wearable_width': '142', 'lower_wearable_width': '132',
            'frame_weight': '20', 'pd_lower_range': '58', 'pd_upper_range': '72',
            'gender': 'Unisex', 'nose_pad': 'Standard', 'frame_style': 'Full-Rim',
            'bifocal': 'FALSE', 'shapes': 'Rectangle', 'materials': 'Acetate',
            'color_base': 'black', 'stock': '10',
        }
        ws.append([row.get(k) for k in keys])
        xlsx_buf = io.BytesIO()
        wb.save(xlsx_buf)
        xlsx_buf.seek(0)
        xlsx_buf.name = 'Products.xlsx'

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w') as zf:
            zf.writestr('WB-XL-01-BLK-001/01.jpg', _make_image_bytes(size=(1200, 600), bg=(255, 255, 255), fmt='JPEG'))
            zf.writestr('WB-XL-01-BLK-001/02.jpg', _make_image_bytes(size=(1200, 600), bg=(245, 245, 245), fmt='JPEG'))
            zf.writestr('WB-XL-01-BLK-001/detail_01.jpg', _make_image_bytes(size=(1200, 600), bg=(255, 255, 255), fmt='JPEG'))
            zf.writestr('WB-XL-01-BLK-001/tryon.png', _make_alpha_png_bytes(size=(740, 320)))
            zf.writestr('WB-XL-01-BLK-001/mask.png', _make_image_bytes(size=(1200, 600), bg=(255, 255, 255), fmt='PNG'))
        zip_buf.seek(0)
        zip_buf.name = 'images.zip'

        with override_settings(MEDIA_ROOT=self.tmpdir, PRIVATE_MEDIA_ROOT=priv_dir):
            check_res = pi.check(xlsx_buf, zip_buf, pi.Options())
            self.assertTrue(check_res.ok, [i.message for i in check_res.issues.errors])
            pi.apply(check_res)

        inst = ProductInstance.objects.get(sku='WB-XL-01-BLK-001')
        # Try-on and mask must always have white_background=False
        self.assertFalse(inst.productImage.get(image_type='tryon').white_background)
        self.assertFalse(inst.productImage.get(image_type='mask').white_background)

        data = ProductInstanceSerializer(inst).data
        self.assertEqual(len(data['carousel_img']), 2)
        self.assertEqual(data['carousel_img_white_bg'], [True, False])
        self.assertEqual(len(data['detail_img']), 1)
        self.assertEqual(data['detail_img_white_bg'], [True])
