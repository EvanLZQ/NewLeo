from django.apps import AppConfig


class OrderConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "Order"
    verbose_name = "订单"

    def ready(self):
        import Order.signals  # noqa: F401 — registers pre_save / post_save handlers
        import Order.checks  # noqa: F401 — registers the PayPal deploy checks
