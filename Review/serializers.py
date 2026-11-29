import re

from django.conf import settings
from django.utils.html import strip_tags
from rest_framework import serializers

from Product.models import ProductReview
from Product.serializer import ProductReviewSerializer

TITLE_MIN, TITLE_MAX = 3, 80
CONTENT_MIN, CONTENT_MAX = 20, 2000

# Links are the main spam vector; reviews don't need them. Matches
# http(s)://, www., and bare domains with a common TLD ("cheap-pills.shop").
_LINK_RE = re.compile(
    r'(https?://|www\.|\b[a-z0-9][a-z0-9-]*\.(com|net|org|info|biz|io|co|xyz|top|shop|site|online|store|'
    r'link|click|ru|cn|me|ly|app|club|vip|live|us|uk|ca)\b)',
    re.IGNORECASE)
_EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
_REPEAT_RE = re.compile(r'(.)\1{9,}')          # "aaaaaaaaaa", "!!!!!!!!!!"
_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

LINK_MESSAGE = "Links and email addresses aren't allowed in reviews. Please remove them."


def clean_text(value, *, multiline):
    value = strip_tags(value or '')
    value = _CONTROL_RE.sub('', value).replace('\r\n', '\n').replace('\r', '\n')
    if multiline:
        lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in value.split('\n')]
        value = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines))
    else:
        value = re.sub(r'\s+', ' ', value)
    return value.strip()


def _check_spam(value):
    if _LINK_RE.search(value) or _EMAIL_RE.search(value):
        raise serializers.ValidationError(LINK_MESSAGE)
    if _REPEAT_RE.search(value):
        raise serializers.ValidationError('Please write your review in your own words.')


class ReviewInputSerializer(serializers.Serializer):
    rating = serializers.IntegerField(
        min_value=1, max_value=5,
        error_messages={'required': 'Please choose a star rating.', 'null': 'Please choose a star rating.',
                        'invalid': 'Please choose a star rating.',
                        'min_value': 'Please choose a star rating.', 'max_value': 'Please choose a star rating.'})
    title = serializers.CharField(max_length=200, error_messages={'blank': 'Please add a title.',
                                                                  'required': 'Please add a title.'})
    content = serializers.CharField(max_length=10000, error_messages={'blank': 'Please write your review.',
                                                                      'required': 'Please write your review.'})

    def validate_title(self, value):
        value = clean_text(value, multiline=False)
        if len(value) < TITLE_MIN:
            raise serializers.ValidationError(f'Please add a title (at least {TITLE_MIN} characters).')
        if len(value) > TITLE_MAX:
            raise serializers.ValidationError(f'Keep the title under {TITLE_MAX} characters.')
        _check_spam(value)
        return value

    def validate_content(self, value):
        value = clean_text(value, multiline=True)
        if len(value) < CONTENT_MIN:
            raise serializers.ValidationError(
                f'Please write at least {CONTENT_MIN} characters so other shoppers can learn from it.')
        if len(value) > CONTENT_MAX:
            raise serializers.ValidationError(f'Please keep your review under {CONTENT_MAX} characters.')
        _check_spam(value)
        return value


# ── Output ───────────────────────────────────────────────────────────────────

def _image_url(image):
    return f'{settings.MEDIA_BASE_URL}{image.image.url}' if image and image.image else None


def _first_carousel(instance):
    if instance is None:
        return None
    imgs = sorted((i for i in instance.productImage.all() if i.image_type == 'carousel' and i.image),
                  key=lambda i: i.id)
    return _image_url(imgs[0]) if imgs else None


def product_card(product, instance=None):
    """Small product summary for the account / invite pages."""
    if instance is None or instance.product_id != product.id:
        instance = next((i for i in product.productInstance.all() if i.online), None)
    thumb = _first_carousel(instance)
    if thumb is None and instance is not None:
        other = next((i for i in product.productInstance.all() if i.online and _first_carousel(i)), None)
        thumb = _first_carousel(other)
    return {
        'model_number': product.model_number,
        'name': product.name or product.model_number,
        'sku': instance.sku if instance else None,
        'color': instance.color_display_name if instance else None,
        'thumbnail': thumb,
    }


STATUS_LABELS = dict(ProductReview.STATUS_CHOICES)


def own_review_data(review):
    """A review as its author sees it (status + rejection reason)."""
    instance = review.order_item.frame if review.order_item_id else None
    return {
        'id': review.id,
        'status': review.status,
        'status_label': STATUS_LABELS.get(review.status, review.status),
        'rejection_reason': review.rejection_reason if review.status == ProductReview.STATUS_REJECTED else '',
        'rating': review.rating,
        'title': review.title,
        'content': review.content,
        'verified_buyer': review.verified_buyer,
        'display_name': review.display_name,
        'created_at': review.created_at,
        'submitted_at': review.submitted_at or review.created_at,
        'moderated_at': review.moderated_at,
        'can_edit': review.verified_buyer,
        'product': product_card(review.product, instance),
    }


# Same shape the product API embeds as `productReview`.
PublicReviewSerializer = ProductReviewSerializer
