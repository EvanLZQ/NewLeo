from django.conf import settings
from django.contrib import admin
from django.utils import timezone

from .models import BlogInfo


class BlogInfoAdmin(admin.ModelAdmin):
    list_display = ('title', 'category', 'slug', 'is_published', 'published_at', 'created_at', 'updated_at')
    list_filter = ('category', 'is_published')
    search_fields = ('title', 'category', 'slug')
    ordering = ('-created_at',)
    readonly_fields = ('created_at', 'updated_at')
    # JS-only convenience — auto-fills the slug field from the title as the
    # editor types. The model's save() (see models.py) is the real
    # safety net: it fills in a slug even if this never ran (JS disabled,
    # field cleared by hand, API write, ...).
    prepopulated_fields = {'slug': ('title',)}
    change_form_template = "admin/Blog/change_form.html"
    actions = ['publish_posts', 'unpublish_posts']

    def publish_posts(self, request, queryset):
        now = timezone.now()
        # Only set published_at where it hasn't been set yet (preserves
        # the original debut date on republish).
        queryset.filter(published_at__isnull=True).update(published_at=now)
        count = queryset.update(is_published=True)
        self.message_user(request, f"Published {count} post(s).")
    publish_posts.short_description = "Publish selected posts"

    def unpublish_posts(self, request, queryset):
        count = queryset.update(is_published=False)
        self.message_user(request, f"Unpublished {count} post(s).")
    unpublish_posts.short_description = "Unpublish selected posts"

    def _add_preview_context(self, extra_context):
        extra_context = dict(extra_context or {})
        extra_context['frontend_base_url'] = settings.FRONTEND_BASE_URL
        return extra_context

    def add_view(self, request, form_url='', extra_context=None):
        return super().add_view(request, form_url, self._add_preview_context(extra_context))

    def change_view(self, request, object_id, form_url='', extra_context=None):
        return super().change_view(
            request, object_id, form_url, self._add_preview_context(extra_context))


admin.site.register(BlogInfo, BlogInfoAdmin)
