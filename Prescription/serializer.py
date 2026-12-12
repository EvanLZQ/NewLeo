from decimal import Decimal

from rest_framework import serializers

from .models import *

__all__ = ['PrescriptionSerializer', 'PrismSerializer', 'PrescriptionUploadSerializer']


# Plausible optical ranges, deliberately wider than what the storefront form
# offers today (sphere +-12, cylinder +-6 now but +-12 until recently, axis
# 0-180, ADD 0.25-8, PD 40-90 split per eye, prism 0.5-5) so no Rx the site
# could have saved becomes unsaveable; they only stop absurd values such as
# axis 500 or PD 99999 (audit P2-10). Checked only for fields that are sent.
RX_RANGES = {
    'sphere_l': (-20, 20), 'sphere_r': (-20, 20),
    'cylinder_l': (-12, 12), 'cylinder_r': (-12, 12),
    'axis_l': (0, 180), 'axis_r': (0, 180),
    'add_l': (0, 10), 'add_r': (0, 10),
    'pd_l': (0, 100), 'pd_r': (0, 100),
    'base_l': (0, 360), 'base_r': (0, 360),
}
PRISM_VALUE_RANGE = (0, 20)


def _range_errors(values, ranges):
    errors = {}
    for field, (low, high) in ranges.items():
        value = values.get(field)
        if value is None:
            continue
        if not (Decimal(low) <= value <= Decimal(high)):
            errors[field] = [f'Must be between {low} and {high}.']
    return errors


class PrismSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        errors = _range_errors(
            attrs, {name: PRISM_VALUE_RANGE for name in _PRISM_WRITABLE_FIELDS
                    if name.split('_')[1] == 'value'})
        if errors:
            raise serializers.ValidationError({'prism': errors})
        return attrs

    class Meta:
        model = PrescriptionPrism
        fields = [
            'id',
            'prescription',
            'horizontal_value_l',
            'horizontal_direction_l',
            'horizontal_value_r',
            'horizontal_direction_r',
            'vertical_value_l',
            'vertical_direction_l',
            'vertical_value_r',
            'vertical_direction_r',
        ]


# Fields PrismSerializer accepts on write, besides 'id'/'prescription' (set
# by _sync_prism itself, not taken from client input).
_PRISM_WRITABLE_FIELDS = [
    'horizontal_value_l', 'horizontal_direction_l',
    'horizontal_value_r', 'horizontal_direction_r',
    'vertical_value_l', 'vertical_direction_l',
    'vertical_value_r', 'vertical_direction_r',
]


# A blank eye from the form is plano. The columns are NOT NULL, so null
# must become 0 before it is written.
_PLANO_IF_BLANK = (
    "sphere_l", "sphere_r", "cylinder_l", "cylinder_r", "add_l", "add_r",
)


class PrescriptionSerializer(serializers.ModelSerializer):
    # many=True/read_only=True on the OUTPUT side only (matches
    # PrescriptionPrism's FK-per-row shape) — DRF can't auto-write a nested
    # many=True serializer, so writes are handled manually in create()/
    # update() below via _sync_prism, reading 'prism' out of the raw request
    # body (self.initial_data) rather than through this field.
    prism = PrismSerializer(many=True, read_only=True)

    class Meta:
        model = PrescriptionInfo
        fields = [
            'id',
            'nickname',
            'prism',
            'pd_l',
            'pd_r',
            'sphere_l',
            'sphere_r',
            'cylinder_l',
            'cylinder_r',
            'axis_l',
            'axis_r',
            'base_l',
            'base_r',
            'add_l',
            'add_r',
            'created_at',
            'updated_at',
        ]

    def validate(self, attrs):
        errors = _range_errors(attrs, RX_RANGES)
        if errors:
            raise serializers.ValidationError(errors)
        # Check the prism now, not after the prescription row is written.
        prism = getattr(self, 'initial_data', {}).get('prism') if hasattr(
            getattr(self, 'initial_data', None), 'get') else None
        if prism:
            if not isinstance(prism, dict):
                raise serializers.ValidationError({'prism': ['Expected an object.']})
            probe = PrismSerializer(data={key: prism.get(key) for key in _PRISM_WRITABLE_FIELDS})
            probe.fields.pop('prescription', None)
            if not probe.is_valid():
                raise serializers.ValidationError({'prism': probe.errors})
        return attrs

    def to_internal_value(self, data):
        if hasattr(data, "copy"):
            data = data.copy()
        else:
            data = dict(data)
        for key in _PLANO_IF_BLANK:
            if key in data and data[key] in (None, ""):
                data[key] = "0"
        return super().to_internal_value(data)

    def _sync_prism(self, prescription, prism_data):
        """
        Replace whatever Prism row(s) this prescription has with the single
        row 'prism_data' describes (or with nothing, when prism_data is
        falsy — the customer unchecked "Add Prism" / never checked it).
        Delete-then-recreate rather than update-in-place: the form always
        submits its current full state, never a partial diff, so there's
        nothing to merge.
        """
        prescription.prism.all().delete()
        if not prism_data:
            return
        prism_serializer = PrismSerializer(data={
            'prescription': prescription.id,
            **{key: prism_data.get(key) for key in _PRISM_WRITABLE_FIELDS},
        })
        prism_serializer.is_valid(raise_exception=True)
        prism_serializer.save()

    def create(self, validated_data):
        prism_data = self.initial_data.get('prism')
        instance = super().create(validated_data)
        self._sync_prism(instance, prism_data)
        return instance

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        # Partial updates (PATCH) may not touch prism at all — only sync
        # when the client actually sent a 'prism' key, so a save that isn't
        # about prism (e.g. renaming a saved prescription) can't accidentally
        # wipe existing prism data just because it omitted the key.
        if 'prism' in self.initial_data:
            self._sync_prism(instance, self.initial_data.get('prism'))
        return instance


class PrescriptionUploadSerializer(serializers.ModelSerializer):
    """Upload metadata. There is deliberately no public file URL: the file is
    in private storage and `download_url` is the authenticated API view,
    which re-checks ownership (owner, that guest session, or staff)."""
    is_pdf = serializers.BooleanField(read_only=True)
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = PrescriptionUpload
        fields = ['id', 'original_name', 'content_type', 'size', 'is_pdf',
                  'download_url', 'created_at']
        read_only_fields = fields

    def get_download_url(self, obj):
        from django.urls import reverse
        return reverse('prescription-upload-file', args=[obj.pk])
