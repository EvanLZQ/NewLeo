from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from Leoptique.admin_roles import RoleFieldPermissionMixin
from Product.models import ProductReview

from .models import ReviewInvite, ReviewInviteOptOut

STATUS_COLORS = {
    ProductReview.STATUS_PENDING: ('#8a5a00', '#fff4d6'),
    ProductReview.STATUS_APPROVED: ('#16703a', '#e3f6ea'),
    ProductReview.STATUS_REJECTED: ('#a3221f', '#fde8e7'),
}


class ProductReviewAdminForm(forms.ModelForm):
    class Meta:
        model = ProductReview
        fields = '__all__'
        widgets = {'rejection_reason': forms.Textarea(attrs={'rows': 3})}

    def clean(self):
        data = super().clean()
        if data.get('status') == ProductReview.STATUS_REJECTED and not (data.get('rejection_reason') or '').strip():
            self.add_error('rejection_reason', 'Tell the customer why the review was rejected.')
        return data


class RejectForm(forms.Form):
    rejection_reason = forms.CharField(
        label='Reason (shown to the customer)', min_length=5, max_length=1000,
        widget=forms.Textarea(attrs={'rows': 4, 'cols': 80}),
        help_text='E.g. "Please describe the frame itself — reviews about shipping go to our support team."')


def _moderate(request, queryset, new_status, reason=''):
    now = timezone.now()
    n = 0
    for review in queryset:
        review.status = new_status
        review.rejection_reason = reason if new_status == ProductReview.STATUS_REJECTED else ''
        review.moderated_by = request.user
        review.moderated_at = now
        review.save(update_fields=['status', 'rejection_reason', 'moderated_by', 'moderated_at', 'updated_at'])
        n += 1
    return n


@admin.register(ProductReview)
class ProductReviewAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    PRICE_FIELDS = ()
    form = ProductReviewAdminForm
    list_display = ('title', 'product_link', 'stars', 'author', 'verified', 'status_badge',
                    'created_at', 'moderated_by')
    list_display_links = ('title',)
    list_filter = ('status', 'rating', 'verified_buyer', 'created_at',
                   ('product', admin.RelatedOnlyFieldListFilter))
    search_fields = ('title', 'content', 'display_name', 'reviewer_email', 'customer__username',
                     'product__model_number', 'product__name', 'order__order_number')
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_select_related = ('product', 'moderated_by', 'customer')
    list_per_page = 50
    actions = ['approve_reviews', 'reject_reviews']
    autocomplete_fields = ()
    raw_id_fields = ('product',)
    readonly_fields = ('verified_buyer', 'customer', 'reviewer_email', 'order_link', 'order_item',
                       'submitted_at', 'created_at', 'updated_at', 'moderated_by', 'moderated_at', 'slug')
    fieldsets = (
        ('Moderation', {'fields': ('status', 'rejection_reason', 'moderated_by', 'moderated_at')}),
        ('Review', {'fields': ('product', 'rating', 'title', 'content', 'display_name')}),
        ('Buyer', {'fields': ('verified_buyer', 'customer', 'reviewer_email', 'order_link', 'order_item',
                              'submitted_at', 'created_at', 'updated_at', 'slug')}),
    )

    @admin.display(description='Product', ordering='product__model_number')
    def product_link(self, obj):
        p = obj.product
        label = f'{p.name} ({p.model_number})' if p.name else p.model_number
        return format_html('<a href="{}">{}</a>', reverse('admin:Product_productinfo_change', args=[p.pk]), label)

    @admin.display(description='Rating', ordering='rating')
    def stars(self, obj):
        return format_html('<span style="color:#A82168;letter-spacing:1px" title="{} / 5">{}</span>',
                           obj.rating, '★' * obj.rating + '☆' * (5 - obj.rating))

    @admin.display(description='Author', ordering='display_name')
    def author(self, obj):
        return obj.display_name or (obj.customer.username if obj.customer_id else obj.reviewer_email or '—')

    @admin.display(description='Verified', boolean=True, ordering='verified_buyer')
    def verified(self, obj):
        return obj.verified_buyer

    @admin.display(description='Status', ordering='status')
    def status_badge(self, obj):
        fg, bg = STATUS_COLORS.get(obj.status, ('#333', '#eee'))
        return format_html('<span style="padding:2px 10px;border-radius:999px;font-weight:600;'
                           'font-size:12px;color:{};background:{}">{}</span>', fg, bg, obj.get_status_display())

    @admin.display(description='Order')
    def order_link(self, obj):
        if not obj.order_id:
            return '—'
        return format_html('<a href="{}">{}</a>', reverse('admin:Order_orderinfo_change', args=[obj.order_id]),
                           obj.order.order_number)

    def save_model(self, request, obj, form, change):
        if 'status' in form.changed_data or not change:
            obj.moderated_by = request.user
            obj.moderated_at = timezone.now()
        if obj.status != ProductReview.STATUS_REJECTED:
            obj.rejection_reason = ''
        super().save_model(request, obj, form, change)

    @admin.action(description='Approve selected reviews (publish)')
    def approve_reviews(self, request, queryset):
        n = _moderate(request, queryset, ProductReview.STATUS_APPROVED)
        self.message_user(request, f'{n} review(s) approved and published.', messages.SUCCESS)

    @admin.action(description='Reject selected reviews (with reason)…')
    def reject_reviews(self, request, queryset):
        if 'apply' in request.POST:
            form = RejectForm(request.POST)
            if form.is_valid():
                n = _moderate(request, queryset, ProductReview.STATUS_REJECTED,
                              form.cleaned_data['rejection_reason'].strip())
                self.message_user(request, f'{n} review(s) rejected. The customer sees the reason in their account.',
                                  messages.WARNING)
                return None
        else:
            form = RejectForm()
        context = {
            **self.admin_site.each_context(request),
            'title': 'Reject reviews',
            'opts': self.model._meta,
            'reviews': queryset.select_related('product'),
            'form': form,
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
            'action': 'reject_reviews',
        }
        return TemplateResponse(request, 'admin/review/reject_reviews.html', context)


@admin.register(ReviewInvite)
class ReviewInviteAdmin(admin.ModelAdmin):
    list_display = ('order', 'email', 'status', 'skip_reason', 'delivered_at', 'sent_at', 'used_at', 'attempts')
    list_filter = ('status', 'skip_reason', 'sent_at')
    search_fields = ('order__order_number', 'email')
    date_hierarchy = 'created_at'
    raw_id_fields = ('order',)
    readonly_fields = ('order', 'email', 'status', 'skip_reason', 'delivered_at', 'attempts', 'last_error',
                       'sent_at', 'used_at', 'created_at', 'updated_at')

    def has_add_permission(self, request):
        return False


@admin.register(ReviewInviteOptOut)
class ReviewInviteOptOutAdmin(admin.ModelAdmin):
    list_display = ('email', 'created_at')
    search_fields = ('email',)
