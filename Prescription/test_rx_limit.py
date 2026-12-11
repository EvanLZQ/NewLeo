"""At most 9 saved prescriptions per customer (Dec 2026 review)."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from Prescription.limits import MAX_SAVED_PRESCRIPTIONS
from Prescription.models import PrescriptionInfo

User = get_user_model()
RX = dict(sphere_r="-2.00", sphere_l="-2.25", cylinder_r="-0.50", cylinder_l="0",
          axis_r="90", pd_r="31.5", pd_l="31.5")


def _client():
    c = APIClient()
    c.defaults["HTTP_X_FORWARDED_PROTO"] = "https"
    return c


class PrescriptionLimitTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='rx@example.com', email='rx@example.com', password='pw-Test-2026')
        self.other = User.objects.create_user(username='o@example.com', email='o@example.com', password='pw-Test-2026')
        self.c = _client()
        self.c.force_login(self.user)

    def _fill(self, user, n):
        for i in range(n):
            PrescriptionInfo.objects.create(customer=user, nickname=f"rx{i}")

    def test_limit_is_nine(self):
        self.assertEqual(MAX_SAVED_PRESCRIPTIONS, 9)

    def test_ninth_ok_tenth_rejected(self):
        self._fill(self.user, 8)
        self.assertEqual(self.c.post('/api/prescriptions/', RX, format='json').status_code, 201)
        res = self.c.post('/api/prescriptions/', RX, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'prescription_limit_reached')
        self.assertIn('9', res.json()['error'])
        self.assertEqual(PrescriptionInfo.objects.filter(customer=self.user).count(), 9)

    def test_account_endpoint_also_capped(self):
        self._fill(self.user, 9)
        res = self.c.post('/api/user/add_prescription', RX, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'prescription_limit_reached')

    def test_other_customers_not_counted(self):
        self._fill(self.other, 9)
        self.assertEqual(self.c.post('/api/prescriptions/', RX, format='json').status_code, 201)

    def test_delete_frees_a_slot(self):
        self._fill(self.user, 9)
        rx = PrescriptionInfo.objects.filter(customer=self.user).first()
        self.assertEqual(self.c.delete(f'/api/prescriptions/{rx.id}').status_code, 204)
        self.assertEqual(self.c.post('/api/prescriptions/', RX, format='json').status_code, 201)

    def test_cannot_delete_someone_elses(self):
        self._fill(self.other, 1)
        rx = PrescriptionInfo.objects.get(customer=self.other)
        self.assertEqual(self.c.delete(f'/api/prescriptions/{rx.id}').status_code, 404)
        self.assertTrue(PrescriptionInfo.objects.filter(id=rx.id).exists())

    def test_delete_requires_login(self):
        self._fill(self.user, 1)
        rx = PrescriptionInfo.objects.get(customer=self.user)
        self.assertEqual(_client().delete(f'/api/prescriptions/{rx.id}').status_code, 404)

    def test_invalid_payload_still_validation_error_not_limit(self):
        self._fill(self.user, 9)
        res = self.c.post('/api/prescriptions/', {'pd_r': 'abc'}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_guest_capped_per_browser(self):
        g = _client()
        g.cookies['elw_guest'] = 'A' * 43
        for _ in range(9):
            self.assertEqual(g.post('/api/prescriptions/', RX, format='json').status_code, 201)
        self.assertEqual(g.post('/api/prescriptions/', RX, format='json').status_code, 400)
        g2 = _client()
        g2.cookies['elw_guest'] = 'B' * 43
        self.assertEqual(g2.post('/api/prescriptions/', RX, format='json').status_code, 201)

    def test_guest_claim_respects_cap(self):
        g = _client()
        g.cookies['elw_guest'] = 'C' * 43
        for _ in range(5):
            g.post('/api/prescriptions/', RX, format='json')
        self._fill(self.user, 6)
        g.force_login(self.user)
        res = g.get('/api/prescriptions/')
        self.assertEqual(len(res.json()), 9)
        self.assertEqual(PrescriptionInfo.objects.filter(customer=self.user).count(), 9)
        # the 2 that did not fit are still the browser's, not lost
        self.assertEqual(PrescriptionInfo.objects.filter(customer__isnull=True).count(), 2)
