from rest_framework import serializers

from Order.models import CompleteSet
from Product.models import ProductInfo
from .models import *
from General.serializer import AddressSerializer
from Product.serializer import *
from Order.serializer import CompleteSetSerializer
from Order.service.order_service import bogo_discount_for_sets, bogo_free_item_ids

__all__ = ['CustomerProfileSerializer', 'CustomerSerializer', 'CustomerSavedPaymentSerializer',
           'CustomerSavedAddresses', 'ShoppingCartSerializer', 'CustomerCreateSerializer', 'StoreCreditActivitySerializer',
           'WishListSerializer']


class CustomerSavedPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerSavedPayment
        fields = [
            'payment_method_type',
            'token',
            'last4',
            'card_brand',
            'expiry_date',
        ]


class CustomerSavedAddresses(serializers.ModelSerializer):
    class Meta:
        model = CustomerSavedAddress
        fields = [
            'fullname',
            'phone',
            'address',
            'city',
            'province_state',
            'country',
            'post_code',
            'instruction',
        ]


class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerInfo
        fields = [
            'username',
            'first_name',
            'last_name',
            'phone',
            'gender',
            'birth_date',
            'icon_url',
            'level',
        ]


class CustomerCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerInfo
        fields = [
            'username',
            'password',
        ]

    def create(self, validated_data):
        user = CustomerInfo(**validated_data)
        user.email = validated_data['username']   # sync inherited email field
        user.password = make_password(validated_data['password'])
        user.save()
        return user


class CustomerProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerInfo
        fields = [
            'first_name',
            'last_name',
            'phone',
            'gender',
            'birth_date',
            'icon_url',
        ]


class ShoppingCartSerializer(serializers.ModelSerializer):
    # Write-only: cart membership is submitted as a bare list of {id}
    # objects — update() below only ever reads `.id` off each entry. This
    # has to be declared separately from the read shape because
    # CompleteSetSerializer.to_representation() relabels lens_type /
    # function_path / index_option / color_option / coating as
    # human-readable strings for display, while those same field names are
    # PrimaryKeyRelatedField (expecting a plain integer id) when
    # CompleteSetSerializer validates input. Round-tripping a GET response
    # straight back into this field — which is exactly what the frontend
    # does when adding to cart — fails PK validation against the label
    # strings. See to_representation() below for the actual read shape.
    eyeglasses_set = serializers.ListField(
        child=serializers.DictField(), required=False, write_only=True)
    active_subtotal = serializers.SerializerMethodField()
    bogo_discount = serializers.SerializerMethodField()
    bogo_free_item_ids = serializers.SerializerMethodField()

    class Meta:
        model = ShoppingCart
        fields = [
            'id',
            'eyeglasses_set',
            'active_subtotal',
            'bogo_discount',
            'bogo_free_item_ids',
            'created_at',
            'updated_at',
        ]

    def _visible_sets(self, instance):
        """The cart's pairs this view may show. A signed-out (guest) cart
        lists only pairs nobody has claimed (plus, for a tab that has not
        noticed it is signed in, the caller's own): membership of a pair an
        account claimed is not access."""
        sets = instance.eyeglasses_set.all()
        guest_request = self.context.get('guest_view')
        if guest_request is not None:
            from django.db.models import Q
            user = getattr(guest_request, 'user', None)
            visible = Q(created_by__isnull=True)
            if user is not None and user.is_authenticated:
                visible |= Q(created_by=user)
            sets = sets.filter(visible)
        return sets

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        # Newest addition first — nothing else in this chain orders the
        # M2M read, so it otherwise falls back to arbitrary DB order.
        sets = self._visible_sets(instance).order_by('-id')
        rep['eyeglasses_set'] = CompleteSetSerializer(sets, many=True).data
        return rep

    def update(self, instance, validated_data):
        set_data = validated_data.pop('eyeglasses_set', [])
        request = self.context.get('request')

        # A PATCH that does not mention eyeglasses_set must leave the cart
        # alone (it used to empty it). Only an explicit list replaces it.
        if 'eyeglasses_set' not in getattr(self, 'initial_data', {'eyeglasses_set': None}):
            for attr, value in validated_data.items():
                setattr(instance, attr, value)
            instance.save()
            return instance

        # Security fix 2026-11-11: only items the caller already owns (in this
        # cart, on their own order, or created by them / this session and
        # not yet on an order) may be put in the cart. The old rule accepted
        # any item not on an order, so any account could pull another
        # shopper's item (and its prescription) into its cart by id.
        # Unowned or missing ids are skipped silently, same as before.
        from Order.ownership import owned_complete_sets
        wanted_ids = []
        for item in set_data:
            set_id = item.get('id')
            if isinstance(set_id, int) or (isinstance(set_id, str) and set_id.isdigit()):
                wanted_ids.append(int(set_id))
        if request is not None:
            allowed = set(owned_complete_sets(request).filter(
                id__in=wanted_ids).values_list('id', flat=True))
        else:
            allowed = set()
        already_in_cart = set(instance.eyeglasses_set.filter(
            id__in=wanted_ids).values_list('id', flat=True))
        keep = [i for i in wanted_ids if i in allowed or i in already_in_cart]
        # #5: newly added pairs whose frame cannot be sold are skipped, like
        # unowned ids; pairs already in the cart stay.
        from Product.availability import blocked_items
        new_ids = [i for i in keep if i not in already_in_cart]
        if new_ids:
            skip = {b['id'] for b in blocked_items(
                CompleteSet.objects.filter(id__in=new_ids).select_related('frame'))}
            keep = [i for i in keep if i not in skip]

        # Ownership is judged again under a row lock, and pairs a guest made
        # are claimed by the account (same rule as the incremental PATCH).
        from django.db import transaction
        with transaction.atomic():
            user = getattr(request, 'user', None)
            if new_ids and user is not None and getattr(user, 'is_authenticated', False):
                from Order.ownership import attach_for_account
                fresh_ids = set(attach_for_account(user, [i for i in keep if i in new_ids]))
                keep = [i for i in keep if i in already_in_cart or i in fresh_ids]
            instance.eyeglasses_set.clear()
            if keep:
                instance.eyeglasses_set.add(*CompleteSet.objects.filter(id__in=keep))

        # Update other fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance

    def get_active_subtotal(self, obj):
        if self.context.get('guest_view') is None:
            return obj.active_sets_subtotal()
        return sum([cs.sub_total for cs in self._visible_sets(obj).filter(saved_for_later=False)])

    def _active_bogo_sets(self, obj):
        # #C18: a pair that cannot be bought (lens no longer offered, frame
        # offline/sold out) takes no part in BOGO, same as the storefront.
        # Priced once per serialized cart: both BOGO fields share the answer.
        cache = self.__dict__.setdefault('_bogo_sets_cache', {})
        if obj.pk not in cache:
            from Product.availability import cart_item_blocked
            cache[obj.pk] = [
                cs for cs in (
                    self._visible_sets(obj)
                    .filter(saved_for_later=False, order__isnull=True)
                    .select_related('frame__product', 'prescription')
                    .prefetch_related('frame__productPromotion', 'coatings'))
                if not cart_item_blocked(cs)
            ]
        return cache[obj.pk]

    def get_bogo_discount(self, obj):
        return str(bogo_discount_for_sets(self._active_bogo_sets(obj)))

    def get_bogo_free_item_ids(self, obj):
        return bogo_free_item_ids(self._active_bogo_sets(obj))


class StoreCreditActivitySerializer(serializers.ModelSerializer):
    class Meta:
        model = StoreCreditActivity
        fields = [
            'total_amount',
            'change_amount',
            'description',
            'created_at',
        ]


class WishListSerializer(serializers.ModelSerializer):
    product = ProductSerializer(many=True, required=False)

    class Meta:
        model = WishList
        fields = [
            'id',
            'product',
            'created_at',
            'updated_at',
        ]

    def update(self, instance, validated_data):
        from django.db import transaction

        # Handle the product field separately. A PATCH that does not mention
        # `product` leaves the list alone (it used to empty it), and every
        # model is resolved BEFORE anything is cleared, all inside one
        # transaction, so an unresolvable model can no longer leave the list
        # half-rebuilt or empty.
        if 'product' in validated_data:
            products_data = validated_data.pop('product')
            products = []
            for product_data in products_data:
                product_model = product_data.get('model_number')
                product_instance = ProductInfo.objects.current(product_model)
                if product_instance is None:
                    raise serializers.ValidationError(
                        {'product': [f'Product {product_model} is no longer available.']})
                products.append(product_instance)
            with transaction.atomic():
                instance.product.set(products)
        # Update other fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance
