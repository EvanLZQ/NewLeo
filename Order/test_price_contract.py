"""#C17 contract: the backend charges the SKU price plus the lens. The only
promotion it ever applies is BOGO, so the storefront must show nothing else."""
from decimal import Decimal

from django.test import TestCase

from Order.models import CompleteSet
from Order.service.order_service import OrderService
from Product.models import ProductPromotion
from Product.test_availability import make_frame


class OnlyBogoIsAppliedTests(TestCase):
    def test_active_price_off_and_percentage_off_do_not_change_the_charge(self):
        frame = make_frame('PC-1', price='20.00')
        cs = CompleteSet.objects.create(frame=frame)
        base = OrderService.calculate_complete_set_sub_total(cs)
        self.assertEqual(base, Decimal('20.00'))
        for slug, kind in (('pc-off', 'Price-Off'), ('pc-pct', 'Percentage-Off')):
            promo = ProductPromotion.objects.create(
                slug=slug, name=slug, code=slug.upper(), promo_type=kind, is_active=True)
            promo.productInstance.add(frame)
        cs.refresh_from_db()
        self.assertEqual(OrderService.calculate_complete_set_sub_total(cs), base)
        cs.save()
        self.assertEqual(cs.sub_total, Decimal('20.00'))

    def test_sku_price_not_model_price_is_charged(self):
        frame = make_frame('PC-2', price='20.00')
        type(frame).objects.filter(pk=frame.pk).update(price='24.00')
        cs = CompleteSet.objects.create(frame=type(frame).objects.get(pk=frame.pk))
        self.assertEqual(cs.sub_total, Decimal('24.00'))
