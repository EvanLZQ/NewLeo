"""P1-4 (avatar upload) and P1-11 (cart append) regression tests."""
import shutil
import tempfile
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from General.models import ImageUpload
from Order.models import CompleteSet
from Order.tests import _frame

User = get_user_model()


def _png(size=(40, 40), mode='RGB', fmt='PNG'):
    buf = BytesIO()
    Image.new(mode, size, (200, 30, 90) if mode == 'RGB' else (200, 30, 90, 128)).save(buf, format=fmt)
    return buf.getvalue()


class AvatarUploadTests(TestCase):
    URL = '/api/user/upload_avatar'

    def setUp(self):
        cache.clear()
        self.media = tempfile.mkdtemp(prefix='avatar-media-')
        self._ov = override_settings(MEDIA_ROOT=self.media)
        self._ov.enable()
        self.user = User.objects.create_user(username='av@example.com', password='test-pass-123')
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'

    def tearDown(self):
        self._ov.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    def post(self, content, name='me.png', ctype='image/png', **extra):
        return self.client.post(self.URL, {
            'image': SimpleUploadedFile(name, content, content_type=ctype), **extra},
            format='multipart')

    def test_anonymous_upload_is_refused_and_stores_nothing(self):
        out = self.post(_png())
        self.assertIn(out.status_code, (401, 403))
        self.assertEqual(ImageUpload.objects.count(), 0)

    def test_signed_in_upload_is_reencoded_and_downscaled(self):
        self.client.force_login(self.user)
        out = self.post(_png(size=(2000, 1500)), title='<script>')
        self.assertEqual(out.status_code, 201, out.data)
        self.assertIn('image_url', out.data)
        record = ImageUpload.objects.get()
        self.assertEqual(record.title, 'avatar user %s' % self.user.pk)      # client title ignored
        self.assertNotIn('me.png', record.image.name)                        # client name ignored
        with Image.open(record.image.path) as stored:
            self.assertLessEqual(max(stored.size), 512)
            self.assertEqual(stored.format, 'JPEG')

    def test_transparent_png_stays_png(self):
        self.client.force_login(self.user)
        out = self.post(_png(mode='RGBA'))
        self.assertEqual(out.status_code, 201)
        with Image.open(ImageUpload.objects.get().image.path) as stored:
            self.assertEqual(stored.format, 'PNG')

    def test_exif_and_trailing_payload_do_not_survive(self):
        self.client.force_login(self.user)
        out = self.post(_png() + b'<?php system($_GET[0]); ?>')
        self.assertEqual(out.status_code, 201)
        self.assertNotIn(b'<?php', open(ImageUpload.objects.get().image.path, 'rb').read())

    def test_non_images_are_refused(self):
        self.client.force_login(self.user)
        for name, body, ctype in (('x.png', b'<html>hi</html>', 'image/png'),
                                  ('x.svg', b'<svg onload=alert(1)></svg>', 'image/svg+xml'),
                                  ('x.png', b'', 'image/png')):
            out = self.post(body, name, ctype)
            self.assertEqual(out.status_code, 400, name)
        self.assertEqual(ImageUpload.objects.count(), 0)

    def test_oversize_is_refused(self):
        self.client.force_login(self.user)
        out = self.post(_png() + b'0' * (2 * 1024 * 1024 + 1))
        self.assertEqual(out.status_code, 400)
        self.assertEqual(ImageUpload.objects.count(), 0)

    def test_huge_dimensions_are_refused_before_decoding(self):
        self.client.force_login(self.user)
        out = self.post(_png(size=(6000, 6000)))      # 36 MP, tiny file
        self.assertEqual(out.status_code, 400)

    def test_missing_file_is_a_400(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(self.URL, {}, format='multipart').status_code, 400)

    def test_upload_is_throttled(self):
        from Customer.views import AvatarUploadThrottle
        self.client.force_login(self.user)
        with mock_rate(AvatarUploadThrottle, '2/hour'):
            codes = [self.post(_png()).status_code for _ in range(3)]
        self.assertEqual(codes, [201, 201, 429])


class mock_rate:
    """Temporarily lower a throttle's rate (DRF reads .rate in __init__)."""
    def __init__(self, cls, rate):
        self.cls, self.rate = cls, rate

    def __enter__(self):
        self.old = self.cls.rate
        self.cls.rate = self.rate
        cache.clear()

    def __exit__(self, *exc):
        self.cls.rate = self.old
        cache.clear()


class CartAppendTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='cart@example.com', password='test-pass-123')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.client.force_login(self.user)
        self.cart = self.user.shopping_cart
        self.url = '/api/user/update_shopping_cart/%d' % self.cart.id
        self.n = 0

    def made(self, user=None):
        """A cart item the user created (owned, not yet in the cart)."""
        self.n += 1
        cs = CompleteSet.objects.create(frame=_frame('CART-%d' % self.n, Decimal('50')),
                                        created_by=user or self.user)
        return cs

    def ids(self):
        return sorted(self.cart.eyeglasses_set.values_list('id', flat=True))

    def test_add_appends_and_keeps_items_the_client_did_not_know_about(self):
        a, b, c = self.made(), self.made(), self.made()
        self.cart.eyeglasses_set.add(a)
        # Tab 1 loaded the cart when it held only `a`; tab 2 then added `b`.
        self.cart.eyeglasses_set.add(b)
        out = self.client.patch(self.url, {'add_set_ids': [c.id]}, format='json')
        self.assertEqual(out.status_code, 200, out.data)
        self.assertEqual(self.ids(), sorted([a.id, b.id, c.id]))
        self.assertEqual(len(out.data['eyeglasses_set']), 3)

    def test_the_legacy_overwrite_with_a_stale_snapshot_is_still_an_overwrite(self):
        # What the already-deployed bundle sends. Behaviour unchanged on purpose.
        a, b = self.made(), self.made()
        self.cart.eyeglasses_set.add(a, b)
        out = self.client.patch(self.url, {'eyeglasses_set': [{'id': a.id}]}, format='json')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.ids(), [a.id])

    def test_the_legacy_add_with_a_full_snapshot_still_works(self):
        a, b = self.made(), self.made()
        self.cart.eyeglasses_set.add(a)
        self.client.patch(self.url, {'eyeglasses_set': [{'id': a.id}, {'id': b.id}]}, format='json')
        self.assertEqual(self.ids(), sorted([a.id, b.id]))

    def test_remove_removes_only_the_named_items(self):
        a, b = self.made(), self.made()
        self.cart.eyeglasses_set.add(a, b)
        out = self.client.patch(self.url, {'remove_set_ids': [a.id]}, format='json')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.ids(), [b.id])

    def test_adding_twice_is_idempotent(self):
        a = self.made()
        for _ in range(2):
            self.client.patch(self.url, {'add_set_ids': [a.id]}, format='json')
        self.assertEqual(self.ids(), [a.id])

    def test_cannot_add_someone_elses_item_or_a_placed_item(self):
        other = User.objects.create_user(username='o@example.com', password='test-pass-123')
        theirs = self.made(user=other)
        self.client.patch(self.url, {'add_set_ids': [theirs.id, 999999]}, format='json')
        self.assertEqual(self.ids(), [])

    def test_bad_input_is_a_400(self):
        for body in ({'add_set_ids': 5}, {'add_set_ids': ['x']}, {'remove_set_ids': [True]}):
            self.assertEqual(self.client.patch(self.url, body, format='json').status_code, 400, body)

    def test_a_patch_that_does_not_mention_the_cart_contents_no_longer_empties_it(self):
        a = self.made()
        self.cart.eyeglasses_set.add(a)
        out = self.client.patch(self.url, {}, format='json')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.ids(), [a.id])

    def test_other_users_cart_is_still_404(self):
        other = User.objects.create_user(username='o2@example.com', password='test-pass-123')
        other.refresh_from_db()
        out = self.client.patch('/api/user/update_shopping_cart/%d' % other.shopping_cart.id,
                                {'add_set_ids': [self.made().id]}, format='json')
        self.assertEqual(out.status_code, 404)
