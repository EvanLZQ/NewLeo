from django import forms
from django.contrib import admin, messages
from django.urls import reverse
from django.utils.html import format_html

from Leoptique.admin_roles import RoleFieldPermissionMixin
from .models import *
from .models import OrderStatusEvent  # not in models.__all__


# ── 表单 ─────────────────────────────────────────────────────────────────────

class OrderInfoAdminForm(forms.ModelForm):
    _skip_status_email = forms.BooleanField(
        required=False,
        label='不发邮件',
        help_text='勾选后本次保存不向客户发送状态更新邮件（时间线仍照常记录）',
    )
    # comment and payment_type are blank/null in DB for many orders but
    # ModelForm marks them required by default; override to allow empty values.
    comment = forms.CharField(required=False, widget=forms.Textarea, label='备注')
    payment_type = forms.CharField(required=False, max_length=20, label='支付方式')

    class Meta:
        model = OrderInfo
        fields = '__all__'


# ── Inlines ───────────────────────────────────────────────────────────────────

class OrderStatusEventInline(admin.TabularInline):
    """Read-only trail of status changes (written by Order/signals.py)."""
    model = OrderStatusEvent
    extra = 0
    can_delete = False
    readonly_fields = ('status', 'created_at')

    def has_add_permission(self, request, obj=None):
        return False


def _upload_link(upload):
    if upload is None or not upload.file:
        return "-"
    return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>',
                       reverse('prescription-upload-file', args=[upload.pk]),
                       upload.original_name or "Prescription file")


@admin.register(CompleteSet)
class CompleteSetAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    list_display = ('id', 'frame', 'lens_type', 'order', 'prescription',
                    'prescription_file', 'sub_total', 'created_at')
    list_select_related = ('frame', 'lens_type', 'order', 'prescription', 'prescription_upload')
    raw_id_fields = ('prescription_upload',)
    readonly_fields = ('prescription_file', 'created_by', 'lens_summary', 'lens_selection',
                       'lens_line', 'price_version', 'pricing_rx', 'price_snapshot')

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='处方上传件')
    def prescription_file(self, obj):
        return _upload_link(obj.prescription_upload)

    @admin.display(description='镜片（v2）')
    def lens_summary(self, obj):
        if not obj.lens_selection:
            return '-'
        from lens_workflow.pricing_v2.labels import selection_labels
        return selection_labels(obj.lens_selection, snapshot=obj.price_snapshot)['summary']


class CompleteSetInline(RoleFieldPermissionMixin, admin.TabularInline):
    """Pairs on this order, with the uploaded prescription file if any."""
    model = CompleteSet
    extra = 0
    can_delete = False
    fields = ('id', 'frame', 'lens_type', 'lens_summary', 'prescription', 'prescription_file', 'sub_total')
    readonly_fields = fields

    @admin.display(description='镜片（v2）')
    def lens_summary(self, obj):
        if not obj.lens_selection:
            return '-'
        from lens_workflow.pricing_v2.labels import selection_labels
        return selection_labels(obj.lens_selection, snapshot=obj.price_snapshot)['summary']
    show_change_link = True

    @admin.display(description='处方上传件')
    def prescription_file(self, obj):
        return _upload_link(obj.prescription_upload)

    def has_add_permission(self, request, obj=None):
        return False


# ── OrderInfo Admin ───────────────────────────────────────────────────────────

_AMOUNT_READONLY = (
    'sub_total', 'shipping_cost', 'customs_fee', 'discount',
    'discount_type_display', 'total_amount', 'accessory_total',
    'store_credit_used', 'store_credit_gained',
)


@admin.register(OrderInfo)
class OrderInfoAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    form = OrderInfoAdminForm
    list_display = ('order_number', 'email', 'order_status', 'payment_status',
                    'total_amount', 'shipping_company', 'tracking_number',
                    'created_at')
    list_filter = ('needs_review', 'order_status', 'payment_status', 'payment_type')
    search_fields = ('order_number', 'email', 'tracking_number', 'paypal_order_id')
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    inlines = [CompleteSetInline, OrderStatusEventInline]
    actions = ['send_review_invite_now']

    def get_queryset(self, request):
        """The order LIST hides UNPAID rows by default: they are checkout
        attempts (a customer opened the payment step, then left), not orders,
        and they used to sit among real ones looking like PROCESSING orders.
        They are one click away (filter 支付状态 = Unpaid) and always found by
        search. Direct links to a single order are not affected."""
        qs = super().get_queryset(request)
        match = getattr(request, 'resolver_match', None)
        if match is None or not match.url_name.endswith('_changelist'):
            return qs
        if request.GET.get('payment_status__exact') or request.GET.get('q'):
            return qs
        return qs.exclude(payment_status='UNPAID')

    def changelist_view(self, request, extra_context=None):
        if not request.GET.get('payment_status__exact') and not request.GET.get('q'):
            messages.info(
                request,
                '未付款（UNPAID）的结账记录已默认隐藏——它们是顾客打开付款页后离开的尝试，不是订单。'
                '需要查看请在右侧筛选「payment status → Unpaid」，或直接搜索订单号。')
        return super().changelist_view(request, extra_context)

    readonly_fields = _AMOUNT_READONLY + (
        'order_number', 'paypal_order_id', 'created_at', 'updated_at',
        'paypal_attempt_state', 'paypal_attempt_id', 'paypal_attempt_started_at',
        'paypal_checkout_version')

    @admin.display(description='PayPal 尝试状态')
    def paypal_attempt_state(self, obj):
        # none / started / attached / received / paid / cancelled (read only)
        from .payments import attempt_state, cancellation_block_reason
        if obj is None or not obj.pk:
            return '-'
        return '%s (cancel block: %s)' % (
            attempt_state(obj), cancellation_block_reason(obj) or 'none')

    fieldsets = [
        ('基本信息', {
            'fields': ('order_number', 'email', 'customer', 'payment_status',
                       'payment_type', 'address', 'comment', 'issue_order',
                       'created_at', 'updated_at'),
        }),
        ('以下字段变更将给客户发邮件', {
            'description': '修改订单状态或快递单号后系统会自动发邮件通知客户。'
                           '如不需要发邮件，请在下方勾选"不发邮件"再保存。',
            'fields': ('order_status', 'shipping_company', 'tracking_number',
                       '_skip_status_email'),
        }),
        ('支付核对', {
            'description': '已收到 PayPal 付款但订单无法正常标记为已支付（订单已取消、商品已脱离订单、'
                           '或金额变化）时会自动勾选"需人工核对"。请手动发货或在 PayPal 退款，'
                           '处理完后取消勾选。',
            'fields': ('needs_review', 'review_note', 'paypal_order_id',
                       'paypal_attempt_state', 'paypal_attempt_id',
                       'paypal_attempt_started_at', 'paypal_checkout_version'),
        }),
        ('金额（只读）', {
            'fields': ('sub_total', 'shipping_cost', 'customs_fee', 'discount',
                       'discount_type_display', 'total_amount', 'accessory_total',
                       'store_credit_used', 'store_credit_gained'),
        }),
        ('退款', {
            'classes': ('collapse',),
            'fields': ('refound_status', 'refound_amount'),
        }),
        ('店铺积分与优惠券', {
            'classes': ('collapse',),
            'fields': ('coupon_used', 'order_device'),
        }),
    ]

    @admin.display(description='折扣类型')
    def discount_type_display(self, obj):
        if obj.discount and obj.discount > 0:
            if obj.coupon_used_id:
                return f'Coupon ({obj.coupon_used.code})'
            return 'Buy 1 Get 1 Free'
        return '-'

    def has_add_permission(self, request):
        # 订单应从前台支付流程创建；superuser 保留紧急入口
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # 永不重算历史订单金额
        obj._skip_totals = True

        skip_email = form.cleaned_data.get('_skip_status_email', False)
        obj._skip_status_email = skip_email

        super().save_model(request, obj, form, change)

        # 保存后告知操作员邮件是否已发
        if change:
            changed = form.changed_data
            email_trigger = 'order_status' in changed or 'tracking_number' in changed
            if email_trigger:
                if skip_email:
                    self.message_user(
                        request,
                        '订单状态/快递信息已更新，按你的选择未发邮件给客户。',
                        messages.INFO,
                    )
                else:
                    self.message_user(
                        request,
                        '订单状态/快递信息已更新，已给客户发邮件。',
                        messages.SUCCESS,
                    )

    @admin.action(description='立即发送评价邀请（每单限一次）')
    def send_review_invite_now(self, request, queryset):
        from Review.invites import send_invite_for_order
        results = {}
        for order in queryset:
            result = send_invite_for_order(order)
            results[result] = results.get(result, 0) + 1
        labels = {'sent': '已发送', 'already': '已发送过', 'not-eligible': '未付款/未签收',
                  'failed': '发送失败（见评价邀请）', 'busy': '其他进程正在发送'}
        summary = '，'.join(f'{n} 条{labels.get(k, k)}'
                            for k, n in results.items())
        self.message_user(request, f'评价邀请：{summary}。')


@admin.register(OrderPayment)
class OrderPaymentAdmin(admin.ModelAdmin):
    """Payment ledger. Everything here comes from the gateway's own response,
    so it is view-only: editing it would only make the books disagree with
    PayPal."""
    list_display = ('transaction_id', 'order', 'payment_gateway',
                    'transaction_amount', 'currency', 'transaction_status',
                    'payer_email', 'transaction_date')
    list_filter = ('payment_gateway', 'transaction_status')
    search_fields = ('transaction_id', 'gateway_transaction_id',
                     'payer_email', 'order__order_number')
    date_hierarchy = 'transaction_date'
    ordering = ('-transaction_date',)
    raw_id_fields = ('order', 'customer')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(OrderImage)
admin.site.register(OrderUpdates)


class _ReadOnlyAdmin(admin.ModelAdmin):
    """Audit data written only by Order/oceanpayment: view, never add / edit / delete."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OceanPaymentAttempt)
class OceanPaymentAttemptAdmin(_ReadOnlyAdmin):
    list_display = ('merchant_ref', 'order', 'state', 'method', 'expected_amount', 'currency',
                    'payment_id', 'created_at', 'closed_at')
    list_filter = ('state', 'method')
    search_fields = ('merchant_ref', 'payment_id', 'order__order_number')
    # the billing snapshot holds customer PII: kept out of the admin
    exclude = ('billing_snapshot',)
    actions = ['release_unpaid']

    def has_release_permission(self, request):
        return request.user.is_superuser

    @admin.action(description='Release unpaid card attempts (only after checking Oceanpayment)',
                  permissions=['release'])
    def release_unpaid(self, request, queryset):
        """Manual release (automatic release is off by default): only evidence-free, unpaid
        attempts; the order becomes payable / cancellable again."""
        from Order.oceanpayment import service
        done = sum(1 for pk in queryset.values_list('pk', flat=True)
                   if service.manual_release(pk, request.user.get_username()))
        self.message_user(request, 'Released %d of %d attempt(s); the rest have a payment id, '
                                   'payment evidence or are not open.' % (done, queryset.count()))


@admin.register(OceanPaymentEvent)
class OceanPaymentEventAdmin(_ReadOnlyAdmin):
    list_display = ('id', 'source', 'notice_type', 'verified', 'payment_status', 'payment_id',
                    'outcome', 'created_at')
    list_filter = ('source', 'verified', 'notice_type')
    search_fields = ('payment_id', 'attempt__merchant_ref')
