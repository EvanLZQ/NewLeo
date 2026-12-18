from django.conf import settings
from django.db.models import Prefetch
from rest_framework import serializers
from .models import *
from .bogo import bogo_category_allowed, is_bogo_promotion_record
from .highlights import normalize_highlights

__all__ = ['ProductSerializer', 'ProductInstanceSerializer',
           'ProductImageSerializer', 'ProductReviewSerializer', 'ProductPromotionSerializer',
           'TargetInstanceSerializer', 'SKUtoModelSerializer',
           'TryOnFrameSerializer', 'first_tryon_url', 'storefront_prefetches']


def first_tryon_url(instance, *, images=None):
    """URL of the colour's try-on cut-out, or None if it has none.

    Same tolerance as mask_img: several rows -> the lowest id wins. Reads
    the (usually prefetched) productImage relation, so no extra queries.
    """
    source = images if images is not None else instance.productImage.all()
    rows = sorted(
        (img for img in source
         if img.image_type == 'tryon' and img.image),
        key=lambda img: img.id,
    )
    if not rows:
        return None
    return f'{settings.MEDIA_BASE_URL}{rows[0].image.url}'


class ProductReviewSerializer(serializers.ModelSerializer):
    """Public (approved) review. No email, order or account data."""
    author = serializers.SerializerMethodField()
    variant = serializers.SerializerMethodField()

    def get_author(self, obj):
        return obj.display_name or ('Verified buyer' if obj.verified_buyer else 'Eyelovewear customer')

    def get_variant(self, obj):
        # Colour the reviewer bought (verified-buyer reviews only).
        item = obj.order_item
        return item.frame.color_display_name if item is not None and item.frame_id else None

    class Meta:
        model = ProductReview
        fields = [
            'id',
            'slug',
            'title',
            'content',
            'online',
            'rating',
            'created_at',
            'author',
            'verified_buyer',
            'variant',
        ]


def approved_reviews(product):
    """Only moderator-approved reviews are ever public."""
    cached = getattr(product, '_approved_reviews', None)
    if cached is not None:  # filled by storefront_prefetches()
        return cached
    return (product.productReview.filter(status=ProductReview.STATUS_APPROVED)
            .select_related('order_item__frame').order_by('-created_at'))


def storefront_prefetches():
    """Prefetch list for any queryset of ProductInfo that goes through
    ProductSerializer (listing, filter, search).

    The serializer used to call `obj.productInstance.filter(online=True)` and
    `productReview.filter(...)`; a .filter() on a prefetched relation ignores
    the prefetch and issues a fresh query per product (about 7 per product).
    These Prefetch objects already carry the online / approved filters and
    store the rows under private attributes the serializer reads."""
    instances = (ProductInstance.objects.filter(online=True).order_by('id')
                 .select_related('color_img')
                 .prefetch_related('productImage', 'productPromotion'))
    reviews = (ProductReview.objects.filter(status=ProductReview.STATUS_APPROVED)
               .select_related('order_item__frame').order_by('-created_at'))
    return [
        Prefetch('productInstance', queryset=instances, to_attr='_online_instances'),
        Prefetch('productReview', queryset=reviews, to_attr='_approved_reviews'),
        'productTag',
    ]


class ProductPromotionSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductPromotion
        fields = [
            'name',
            'code',
            'promo_type',
            'promo_value',
            'description',
            'slug',
            'is_featured',
            'is_active',
            'promo_img',
        ]


class ProductImageImageOnlySerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    def get_image(self, obj):
        if obj.image:
            return f'{settings.MEDIA_BASE_URL}{obj.image.url}'
        return None

    class Meta:
        model = ProductImage
        fields = ['image']


class ProductImageSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    def get_image(self, obj):
        if obj.image:
            return f'{settings.MEDIA_BASE_URL}{obj.image.url}'
        return None

    class Meta:
        model = ProductImage
        fields = ['image', 'alt', 'image_type', 'white_background']


class ProductInstanceSerializer(serializers.ModelSerializer):
    carousel_img = serializers.SerializerMethodField()
    carousel_img_white_bg = serializers.SerializerMethodField()
    detail_img = serializers.SerializerMethodField()
    detail_img_white_bg = serializers.SerializerMethodField()
    mask_img = serializers.SerializerMethodField()
    tryon_img = serializers.SerializerMethodField()
    color_img_url = serializers.SerializerMethodField()
    product_name = serializers.SerializerMethodField()
    model_number = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    productPromotion = serializers.SerializerMethodField()
    unavailable_reason = serializers.SerializerMethodField()

    def get_unavailable_reason(self, obj):
        from .availability import frame_block_reason
        return frame_block_reason(obj)

    def get_product_name(self, obj):
        return obj.product.name if obj.product else ''

    def get_model_number(self, obj):
        # Needed to build the /products/:model/:sku link (e.g. from the cart).
        return obj.product.model_number if obj.product else ''

    def get_category(self, obj):
        return obj.product.category if obj.product else None

    def get_productPromotion(self, obj):
        # Iterate .all() so prefetched productPromotion rows pay zero extra queries.
        # Strip BOGO promotions from excluded categories (sunglasses / clip-on / orphan)
        # while preserving unrelated promotions.
        promos = list(obj.productPromotion.all())
        if not bogo_category_allowed(getattr(obj, 'product', None)):
            promos = [p for p in promos if not is_bogo_promotion_record(p)]
        return ProductPromotionSerializer(promos, many=True).data

    def _all_images(self, obj):
        # Cache ordered image rows per serialized instance so URL lists,
        # white_background flags, mask_img and tryon_img all read one
        # consistent snapshot (and non-prefetched endpoints do one query).
        cache = getattr(self, '_instance_images_cache', None)
        key = id(obj)
        if cache is not None and key in cache:
            return cache[key]
        rows = list(obj.productImage.all())
        if cache is not None:
            cache[key] = rows
        return rows

    def _images_of_type(self, obj, image_type):
        return [
            img for img in self._all_images(obj)
            if img.image_type == image_type and img.image
        ]

    def get_carousel_img(self, obj):
        return [
            f'{settings.MEDIA_BASE_URL}{img.image.url}'
            for img in self._images_of_type(obj, 'carousel')
        ]

    def get_carousel_img_white_bg(self, obj):
        return [
            bool(img.white_background)
            for img in self._images_of_type(obj, 'carousel')
        ]

    def get_detail_img(self, obj):
        return [
            f'{settings.MEDIA_BASE_URL}{img.image.url}'
            for img in self._images_of_type(obj, 'detail')
        ]

    def get_detail_img_white_bg(self, obj):
        return [
            bool(img.white_background)
            for img in self._images_of_type(obj, 'detail')
        ]

    def get_mask_img(self, obj):
        # Single lens-tint overlay image (not a list, unlike carousel/detail)
        # aligned to carousel_img[0] — used for the real-time lens-color
        # preview. Deliberately tolerant of bad data: multiple mask rows
        # just means "use the first one" (sorted by id, so it's whichever
        # was uploaded first, not upload order in the request), and zero
        # mask rows returns None so the frontend can skip the overlay
        # entirely instead of crashing on a missing image.
        masks = sorted(
            (img for img in self._all_images(obj)
             if img.image_type == 'mask' and img.image),
            key=lambda img: img.id,
        )
        if not masks:
            return None
        return f'{settings.MEDIA_BASE_URL}{masks[0].image.url}'

    def get_tryon_img(self, obj):
        # Transparent frame cut-out for the photo try-on. None means "this
        # colour has no try-on image" and the storefront hides the button.
        return first_tryon_url(obj, images=self._all_images(obj))

    def get_color_img_url(self, obj):
        img_url = obj.color_img.color_img.url if obj.color_img else ''
        return f'{settings.MEDIA_BASE_URL}{img_url}'

    def to_representation(self, obj):
        cache = getattr(self, '_instance_images_cache', None)
        created_cache = cache is None
        if created_cache:
            cache = {}
            self._instance_images_cache = cache
        key = id(obj)
        try:
            rep = super().to_representation(obj)
        finally:
            cache.pop(key, None)
            if created_cache:
                delattr(self, '_instance_images_cache')
        rep.pop('created_at', None)
        rep.pop('updated_at', None)
        rep.pop('id', None)
        rep.pop('product', None)
        return rep

    def create(self, validated_data):
        try:
            # Try to get an existing instance
            instance = ProductInstance.objects.get(sku=validated_data['sku'])
            return instance
        except ProductInstance.DoesNotExist:
            # If it doesn't exist, create a new one
            return super().create(validated_data)

    class Meta:
        model = ProductInstance
        fields = ['slug',
                  'sku',
                  'stock',
                  'reduced_price',
                  'price',
                  'carousel_img',
                  'carousel_img_white_bg',
                  'detail_img',
                  'detail_img_white_bg',
                  'mask_img',
                  'tryon_img',
                  'color_img_url',
                  'color_base_name',
                  'color_display_name',
                  'description',
                  'product_name',
                  'model_number',
                  'category',
                  'productPromotion',
                  'unavailable_reason']


class ProductTagSerializer(serializers.ModelSerializer):
    # Never output (it was always popped), and serializing it cost one query
    # per tag per product, so skip building it at all.
    _NOT_OUTPUT = ('created_at', 'updated_at', 'id', 'product')

    def to_representation(self, obj):
        rep = {}
        for field in self._readable_fields:
            if field.field_name in self._NOT_OUTPUT:
                continue
            value = field.get_attribute(obj)
            rep[field.field_name] = None if value is None else field.to_representation(value)
        return rep

    class Meta:
        model = ProductTag
        fields = '__all__'

    def create(self, validated_data):
        # Ensures that existing tags are used instead of creating new ones
        tag, _ = ProductTag.objects.get_or_create(**validated_data)
        return tag

    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


class ProductSerializer(serializers.ModelSerializer):
    productInstance = serializers.SerializerMethodField()
    productReview = serializers.SerializerMethodField()
    # Optional selling points; always a clean list ([] = none, PDP hides the cards).
    highlights = serializers.SerializerMethodField()

    def get_highlights(self, obj):
        return normalize_highlights(obj.highlights)

    productTag = ProductTagSerializer(many=True)

    def get_productInstance(self, obj):
        instances = getattr(obj, '_online_instances', None)
        if instances is None:  # not prefetched (single-product views)
            instances = obj.productInstance.filter(online=True)
        else:
            for instance in instances:  # the serializer reads instance.product
                instance.product = obj
        serializer = ProductInstanceSerializer(instances, many=True)
        return serializer.data

    def get_productReview(self, obj):
        # Approved reviews only (pending/rejected text is never public).
        return ProductReviewSerializer(approved_reviews(obj), many=True).data

    def to_representation(self, obj):
        rep = super().to_representation(obj)
        rep.pop('created_at', None)
        rep.pop('updated_at', None)
        return rep

    def update(self, instance, validated_data):
        tags_data = validated_data.pop('productTag', [])
        # Handling existing tags and linking them properly
        instance.productTag.clear()
        for tag_data in tags_data:
            tag, _ = ProductTag.objects.get_or_create(**tag_data)
            instance.productTag.add(tag)

        # Update other product fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance

    class Meta:
        model = ProductInfo
        fields = [
            'id',
            'model_number',
            'name',
            'category',
            'price',
            'description',
            'frame_width',
            'lens_width',
            'bridge',
            'temple_length',
            'lens_height',
            'upper_wearable_width',
            'lower_wearable_width',
            'letter_size',
            'string_size',
            'frame_weight',
            'bifocal',
            'gender',
            'nose_pad',
            'frame_style',
            'pd_upper_range',
            'pd_lower_range',
            'highlights',
            'productInstance',
            'productReview',
            'productTag'
        ]


class TargetInstanceSerializer(serializers.ModelSerializer):
    productInstance = serializers.SerializerMethodField()
    productReview = serializers.SerializerMethodField()
    # Optional selling points; always a clean list ([] = none, PDP hides the cards).
    highlights = serializers.SerializerMethodField()

    def get_highlights(self, obj):
        return normalize_highlights(obj.highlights)

    def get_productInstance(self, obj):
        sku = self.context['sku']
        instances = obj.productInstance.filter(online=True, sku=sku).first()
        if instances is not None:
            instances.product = obj
        serializer = ProductInstanceSerializer(instances, many=False)
        return [serializer.data]

    def get_productReview(self, obj):
        return ProductReviewSerializer(approved_reviews(obj), many=True).data

    def to_representation(self, obj):
        rep = super().to_representation(obj)
        rep.pop('created_at', None)
        rep.pop('updated_at', None)
        return rep

    class Meta:
        model = ProductInfo
        fields = [
            'id',
            'model_number',
            'name',
            'category',
            'price',
            'description',
            'frame_width',
            'lens_width',
            'bridge',
            'temple_length',
            'lens_height',
            'upper_wearable_width',
            'lower_wearable_width',
            'letter_size',
            'string_size',
            'frame_weight',
            'bifocal',
            'gender',
            'nose_pad',
            'frame_style',
            'pd_upper_range',
            'pd_lower_range',
            'highlights',
            'productInstance',
            'productReview',
        ]


class SKUtoModelSerializer(serializers.ModelSerializer):
    def to_representation(self, obj):
        rep = super().to_representation(obj)
        rep.pop('created_at', None)
        rep.pop('updated_at', None)
        return rep

    class Meta:
        model = ProductInfo
        fields = [
            'model_number',
            'name',
            'category',
            'price',
        ]


class TryOnFrameSerializer(serializers.ModelSerializer):
    """Slim per-product payload for the try-on "switch frame" strip.

    Only online colours that have a try-on image are listed; the view drops
    products left with none. Expects productInstance__productImage and
    productInstance__color_img to be prefetched.
    """
    colors = serializers.SerializerMethodField()

    def get_colors(self, obj):
        out = []
        for inst in sorted(obj.productInstance.all(), key=lambda i: i.id):
            if not inst.online:
                continue
            url = first_tryon_url(inst)
            if not url:
                continue
            carousel = sorted(
                (img for img in inst.productImage.all()
                 if img.image_type == 'carousel' and img.image),
                key=lambda img: img.id,
            )
            out.append({
                'sku': inst.sku,
                'color_display_name': inst.color_display_name,
                'color_img_url': (
                    f'{settings.MEDIA_BASE_URL}{inst.color_img.color_img.url}'
                    if inst.color_img and inst.color_img.color_img else ''),
                'thumbnail': (f'{settings.MEDIA_BASE_URL}{carousel[0].image.url}'
                              if carousel else None),
                'tryon_img': url,
            })
        return out

    class Meta:
        model = ProductInfo
        fields = ['model_number', 'name', 'category', 'price', 'frame_width', 'lens_width',
                  'bridge', 'lens_height', 'colors']
