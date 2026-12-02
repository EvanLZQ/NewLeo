import logging

from django.apps import AppConfig
from django.utils.functional import lazy
from django.utils.translation import get_language

logger = logging.getLogger(__name__)


def _make_bilingual(zh: str, en: str):
    """Return a lazy string: zh when language starts with 'zh', else en."""
    def _eval():
        lang = get_language() or ''
        return zh if lang.startswith('zh') else en

    _lazy_str = lazy(_eval, str)
    return _lazy_str()


class AdminI18nConfig(AppConfig):
    name = 'Leoptique'
    label = 'leoptique_i18n'
    verbose_name = 'Admin I18n'

    def ready(self):
        self._patch_models()
        self._restrict_oauth_to_superuser()

    # ──────────────────────────────────────────────────────────────────
    # 1. Model verbose_name / field verbose_name / help_text / choices
    # ──────────────────────────────────────────────────────────────────
    def _patch_models(self):
        from django.apps import apps as django_apps
        from django.conf import settings as django_settings
        from . import admin_zh

        def _warn_or_raise(msg, exc):
            if getattr(django_settings, 'DEBUG', False):
                raise exc
            logger.warning('admin_zh: %s', msg)

        # 1a. Model Meta verbose_name / verbose_name_plural
        for model_key, (vn_zh, vnp_zh) in admin_zh.MODELS.items():
            try:
                app_label, model_name = model_key.split('.')
                model = django_apps.get_model(app_label, model_name)
                meta = model._meta
                meta.verbose_name = _make_bilingual(vn_zh, str(meta.verbose_name))
                meta.verbose_name_plural = _make_bilingual(vnp_zh, str(meta.verbose_name_plural))
            except LookupError as exc:
                _warn_or_raise(f'cannot resolve model {model_key}: {exc}', exc)

        # 1b. Field verbose_name
        for field_key, vn_zh in admin_zh.FIELDS.items():
            try:
                app_label, model_name, field_name = _split_field_key(field_key)
                field = django_apps.get_model(app_label, model_name)._meta.get_field(field_name)
                if hasattr(field, 'verbose_name'):
                    field.verbose_name = _make_bilingual(vn_zh, str(field.verbose_name))
            except (LookupError, Exception) as exc:
                _warn_or_raise(f'cannot resolve field {field_key}: {exc}', exc)

        # 1c. help_text
        for field_key, help_zh in admin_zh.HELP.items():
            try:
                app_label, model_name, field_name = _split_field_key(field_key)
                field = django_apps.get_model(app_label, model_name)._meta.get_field(field_name)
                en_help = str(field.help_text) if field.help_text else ''
                field.help_text = _make_bilingual(help_zh, en_help)
            except (LookupError, Exception) as exc:
                _warn_or_raise(f'cannot resolve help field {field_key}: {exc}', exc)

        # 1d. choices labels (patch field.choices in-place, clear cached_property)
        for field_key, choices_map in admin_zh.CHOICES.items():
            try:
                app_label, model_name, field_name = _split_field_key(field_key)
                field = django_apps.get_model(app_label, model_name)._meta.get_field(field_name)
                field.choices = [
                    (v, _make_bilingual(choices_map[str(v)], str(d))
                     if str(v) in choices_map else d)
                    for v, d in field.choices
                ]
                # Clear cached_property so get_FOO_display re-evaluates flatchoices
                field.__dict__.pop('flatchoices', None)
            except (LookupError, Exception) as exc:
                _warn_or_raise(f'cannot resolve choices field {field_key}: {exc}', exc)

    # ──────────────────────────────────────────────────────────────────
    # 2. OAuth/social-auth models → superuser-only (D)
    # ──────────────────────────────────────────────────────────────────
    def _restrict_oauth_to_superuser(self):
        from django.contrib import admin

        OAUTH_APPS = {'oauth2_provider', 'social_django', 'drf_social_oauth2'}

        def _superuser_module(self, request):
            return request.user.is_superuser

        def _superuser_view(self, request, obj=None):
            return request.user.is_superuser

        def _superuser_add(self, request):
            return request.user.is_superuser

        def _superuser_change(self, request, obj=None):
            return request.user.is_superuser

        def _superuser_delete(self, request, obj=None):
            return request.user.is_superuser

        for model, model_admin in list(admin.site._registry.items()):
            if model._meta.app_label not in OAUTH_APPS:
                continue
            original_cls = model_admin.__class__
            restricted_cls = type(
                f'Restricted{original_cls.__name__}',
                (original_cls,),
                {
                    'has_module_permission': _superuser_module,
                    'has_view_permission':   _superuser_view,
                    'has_add_permission':    _superuser_add,
                    'has_change_permission': _superuser_change,
                    'has_delete_permission': _superuser_delete,
                },
            )
            admin.site.unregister(model)
            admin.site.register(model, restricted_cls)


def _split_field_key(key: str) -> tuple:
    """'Order.OrderInfo.order_status' → ('Order', 'OrderInfo', 'order_status')"""
    app_label, rest = key.split('.', 1)
    model_name, field_name = rest.rsplit('.', 1)
    return app_label, model_name, field_name
