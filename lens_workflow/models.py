from django.core.validators import MinValueValidator
from django.conf import settings
from django.db import models

__all__ = [
    "LensType",
    "LensFunctionPath",
    "LensIndexOption",
    "LensColorOption",
    "LensCoating",
    "LensIndexRecommendationRule",
    "LensReaderStrength",
    "LensPriceBlock",
    "LensPriceCell",
    "LensPriceImport",
    "LensLine",
    "PriceTableVersion",
    "PriceBlock",
    "LensPricingSettings",
]


class TimeStampedModel(models.Model):
    """
    Reusable base model for created/updated timestamps.
    """
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class LensType(TimeStampedModel):
    """
    Step 1: the top-level lens category.

    Examples:
    - SINGLE VISION - DISTANCE
    - SINGLE VISION - READING
    - BIFOCAL - WITH A LINE
    - PROGRESSIVE - NO LINE
    - NON-PRESCRIPTION
    """
    code = models.CharField(max_length=50, unique=True)
    label = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    is_prescription_required = models.BooleanField(
        default=True,
        help_text="False for NON-PRESCRIPTION and READER — frontend uses this to skip the Prescription step.",
    )
    is_reader = models.BooleanField(
        default=False,
        help_text="True only for the readymade-readers Lens Type. Routes to a dedicated "
                  "Reader Strength step instead of Prescription, and skips Function/Tint/"
                  "Color/Material/Coating entirely — straight to the review/complete step. "
                  "This is a structural routing flag, not a price/tier — unlike everything "
                  "else in this app it's meant to stay a fixed code branch, not admin data.",
    )

    class IndexRecommendationCategory(models.TextChoices):
        SINGLE_VISION = "SINGLE_VISION", "Single Vision"
        BIFOCAL_PROGRESSIVE = "BIFOCAL_PROGRESSIVE", "Bifocal / Progressive"

    index_recommendation_category = models.CharField(
        max_length=30,
        choices=IndexRecommendationCategory.choices,
        blank=True,
        default="",
        help_text="Blank for lens types with no index recommendation (e.g. Non-Prescription).",
    )

    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "LensType"
        verbose_name = "Lens Type"
        verbose_name_plural = "Lens Types"
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"{self.label} ({self.code})"


class LensFunctionPath(TimeStampedModel):
    """
    Step 2 (+ 2.1): one selectable (Lens Type, Function[, Tint Type]) combination.

    Tint Type (the sun_type field) is a sub-classifier that only exists when
    function_code == SUN, and only for some Lens Types (e.g. Bifocal doesn't
    offer Sun at all). It's a priced tier in its own right — its extra_price
    stacks on top of the SUN row's own extra_price, it does not replace it.

    LIGHT_ADJUSTING was renamed to PHOTOCHROMIC — same real product ("light-
    responsive" lenses), the mind map's naming just won out.
    """
    class FunctionCode(models.TextChoices):
        CLEAR = "CLEAR", "Clear"
        BLUE_LIGHT_FILTERING = "BLUE_LIGHT_FILTERING", "Blue Light Filtering"
        PHOTOCHROMIC = "PHOTOCHROMIC", "Light-responsive / Photochromic"
        SUN = "SUN", "Sun"

    class SunType(models.TextChoices):
        SOLID = "SOLID", "Solid"
        GRADIENT = "GRADIENT", "Gradient"
        MIRRORED = "MIRRORED", "Mirrored"
        POLARIZED = "POLARIZED", "Polarized"

    lens_type = models.ForeignKey(
        LensType, on_delete=models.CASCADE, related_name="function_paths")

    function_code = models.CharField(
        max_length=50, choices=FunctionCode.choices)
    function_label = models.CharField(max_length=100)
    function_description = models.TextField(blank=True)

    sun_type = models.CharField(
        max_length=30, choices=SunType.choices, blank=True, default="",
        help_text="Tint type — only set when function_code == SUN. Field name kept as "
                  "sun_type for continuity with existing code; conceptually this is the "
                  "workflow's 'Tint Type' step.",
    )

    color_required = models.BooleanField(default=False)

    extra_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=0,
        help_text="Step 2 extra price (currently 0 for every row in the reference guide).",
    )

    notes = models.CharField(max_length=255, blank=True, default="")
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "LensFunctionPath"
        verbose_name = "Lens Function Path"
        verbose_name_plural = "Lens Function Paths"
        ordering = ["lens_type__sort_order", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["lens_type", "function_code", "sun_type"],
                name="uq_lens_function_path",
            ),
        ]
        indexes = [
            models.Index(fields=["lens_type", "is_active", "sort_order"]),
            models.Index(fields=["function_code", "is_active"]),
        ]

    def __str__(self):
        suffix = f" / {self.sun_type}" if self.sun_type else ""
        return f"{self.lens_type.code} / {self.function_code}{suffix}"


class LensIndexOption(TimeStampedModel):
    """
    Step 3 (Lens Material): one selectable index/tier option.

    Scoped to LensType, not LensFunctionPath — the reference data confirms
    the same index list and prices apply no matter which Function was
    chosen within a Lens Type (Classic/Blue-light-filtering/Photochromic/Sun
    all lead into the identical Material step). Function's own extra_price
    stacks on top of whichever index gets picked here; they're priced
    independently, not as a combined matrix.

    Reader doesn't get an interactive Material step, but still gets exactly
    one LensIndexOption row (its Lens Type just has a single active row) —
    no separate "reader index" model needed, this falls out naturally.
    """
    lens_type = models.ForeignKey(
        LensType, on_delete=models.CASCADE, related_name="index_options")

    tier = models.CharField(max_length=50)
    option_label = models.CharField(max_length=150)
    index_value = models.DecimalField(max_digits=4, decimal_places=2)
    price = models.DecimalField(max_digits=8, decimal_places=2)

    notes = models.CharField(max_length=255, blank=True, default="")
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "LensIndexOption"
        verbose_name = "Lens Index Option"
        verbose_name_plural = "Lens Index Options"
        ordering = ["lens_type__sort_order", "sort_order", "id"]
        constraints = [
            # tier joins the key (not just lens_type + index_value) so a
            # single refractive index can have more than one priced variant
            # under the same Lens Type — e.g. SVD's plain "1.61 Popular" vs
            # "1.61 Driving" (same index, different product/coating), added
            # for the new pricing sheet. They deliberately share
            # index_value so anything filtering by index (color
            # availability, the recommendation engine) treats them
            # identically — only tier/option_label/price tell them apart.
            models.UniqueConstraint(
                fields=["lens_type", "index_value", "tier"],
                name="uq_lens_index_option_type_value_tier",
            ),
        ]
        indexes = [
            models.Index(fields=["lens_type", "is_active", "sort_order"]),
        ]

    def __str__(self):
        return f"{self.lens_type.code} / {self.option_label}"

    @property
    def display_option_label(self) -> str:
        from lens_workflow.display import display_text
        return display_text(self.option_label)

    @property
    def display_notes(self) -> str:
        from lens_workflow.display import display_text
        return display_text(self.notes)


class LensColorOption(TimeStampedModel):
    """
    Step 3.1 (conditional): one selectable color, scoped to a function path
    (not to a specific index tier) — the reference data confirms a color's
    extra price never varies by index, so pricing is defined once per
    function path rather than once per index tier. This also lets two
    sibling function paths (e.g. SUN's Solid vs Polarized/Mirrored) show
    their colors together in one merged step, with no separate "pick a sun
    type first" step needed — whichever color the customer picks resolves
    which sibling (and therefore which index price table) applies next.

    Price is uniform across index tiers, but *availability* is not — e.g.
    SVD's Polarized Green/Brown are offered at 1.56/1.61 but drop off at
    1.67. available_index_values records which index_value strings (as they
    appear on LensIndexOption.index_value, e.g. "1.56") this color is
    actually offered at, so the Color step can be filtered to the
    prescription's allowed index bracket, and the following Index step can
    be narrowed to whichever index values the chosen color still supports.
    """
    class Family(models.TextChoices):
        SOLID = "solid", "Solid"
        POLARIZED = "polarized", "Polarized"
        MIRRORED = "mirrored", "Mirrored"
        PHOTOCHROMIC = "photochromic", "Photochromic"

    function_path = models.ForeignKey(
        LensFunctionPath, on_delete=models.CASCADE, related_name="color_options")

    color_name = models.CharField(max_length=100)
    extra_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=0)
    available_index_values = models.JSONField(
        default=list,
        help_text='Index values this color is offered at, e.g. ["1.56", "1.61"]. '
                  "Populated from the Color Compatibility sheet's per-row Index column.",
    )

    # ── Swatch rendering (Color step's option-list dot) ─────────────────────
    # Admin-editable so a color can be recolored/retuned without a deploy —
    # see lens_workflow/views.py _color_option_dict, which passes these
    # straight through as option.metadata for the frontend's getSwatchStyle.
    swatch_hex = models.CharField(
        max_length=7, blank=True,
        help_text="Hex color for the option-list swatch dot, e.g. '#6B4226'. "
                  "Blank falls back to a plain gray placeholder dot.",
    )
    swatch_density = models.DecimalField(
        max_digits=3, decimal_places=2, default=1,
        help_text="Swatch opacity, 0.00-1.00 — e.g. 0.50 for a '50%' tint vs "
                  "0.80 for '80%' of the same base color, so two densities of "
                  "the same hue render as visibly different dots.",
    )
    swatch_family = models.CharField(
        max_length=20, choices=Family.choices, default=Family.SOLID,
        help_text="Swatch visual treatment: flat tint, polarized banding, "
                  "mirrored shine gradient, or photochromic clear-to-tint gradient.",
    )
    base_color = models.CharField(
        max_length=40, blank=True,
        help_text="Color family name without density/type prefix, e.g. 'Gray' "
                  "for both '50% Gray' and '80% Gray' — lets the frontend group "
                  "same-hue options together if needed. Optional.",
    )

    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "LensColorOption"
        verbose_name = "Lens Color Option"
        verbose_name_plural = "Lens Color Options"
        ordering = ["function_path__sort_order", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["function_path", "color_name"],
                name="uq_lens_color_option_function_color",
            ),
        ]
        indexes = [
            models.Index(fields=["function_path", "is_active", "sort_order"]),
        ]

    def __str__(self):
        return f"{self.function_path} / {self.color_name}"


class LensCoating(TimeStampedModel):
    """
    Step 4 (Coatings): global coating options, not scoped to Lens Type.
    Multi-select with one exception.

    - Anti-scratch / Anti-glare / UV-protection: is_included=True, always
      bundled free with every lens, not a pickable option — shown on the
      Coating step as informational "already included" text.
    - Blue-light-filtering: optional add-on, freely combines with either of
      the pair below (or neither).
    - Oleophobic (Oil-Resistant) / Hydrophobic (Water-Resistant): optional
      add-ons, but mutually exclusive — Oil-Resistant is the higher tier and
      includes water resistance. Both share
      exclusive_group="OLEO_HYDRO"; the workflow API rejects submitting
      more than one coating from the same non-empty exclusive_group.

    - ShieldCoat (premium bundle of AR + UV + scratch) and the Anti-Fog Lens
      Cloth (kind="accessory": a reusable cloth, NOT a coating) are optional
      add-ons of the v2 Coatings & Add-ons step.

    Replaces the old No-AR/Standard-AR/Premium-AR tiered single-select
    model entirely — that pricing tier concept doesn't appear anywhere in
    the mind map's coating step.
    """
    class Code(models.TextChoices):
        ANTI_SCRATCH = "ANTI_SCRATCH", "Anti-scratch"
        ANTI_GLARE = "ANTI_GLARE", "Anti-glare"
        UV_PROTECTION = "UV_PROTECTION", "UV Protection"
        BLUE_LIGHT_FILTERING = "BLUE_LIGHT_FILTERING", "Blue Light Filtering"
        OLEOPHOBIC = "OLEOPHOBIC", "Oleophobic"
        HYDROPHOBIC = "HYDROPHOBIC", "Hydrophobic"
        SHIELDCOAT = "SHIELDCOAT", "ShieldCoat Protection Package"
        ANTIFOG_CLOTH = "ANTIFOG_CLOTH", "Anti-Fog Lens Cloth"

    class Kind(models.TextChoices):
        COATING = "coating", "Coating"
        ACCESSORY = "accessory", "Accessory (not a coating)"

    # Sold only by the v2 "Coatings & Add-ons" step, never by the legacy workflow.
    V2_ONLY_CODES = ("SHIELDCOAT", "ANTIFOG_CLOTH")
    # Water / Oil resistance never combine, whatever exclusive_group says in the data.
    CODE_EXCLUSIVE = ("HYDROPHOBIC", "OLEOPHOBIC")

    @classmethod
    def legacy_queryset(cls):
        """Rows the legacy (v1) flow may use: active, not v2-only (matched by code)."""
        return cls.objects.filter(is_active=True).exclude(code__in=cls.V2_ONLY_CODES)

    @classmethod
    def exclusive_conflict(cls, rows):
        """(row, earlier row) of the first mutually exclusive pair, else None."""
        seen = {}
        for r in rows:
            for k in r.exclusion_keys:
                if k in seen and seen[k].pk != r.pk:
                    return r, seen[k]
            for k in r.exclusion_keys:
                seen[k] = r
        return None

    @property
    def exclusion_keys(self):
        keys = set()
        if self.exclusive_group:
            keys.add(f"group:{self.exclusive_group}")
        if self.code in self.CODE_EXCLUSIVE:
            keys.add("code:water-oil")
        return keys

    code = models.CharField(max_length=50, unique=True, choices=Code.choices)
    label = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    is_included = models.BooleanField(
        default=False,
        help_text="Always bundled free with every lens — shown as included, not offered as a choice.",
    )
    exclusive_group = models.CharField(
        max_length=50, blank=True, default="",
        help_text="Coatings sharing a non-empty group are mutually exclusive — "
                  "at most one from the group can be selected together.",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.COATING)
    # Coatings & Add-ons step (pricing_v2) own name / text / price. Blank / null
    # = use label / description / price. The legacy fields above stay exactly
    # as legacy carts and old order breakdowns saw them.
    addon_label = models.CharField(max_length=100, blank=True, default="")
    addon_description = models.TextField(blank=True, default="")
    addon_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                                      validators=[MinValueValidator(0)],
                                      help_text="Price in the v2 Coatings & Add-ons step. Empty = use Price.")
    is_recommended = models.BooleanField(default=False)

    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        # NOTE: not "LensCoating" — that db_table name is already taken by
        # the separate legacy Lens.LensCoating model.
        db_table = "LensWorkflowCoating"
        verbose_name = "Lens Coating"
        verbose_name_plural = "Lens Coatings"
        ordering = ["sort_order", "id"]

    @property
    def v2_label(self):
        return self.addon_label or self.label

    @property
    def v2_description(self):
        return self.addon_description or self.description

    @property
    def v2_price(self):
        return self.price if self.addon_price is None else self.addon_price

    def __str__(self):
        return self.label


class LensReaderStrength(TimeStampedModel):
    """
    The only choice a readymade-Reader order makes (see LensType.is_reader).
    No Function/Tint/Color/Material/Coating step follows — strength is
    picked, then straight to review/checkout.
    """
    strength_value = models.DecimalField(
        max_digits=4, decimal_places=2, unique=True,
        help_text='e.g. 1.25 for "+1.25"',
    )
    label = models.CharField(max_length=20, help_text='Display label, e.g. "+1.25"')
    price = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "LensReaderStrength"
        verbose_name = "Lens Reader Strength"
        verbose_name_plural = "Lens Reader Strengths"
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.label


class LensIndexRecommendationRule(TimeStampedModel):
    """
    Admin mirror of the steep-meridian index table.

    The live recommendation is `views._combined_power` plus
    `views._match_recommendation_rule`. It uses the larger of |S| and
    |S+C| on the stronger eye, then the fixed brackets 1.50 / 1.60 /
    1.67 / 1.74. These rows are rewritten by the data migration and by
    `seed_shopping_flow_data` so the admin shows the same table. The
    shopping flow does not read them, and it does not read the price
    sheet's Recommended SE column.

    `direction=""` means the row applies to both signs. The brackets are
    the same either way.
    """
    class Category(models.TextChoices):
        SINGLE_VISION = "SINGLE_VISION", "Single Vision"
        BIFOCAL_PROGRESSIVE = "BIFOCAL_PROGRESSIVE", "Bifocal / Progressive"

    class Direction(models.TextChoices):
        NEARSIGHTED = "NEARSIGHTED", "Nearsighted"
        FARSIGHTED = "FARSIGHTED", "Farsighted"

    category = models.CharField(max_length=30, choices=Category.choices)
    direction = models.CharField(
        max_length=20, choices=Direction.choices, blank=True, default="",
        help_text="Blank = applies to both directions (used where no direction-specific "
                  "bracket data exists). Set when this bracket only applies to one sign.",
    )
    max_combined_power = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Upper bound in diopters for the absolute steep meridian "
                  "(larger of |S| and |S+C| on the stronger eye). "
                  "Null means no upper bound (the last/highest bracket).",
    )
    available_index_values = models.JSONField(
        help_text='Index values selectable in this bracket, e.g. ["1.56", "1.61"].',
    )
    recommended_index_value = models.CharField(max_length=10)
    sort_order = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = "LensIndexRecommendationRule"
        verbose_name = "Lens Index Recommendation Rule"
        verbose_name_plural = "Lens Index Recommendation Rules"
        ordering = ["category", "sort_order"]

    def __str__(self):
        bound = f"≤{self.max_combined_power}" if self.max_combined_power is not None else "unbounded"
        return f"{self.category} {bound} → recommend {self.recommended_index_value}"


# ── Lens price table (prescription-dependent pricing) ────────────────────────
# Mirrors the "Eyelovewear Lens Pricing" Excel file: two tiers (sheets), each
# a stack of blocks. A block is one lens product (prescription type + lens
# type + coatings + index) with a sphere x cylinder grid of prices; a power
# with no price in the grid ("N" in the Excel) means that lens does not exist
# for that prescription. Staff replace the whole table by uploading the same
# Excel layout in the admin (see lens_workflow/price_table.py).

class LensPriceBlock(TimeStampedModel):
    class Tier(models.TextChoices):
        PREMIUM = "premium", "Digital Relax Elite (Conant)"
        ECONOMIC = "economic", "Digital Relax Core (OEM)"

    tier = models.CharField(max_length=20, choices=Tier.choices, db_index=True)
    position = models.PositiveIntegerField(
        default=0, help_text="Order of this block inside its sheet.")

    recommended_se = models.CharField(max_length=60, blank=True)
    limitation_s = models.CharField(max_length=40, blank=True)
    limitation_c = models.CharField(max_length=40, blank=True)
    rationale = models.TextField(blank=True)
    note = models.CharField(
        max_length=255, blank=True,
        help_text='Extra text in column A below the first row, e.g. "Free Upgrade to 1.56".')

    prescription_type = models.CharField(max_length=100)
    lens_type = models.CharField(max_length=100)
    color = models.CharField(max_length=100, default="N")
    depth = models.CharField(max_length=50, default="N")
    coating = models.CharField(max_length=100, default="N")
    lens_index = models.DecimalField(max_digits=3, decimal_places=2)
    material = models.CharField(max_length=100, blank=True)

    # The grid's axes, in sheet order, as strings ("0.00", "-0.25", ...).
    # Only priced cells are stored as rows; every other (sphere, cylinder)
    # combination on these axes is "N" (not available).
    sphere_axis = models.JSONField(default=list)
    cylinder_axis = models.JSONField(default=list)

    class Meta:
        db_table = "LensPriceBlock"
        verbose_name = "Lens Price Block"
        verbose_name_plural = "Lens Price Table"
        ordering = ["tier", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["tier", "prescription_type", "lens_type",
                        "color", "depth", "coating", "lens_index"],
                name="uniq_lens_price_block"),
        ]
        permissions = [
            ("import_price_table", "Can export and replace the lens price table"),
        ]

    def __str__(self):
        return (f"{self.get_tier_display()}: {self.prescription_type} / {self.lens_type} / "
                f"{self.color} / {self.depth} / {self.coating} / {self.lens_index}")


class LensPriceCell(models.Model):
    block = models.ForeignKey(
        LensPriceBlock, on_delete=models.CASCADE, related_name="cells")
    sphere = models.DecimalField(max_digits=5, decimal_places=2)
    cylinder = models.DecimalField(max_digits=5, decimal_places=2)
    price = models.DecimalField(max_digits=8, decimal_places=2)

    class Meta:
        db_table = "LensPriceCell"
        constraints = [
            models.UniqueConstraint(
                fields=["block", "sphere", "cylinder"], name="uniq_lens_price_cell"),
        ]

    def __str__(self):
        return f"S {self.sphere} / C {self.cylinder}: {self.price}"


class LensPriceImport(TimeStampedModel):
    """One row per uploaded price file that replaced the table (an audit
    trail, and the uploaded file itself so an older version can be downloaded
    and uploaded again to roll back)."""
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+")
    original_filename = models.CharField(max_length=255)
    file = models.FileField(upload_to="lens_price_imports/%Y/%m/")
    summary = models.JSONField(default=dict, blank=True)
    warning_count = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "LensPriceImport"
        verbose_name = "Lens Price Import"
        verbose_name_plural = "Lens Price Imports"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.original_filename} ({self.created_at:%Y-%m-%d %H:%M})"


# ── Lens pricing v2 (price_v2.xlsx and later) ────────────────────────────────
# Versioned copy of the whole price file. Exactly one version is ACTIVE; the
# storefront and checkout read only that one. Importing creates a DRAFT;
# activating archives the previous ACTIVE (never deletes it), so rolling back
# is activating an older version again. See lens_workflow/pricing_v2/.
# The legacy LensPriceBlock / LensPriceCell tables above are left untouched
# (no longer read once a v2 version is active).

class LensLine(TimeStampedModel):
    """A product line = one sheet of the price file = one card on the
    storefront (Economic, Premium (Conant), later more)."""
    code = models.SlugField(max_length=40, unique=True)
    display_name = models.CharField(max_length=100)
    sheet_name = models.CharField(
        max_length=100, unique=True,
        help_text='Worksheet name in the price file, e.g. "Economic Lens".')
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(
        default=True, help_text="Inactive lines are imported but never shown or sold.")

    class Meta:
        db_table = "LensLine"
        ordering = ["sort_order", "id"]
        verbose_name = "Lens line (price sheet)"
        verbose_name_plural = "Lens lines (price sheets)"

    def __str__(self):
        return f"{self.display_name} ({self.code})"


class PriceTableVersion(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        ARCHIVED = "archived", "Archived"

    label = models.CharField(max_length=200)
    source_filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    overrides = models.JSONField(
        default=list, blank=True, help_text="Cell overrides applied at import (with their source).")
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    imported_by = models.CharField(max_length=150, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    activated_by = models.CharField(max_length=150, blank=True)
    report = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = "PriceTableVersion"
        ordering = ["-id"]
        verbose_name = "Price table version"
        verbose_name_plural = "Price table versions"
        constraints = [
            models.UniqueConstraint(
                fields=["status"], condition=models.Q(status="active"),
                name="one_active_price_table_version"),
        ]

    def __str__(self):
        return f"v{self.pk} {self.label} [{self.status}]"


class PriceBlock(models.Model):
    """One block of the price file, already parsed: product key, index,
    steep-meridian rows (range + limitation + label) and the price grid."""
    version = models.ForeignKey(
        PriceTableVersion, on_delete=models.CASCADE, related_name="blocks")
    line = models.ForeignKey(LensLine, on_delete=models.PROTECT, related_name="blocks")
    sheet = models.CharField(max_length=100)
    source_row = models.PositiveIntegerField(help_text="Header row of the block in the sheet.")
    position = models.PositiveIntegerField(default=0)

    rx_type = models.CharField(max_length=20)          # SV_NEAR / SV_FAR / BIFOCAL / PROGRESSIVE
    lens_type = models.CharField(max_length=20)        # CLEAR / PHOTOCHROMIC / SUN
    color_group = models.CharField(max_length=100)     # normalised colour text, e.g. "gray, brown"
    colors = models.JSONField(default=list)            # colour codes in the group
    is_generic_color = models.BooleanField(default=False)
    depths = models.JSONField(default=list)            # e.g. [30, 50]; [] = no depth
    depths_key = models.CharField(max_length=40, blank=True)
    coating = models.CharField(max_length=20)          # N / BLUE / POLARIZED / MIRRORED
    lens_index = models.DecimalField(max_digits=3, decimal_places=2)
    material = models.CharField(max_length=150, blank=True)
    rationale = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    raw = models.JSONField(default=dict, help_text="Original sheet texts of the key columns.")
    rows = models.JSONField(
        default=list, help_text="[{steep_min, steep_max, s_min, s_max, c_min, c_max, c_gt, label, upgrade_to, raw}]")
    grid = models.JSONField(default=dict, help_text='{"|S||C|": "price"} e.g. {"1.25|0.50": "24.95"}')

    class Meta:
        db_table = "PriceBlock"
        ordering = ["version", "line__sort_order", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["version", "line", "rx_type", "lens_type", "color_group",
                        "depths_key", "coating", "lens_index"],
                name="uniq_price_block_product"),
        ]
        indexes = [models.Index(fields=["version", "line", "rx_type", "lens_type", "coating"])]

    def __str__(self):
        return (f"{self.sheet}!row {self.source_row}: {self.rx_type}/{self.lens_type}/"
                f"{self.color_group}/{self.depths_key or 'N'}/{self.coating}/{self.lens_index}")


class LensPricingSettings(models.Model):
    """The one settings row. Fields left blank fall back to
    lens_workflow/pricing_v2/config.py DEFAULTS; `overrides` may override any
    other key of DEFAULTS (colour groups, labels, swatches ...)."""
    enforce_limitation = models.BooleanField(
        default=True,
        help_text="On: a price outside the block's Limitation S/C is not sold (boss Q3). "
                  "Off: any priced grid cell is sold.")
    max_cyl = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    neighbor_count = models.PositiveSmallIntegerField(null=True, blank=True)
    add_min = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    add_max = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    add_step = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    reader_min = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    reader_max = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    reader_step = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    reader_line = models.CharField(
        max_length=40, blank=True, help_text='LensLine code used for Readers (default "economic").')
    reader_coatings = models.JSONField(
        null=True, blank=True,
        help_text='Readers price buttons, e.g. [{"code": "N", "label": "Clear"}, '
                  '{"code": "BLUE", "label": "Blue Light Filtering"}].')
    gradient_ignore_dedicated_depths = models.JSONField(
        null=True, blank=True,
        help_text="Depths (e.g. [80]) at which a gradient ignores separately priced colour blocks "
                  "and uses the general Sun & Tint price. [] = gradient priced like solid.")
    overrides = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "LensPricingSettings"
        verbose_name = "Lens pricing settings"
        verbose_name_plural = "Lens pricing settings"

    def __str__(self):
        return "Lens pricing settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        # A read: never writes. With no row yet, an unsaved instance carries the
        # same field defaults the row would get (save() pins it to pk 1).
        return cls.objects.filter(pk=1).first() or cls(pk=1)
