"""ProductInfo.highlights: optional selling points for the product page.

Covers the model field (optional, validated), the API used by the product
page (GET /api/products/<model>/), and the line-based admin editor.
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from rest_framework.test import APIClient

from Product.admin import ProductInfoAdminForm
from Product.highlights import (MAX_HIGHLIGHTS, format_highlight_lines, normalize_highlights,
                                parse_highlight_lines, validate_highlights)
from Product.models import ProductInfo, ProductInstance
from Product.serializer import ProductSerializer
from Supplier.models import SupplierInfo

MADDOX_HIGHLIGHTS = [
    {'title': 'Thick-cut acetate', 'text': 'Substantial, high-quality feel.'},
    {'title': '3-barrel metal hinge', 'text': 'Heavy-duty, stays aligned.'},
]


def make_product(model='1819', **extra):
    fields = dict(
        supplier=SupplierInfo.objects.get_or_create(name='Test supplier')[0],
        description='The Urban Vanguard | Heavy-Gauge Wayfarer Rectangles\nEmbrace the energy of the city.',
        model_number=model, name='Maddox', price='29.95', letter_size='M',
        string_size='51-19-145', frame_weight=40, frame_width=130, lens_width=51,
        bridge=19, temple_length=145, lens_height=38, upper_wearable_width=140,
        lower_wearable_width=138, nose_pad='Standard', frame_style='Full-Rim')
    fields.update(extra)
    product = ProductInfo.objects.create(**fields)
    ProductInstance.objects.create(
        product=product, sku=f'{model}-BLK-001', slug=f'{model}-blk', color_base_name='black',
        color_display_name='Black', online=True, stock=1)
    return product


class HighlightValidatorTests(TestCase):
    def test_empty_values_are_valid(self):
        for value in ([], None, ''):
            validate_highlights(value)  # no exception

    def test_valid_list(self):
        validate_highlights(MADDOX_HIGHLIGHTS)
        validate_highlights([{'title': 'Title only'}])

    def test_rejects_bad_shapes(self):
        bad = [
            {'title': 'not a list'},
            ['plain string'],
            [{'text': 'no title'}],
            [{'title': '   '}],
            [{'title': 'x', 'text': 5}],
            [{'title': 'x', 'colour': 'red'}],
            [{'title': 'x' * 61}],
            [{'title': 'x', 'text': 'y' * 161}],
            [{'title': f't{i}'} for i in range(MAX_HIGHLIGHTS + 1)],
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_highlights(value)

    def test_normalize_drops_unusable_entries(self):
        raw = [{'title': '  Acetate ', 'text': ' Rich. '}, {'title': ''}, 'junk', {'text': 'no title'},
               {'title': 'Hinge', 'text': None}]
        self.assertEqual(normalize_highlights(raw),
                         [{'title': 'Acetate', 'text': 'Rich.'}, {'title': 'Hinge', 'text': ''}])
        self.assertEqual(normalize_highlights(None), [])
        self.assertEqual(normalize_highlights({'title': 'x'}), [])


class HighlightModelTests(TestCase):
    def test_defaults_to_empty_list_and_is_optional(self):
        product = make_product()
        product.refresh_from_db()
        self.assertEqual(product.highlights, [])
        product.full_clean()  # blank=True: an empty list passes model validation

    def test_full_clean_rejects_invalid_highlights(self):
        product = make_product(highlights=[{'text': 'missing title'}])
        with self.assertRaises(ValidationError) as ctx:
            product.full_clean()
        self.assertIn('highlights', ctx.exception.message_dict)

    def test_round_trips_through_the_database(self):
        product = make_product(highlights=MADDOX_HIGHLIGHTS)
        product.refresh_from_db()
        self.assertEqual(product.highlights, MADDOX_HIGHLIGHTS)


class HighlightApiTests(TestCase):
    """The product page loads GET /api/products/<model_number>/."""

    def setUp(self):
        self.client = APIClient()

    def test_empty_highlights_are_an_empty_list(self):
        make_product('2001')
        res = self.client.get('/api/products/2001/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['highlights'], [])

    def test_present_highlights_are_returned_in_order(self):
        make_product('1819', highlights=MADDOX_HIGHLIGHTS)
        res = self.client.get('/api/products/1819/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['highlights'], MADDOX_HIGHLIGHTS)

    def test_bad_stored_data_never_breaks_the_page(self):
        # Data written around the validator (shell, raw SQL) is cleaned on the way out.
        product = make_product('3003')
        ProductInfo.objects.filter(pk=product.pk).update(
            highlights=[{'title': 'Good', 'text': 'ok'}, {'nope': 1}, 'junk'])
        res = self.client.get('/api/products/3003/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['highlights'], [{'title': 'Good', 'text': 'ok'}])

    def test_existing_fields_still_present(self):
        make_product('1819')
        data = ProductSerializer(ProductInfo.objects.get(model_number='1819')).data
        for key in ('frame_width', 'lens_width', 'bridge', 'lens_height', 'temple_length',
                    'productInstance', 'productReview', 'productTag', 'highlights'):
            self.assertIn(key, data)

    def test_paged_list_includes_highlights(self):
        make_product('1819', highlights=MADDOX_HIGHLIGHTS)
        make_product('2001')
        res = self.client.get('/api/products/paged_product?page=1&number=10')
        self.assertEqual(res.status_code, 200)
        by_model = {p['model_number']: p['highlights'] for p in res.json()['results']}
        self.assertEqual(by_model, {'1819': MADDOX_HIGHLIGHTS, '2001': []})


class HighlightAdminTests(TestCase):
    def test_line_format_round_trip(self):
        text = 'Thick-cut acetate | Substantial, high-quality feel.\n\n3-barrel metal hinge | Heavy-duty, stays aligned.'
        self.assertEqual(parse_highlight_lines(text), MADDOX_HIGHLIGHTS)
        self.assertEqual(parse_highlight_lines(format_highlight_lines(MADDOX_HIGHLIGHTS)), MADDOX_HIGHLIGHTS)
        self.assertEqual(parse_highlight_lines('Title only'), [{'title': 'Title only', 'text': ''}])

    def test_blank_admin_input_means_no_highlights(self):
        for raw in ('', '   ', '\n\n'):
            self.assertEqual(parse_highlight_lines(raw), [])

    def test_line_without_title_is_rejected(self):
        with self.assertRaises(ValidationError):
            parse_highlight_lines('| text with no title')

    def _form_data(self, product, highlights):
        data = {f.name: getattr(product, f.attname) for f in ProductInfo._meta.fields
                if f.editable and f.name not in ('id', 'highlights')}
        data['supplier'] = product.supplier_id
        data['highlights'] = highlights
        return data

    def test_admin_form_saves_empty_and_filled(self):
        product = make_product()
        form = ProductInfoAdminForm(data=self._form_data(product, ''), instance=product)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().highlights, [])

        form = ProductInfoAdminForm(
            data=self._form_data(product, 'Thick-cut acetate | Substantial, high-quality feel.'),
            instance=product)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().highlights, [MADDOX_HIGHLIGHTS[0]])

    def test_admin_form_shows_field_error(self):
        product = make_product()
        too_many = '\n'.join(f'Point {i}' for i in range(MAX_HIGHLIGHTS + 1))
        form = ProductInfoAdminForm(data=self._form_data(product, too_many), instance=product)
        self.assertFalse(form.is_valid())
        self.assertIn('highlights', form.errors)

    def test_admin_change_page_renders_lines(self):
        product = make_product(highlights=MADDOX_HIGHLIGHTS)
        admin_user = get_user_model().objects.create_superuser(
            username='admin@example.com', password='pw-123456789')
        self.client.force_login(admin_user)
        res = self.client.get(f'/admin/Product/productinfo/{product.pk}/change/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Thick-cut acetate | Substantial, high-quality feel.')
