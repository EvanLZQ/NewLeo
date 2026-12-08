import io
import tempfile
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from PIL import Image

from .models import BlogInfo, sanitize_blog_html


User = get_user_model()


def _make_image_bytes(fmt='JPEG', size=(1, 1), color='red'):
    buf = io.BytesIO()
    Image.new('RGB', size, color=color).save(buf, format=fmt)
    buf.seek(0)
    return buf.read()


def _make_blog(title='Test Post', published=True, pub_offset_days=0, **kwargs):
    """Create a BlogInfo skipping the auto-publish side-effect for published_at."""
    pub_at = timezone.now() - timedelta(days=pub_offset_days) if published else None
    blog = BlogInfo(
        title=title,
        is_published=published,
        published_at=pub_at,
        content='<p>Content</p>',
        **kwargs,
    )
    # save() only sets published_at when it's None, so pre-setting it above
    # prevents the auto-set from overwriting our test-controlled date.
    blog.save()
    return blog


# ─────────────────────────────────────────────────────────────────────────────
# TinyMCE image upload endpoint
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(MEDIA_ROOT=tempfile.mkdtemp(), MEDIA_BASE_URL='https://admin.eyelovewear.com')
class TinyMCEUploadTests(TestCase):

    def setUp(self):
        self.staff = User.objects.create_user(
            username='staff', password='pass', is_staff=True)
        self.regular = User.objects.create_user(
            username='user', password='pass', is_staff=False)
        self.url = '/tinymce/upload'

    def _post_image(self, data, user=None, enforce_csrf=False):
        client = Client(enforce_csrf_checks=enforce_csrf)
        if user:
            client.force_login(user)
        return client.post(self.url, data)

    def _make_upload(self, fmt='JPEG', name='photo.jpg'):
        content_type = {'JPEG': 'image/jpeg', 'PNG': 'image/png',
                        'WEBP': 'image/webp', 'GIF': 'image/gif'}.get(fmt, 'image/jpeg')
        return SimpleUploadedFile(name, _make_image_bytes(fmt), content_type=content_type)

    def test_anonymous_gets_403(self):
        resp = self._post_image({'file': self._make_upload()})
        self.assertEqual(resp.status_code, 403)
        self.assertIn('error', resp.json())

    def test_non_staff_gets_403(self):
        resp = self._post_image({'file': self._make_upload()}, user=self.regular)
        self.assertEqual(resp.status_code, 403)

    def test_no_file_returns_400(self):
        resp = self._post_image({}, user=self.staff)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.json())

    def test_non_image_bytes_returns_400(self):
        f = SimpleUploadedFile('bad.jpg', b'this is not an image at all', content_type='image/jpeg')
        resp = self._post_image({'file': f}, user=self.staff)
        self.assertEqual(resp.status_code, 400)

    def test_svg_rejected(self):
        # SVG is not a raster format; Pillow rejects it, so the view returns 400.
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        f = SimpleUploadedFile('icon.svg', svg, content_type='image/svg+xml')
        resp = self._post_image({'file': f}, user=self.staff)
        self.assertEqual(resp.status_code, 400)

    def test_valid_jpeg_returns_200_with_location(self):
        resp = self._post_image({'file': self._make_upload('JPEG')}, user=self.staff)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('location', resp.json())

    def test_valid_png_returns_200_with_location(self):
        resp = self._post_image({'file': self._make_upload('PNG', 'photo.png')}, user=self.staff)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('location', resp.json())

    def test_valid_webp_returns_200_with_location(self):
        resp = self._post_image({'file': self._make_upload('WEBP', 'photo.webp')}, user=self.staff)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('location', resp.json())

    def test_location_is_absolute_https(self):
        resp = self._post_image({'file': self._make_upload()}, user=self.staff)
        location = resp.json()['location']
        self.assertTrue(location.startswith('https://'))

    def test_location_contains_media_base_url(self):
        resp = self._post_image({'file': self._make_upload()}, user=self.staff)
        location = resp.json()['location']
        self.assertIn('admin.eyelovewear.com', location)
        self.assertIn('blog_images/', location)

    def test_too_large_returns_400(self):
        # Patch MAX_BYTES to 1 so our tiny test image exceeds the limit.
        # Monkey-patching the UploadedFile.size doesn't survive Django's
        # multipart re-wrapping inside the test client.
        from unittest.mock import patch
        with patch('Blog.tinymce_upload.MAX_BYTES', 1):
            resp = self._post_image({'file': self._make_upload('JPEG')}, user=self.staff)
        self.assertEqual(resp.status_code, 400)

    def test_location_survives_bleach(self):
        """The returned https:// image URL must pass through sanitize_blog_html."""
        resp = self._post_image({'file': self._make_upload()}, user=self.staff)
        location = resp.json()['location']
        html = f'<p><img src="{location}" alt="test"></p>'
        sanitized = sanitize_blog_html(html)
        self.assertIn(location, sanitized)

    def test_csrf_enforced_anonymous(self):
        """Anonymous requests should get 403 regardless of CSRF state."""
        f = self._make_upload()
        resp = self._post_image({'file': f}, user=None, enforce_csrf=True)
        self.assertEqual(resp.status_code, 403)

    def test_get_method_not_allowed(self):
        c = Client()
        c.force_login(self.staff)
        resp = c.get(self.url)
        self.assertEqual(resp.status_code, 405)


# ─────────────────────────────────────────────────────────────────────────────
# BlogInfo model: publish logic
# ─────────────────────────────────────────────────────────────────────────────

class BlogPublishModelTests(TestCase):

    def test_first_publish_sets_published_at(self):
        blog = BlogInfo(title='Draft', is_published=False, content='<p>x</p>')
        blog.save()
        self.assertIsNone(blog.published_at)

        blog.is_published = True
        blog.save()
        self.assertIsNotNone(blog.published_at)

    def test_republish_keeps_original_published_at(self):
        blog = BlogInfo(title='Post', is_published=True, content='<p>x</p>')
        blog.save()
        original_pub = blog.published_at
        self.assertIsNotNone(original_pub)

        blog.is_published = False
        blog.save()
        blog.is_published = True
        blog.save()
        self.assertEqual(blog.published_at, original_pub)

    def test_draft_save_does_not_set_published_at(self):
        blog = BlogInfo(title='Draft', is_published=False, content='<p>x</p>')
        blog.save()
        self.assertIsNone(blog.published_at)
        blog.title = 'Draft v2'
        blog.save()
        self.assertIsNone(blog.published_at)


# ─────────────────────────────────────────────────────────────────────────────
# Public API: publish filtering
# ─────────────────────────────────────────────────────────────────────────────

class BlogPublishFilterTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.pub = _make_blog(title='Published Post', published=True)
        self.draft = BlogInfo(title='Draft Post', is_published=False, content='<p>x</p>')
        self.draft.save()

    def test_draft_excluded_from_brief(self):
        resp = self.client.get('/api/blog/brief')
        slugs = [b['slug'] for b in resp.json()]
        self.assertIn(self.pub.slug, slugs)
        self.assertNotIn(self.draft.slug, slugs)

    def test_draft_excluded_from_all_blog(self):
        resp = self.client.get('/api/blog/all_blog')
        slugs = [b['slug'] for b in resp.json()]
        self.assertIn(self.pub.slug, slugs)
        self.assertNotIn(self.draft.slug, slugs)

    def test_draft_excluded_from_categories(self):
        resp = self.client.get('/api/blog/categories')
        all_slugs = []
        for posts in resp.json().values():
            all_slugs.extend(p['slug'] for p in posts)
        self.assertIn(self.pub.slug, all_slugs)
        self.assertNotIn(self.draft.slug, all_slugs)

    def test_draft_detail_returns_404(self):
        resp = self.client.get(f'/api/blog/blog/{self.draft.slug}')
        self.assertEqual(resp.status_code, 404)

    def test_published_detail_returns_200(self):
        resp = self.client.get(f'/api/blog/blog/{self.pub.slug}')
        self.assertEqual(resp.status_code, 200)

    def test_draft_target_brief_returns_404(self):
        resp = self.client.get(f'/api/blog/target_blog_brief/{self.draft.slug}')
        self.assertEqual(resp.status_code, 404)

    def test_published_target_brief_returns_200(self):
        resp = self.client.get(f'/api/blog/target_blog_brief/{self.pub.slug}')
        self.assertEqual(resp.status_code, 200)

    def test_home_page_blog_returns_published(self):
        resp = self.client.get('/api/blog/home_page_blog')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data.get('slug'), self.pub.slug)

    def test_home_page_blog_no_published_returns_empty(self):
        BlogInfo.objects.update(is_published=False)
        resp = self.client.get('/api/blog/home_page_blog')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {})

    def test_draft_excluded_from_sitemap(self):
        resp = self.client.get('/api/general/sitemap.xml')
        content = resp.content.decode()
        self.assertNotIn(self.draft.slug, content)

    def test_published_in_sitemap(self):
        resp = self.client.get('/api/general/sitemap.xml')
        content = resp.content.decode()
        self.assertIn(self.pub.slug, content)

    def test_sitemap_uses_published_at_as_lastmod(self):
        resp = self.client.get('/api/general/sitemap.xml')
        content = resp.content.decode()
        expected_date = self.pub.published_at.date().isoformat()
        self.assertIn(expected_date, content)

    def test_serializer_includes_published_at(self):
        resp = self.client.get(f'/api/blog/blog/{self.pub.slug}')
        data = resp.json()
        self.assertIn('published_at', data)
        self.assertIsNotNone(data['published_at'])


# ─────────────────────────────────────────────────────────────────────────────
# Public API: ordering newest published first
# ─────────────────────────────────────────────────────────────────────────────

class BlogSortTests(TestCase):

    def test_brief_ordered_newest_published_first(self):
        older = _make_blog(title='Older Post', published=True, pub_offset_days=5)
        newer = _make_blog(title='Newer Post', published=True, pub_offset_days=0)
        resp = self.client.get('/api/blog/brief')
        slugs = [b['slug'] for b in resp.json()]
        self.assertLess(slugs.index(newer.slug), slugs.index(older.slug))

    def test_all_blog_ordered_newest_published_first(self):
        older = _make_blog(title='Old All', published=True, pub_offset_days=10)
        newer = _make_blog(title='New All', published=True, pub_offset_days=1)
        resp = self.client.get('/api/blog/all_blog')
        slugs = [b['slug'] for b in resp.json()]
        self.assertLess(slugs.index(newer.slug), slugs.index(older.slug))

    def test_categories_posts_newest_first(self):
        older = _make_blog(title='Old Cat', published=True, pub_offset_days=10, category='Tech')
        newer = _make_blog(title='New Cat', published=True, pub_offset_days=1, category='Tech')
        resp = self.client.get('/api/blog/categories')
        tech_posts = resp.json().get('Tech', [])
        slugs = [p['slug'] for p in tech_posts]
        self.assertLess(slugs.index(newer.slug), slugs.index(older.slug))

    def test_home_page_blog_returns_newest_published(self):
        older = _make_blog(title='Old Home', published=True, pub_offset_days=5)
        newer = _make_blog(title='New Home', published=True, pub_offset_days=0)
        resp = self.client.get('/api/blog/home_page_blog')
        self.assertEqual(resp.json().get('slug'), newer.slug)


# ─────────────────────────────────────────────────────────────────────────────
# Admin actions
# ─────────────────────────────────────────────────────────────────────────────

class BlogPublishAdminActionTests(TestCase):

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.com')
        self.client.force_login(self.superuser)
        self.draft = BlogInfo(title='Admin Draft', is_published=False, content='<p>x</p>')
        self.draft.save()
        self.published = _make_blog(title='Admin Published', published=True)

    def _action(self, action, pks):
        return self.client.post(
            '/admin/Blog/bloginfo/',
            {'action': action, '_selected_action': pks},
        )

    def test_publish_action_sets_is_published(self):
        self._action('publish_posts', [self.draft.pk])
        self.draft.refresh_from_db()
        self.assertTrue(self.draft.is_published)

    def test_publish_action_sets_published_at(self):
        self._action('publish_posts', [self.draft.pk])
        self.draft.refresh_from_db()
        self.assertIsNotNone(self.draft.published_at)

    def test_publish_action_does_not_reset_published_at(self):
        original = self.published.published_at
        self._action('publish_posts', [self.published.pk])
        self.published.refresh_from_db()
        self.assertEqual(self.published.published_at, original)

    def test_unpublish_action_clears_is_published(self):
        self._action('unpublish_posts', [self.published.pk])
        self.published.refresh_from_db()
        self.assertFalse(self.published.is_published)

    def test_unpublish_action_keeps_published_at(self):
        # published_at is preserved on unpublish so republish keeps the date
        original = self.published.published_at
        self._action('unpublish_posts', [self.published.pk])
        self.published.refresh_from_db()
        self.assertEqual(self.published.published_at, original)
