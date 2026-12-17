from django.test import TestCase, override_settings

from Product.availability import frame_block_reason
from Product.models import ProductInfo, ProductInstance
from Product.serializer import ProductInstanceSerializer


def make_frame(sku, online=True, stock=10, price='20.00'):
    product = ProductInfo.objects.create(
        model_number=sku, price=price, letter_size='M', string_size='52-18-145',
        frame_weight=20, frame_width=140, lens_width=52, bridge=18, temple_length=145,
        lens_height=40, upper_wearable_width=130, lower_wearable_width=125,
        nose_pad='Standard', frame_style='Full-Rim')
    return ProductInstance.objects.create(
        product=product, sku=sku, price=price, online=online, stock=stock,
        color_base_name='black', color_display_name='Black')


class FrameBlockReasonTests(TestCase):
    def test_sellable(self):
        self.assertIsNone(frame_block_reason(make_frame('AV-OK')))

    def test_offline(self):
        self.assertEqual(frame_block_reason(make_frame('AV-OFF', online=False)), 'offline')

    def test_zero_stock(self):
        self.assertEqual(frame_block_reason(make_frame('AV-ZERO', stock=0)), 'out_of_stock')

    def test_offline_wins_over_zero_stock(self):
        self.assertEqual(frame_block_reason(make_frame('AV-BOTH', online=False, stock=0)), 'offline')

    @override_settings(FRAME_STOCK_ENFORCED=False)
    def test_stock_switch_keeps_online_rule(self):
        self.assertIsNone(frame_block_reason(make_frame('AV-NS', stock=0)))
        self.assertEqual(frame_block_reason(make_frame('AV-NS2', online=False, stock=0)), 'offline')

    def test_serializer_exposes_unavailable_reason(self):
        self.assertIsNone(ProductInstanceSerializer(make_frame('AV-S1')).data['unavailable_reason'])
        self.assertEqual(ProductInstanceSerializer(make_frame('AV-S2', stock=0)).data['unavailable_reason'], 'out_of_stock')
        self.assertEqual(ProductInstanceSerializer(make_frame('AV-S3', online=False)).data['unavailable_reason'], 'offline')


class StockEnforcedByDefaultTests(TestCase):
    """Owner decision: a zero-stock frame is blocked unless someone switches
    the rule off on purpose. Nothing may need to be configured to get that."""

    def test_settings_default_is_enforced_when_the_env_var_is_unset(self):
        import os
        import subprocess
        import sys
        env = {k: v for k, v in os.environ.items() if k != 'FRAME_STOCK_ENFORCED'}
        env['DJANGO_SETTINGS_MODULE'] = 'Leoptique.settings'
        out = subprocess.run(
            [sys.executable, '-c',
             'from django.conf import settings; print(settings.FRAME_STOCK_ENFORCED)'],
            env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), 'True')

    def test_zero_stock_frame_is_blocked_when_the_setting_is_absent(self):
        from django.conf import settings
        with override_settings():
            if hasattr(settings, 'FRAME_STOCK_ENFORCED'):
                del settings.FRAME_STOCK_ENFORCED
            self.assertEqual(
                frame_block_reason(make_frame('AV-DEF0', stock=0)), 'out_of_stock')
