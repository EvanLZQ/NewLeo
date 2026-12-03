"""
Admin security tests for CustomerInfo:
- Password hash must not appear in change/changelist/history pages for non-superusers
- Security fields (is_staff, groups, user_permissions, etc.) hidden for non-superusers
- POST tampering of excluded fields has no effect (DB comparison)
- CS whitelist fields remain editable and POST succeeds
- Warehouse 403; superuser sees full fields (preserved behaviour)
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

User = get_user_model()

CUSTOMER_PASSWORD = 'CustPass-Sec-2026!'


def _make_customer(email='customer@sec.test', password=CUSTOMER_PASSWORD):
    u = User.objects.create_user(username=email, password=password)
    u.refresh_from_db()
    return u


def _make_staff(email, group, password='StaffPass-Sec-2026!'):
    u = User.objects.create_user(username=email, password=password, is_staff=True)
    u.refresh_from_db()
    u.groups.add(group)
    return User.objects.get(pk=u.pk)


def _make_superuser(email='su@sec.test', password='SuPass-Sec-2026!'):
    u = User.objects.create_superuser(username=email, password=password)
    u.refresh_from_db()
    return u


class CustomerAdminSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)
        cls.boss_group = Group.objects.get(name='老板')
        cls.cs_group = Group.objects.get(name='客服')
        cls.wh_group = Group.objects.get(name='仓库')

    def setUp(self):
        self.customer = _make_customer()
        self.customer_hash = self.customer.password
        self.boss = _make_staff('boss@sec.test', self.boss_group)
        self.cs = _make_staff('cs@sec.test', self.cs_group)
        self.wh = _make_staff('wh@sec.test', self.wh_group)
        self.su = _make_superuser()
        self.change_url = reverse(
            'admin:Customer_customerinfo_change', args=[self.customer.pk])
        self.changelist_url = reverse('admin:Customer_customerinfo_changelist')
        self.history_url = reverse(
            'admin:Customer_customerinfo_history', args=[self.customer.pk])

    # ── Hash not exposed on change page ──────────────────────────────────────

    def test_boss_change_page_hides_password_hash(self):
        self.client.force_login(self.boss)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertNotIn('pbkdf2_sha256', content,
                         'pbkdf2_sha256 must not appear in boss change page')
        self.assertNotIn(self.customer_hash, content,
                         'Raw password hash must not appear in boss change page')

    def test_cs_change_page_hides_password_hash(self):
        self.client.force_login(self.cs)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertNotIn('pbkdf2_sha256', content,
                         'pbkdf2_sha256 must not appear in CS change page')
        self.assertNotIn(self.customer_hash, content,
                         'Raw password hash must not appear in CS change page')

    def test_boss_change_page_hides_security_field_controls(self):
        """is_staff / groups / user_permissions must not appear as inputs OR readonly divs."""
        self.client.force_login(self.boss)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertNotIn('name="is_staff"', content)
        self.assertNotIn('name="groups"', content)
        self.assertNotIn('name="user_permissions"', content)

    # ── Business fields still accessible ────────────────────────────────────

    def test_boss_change_page_shows_business_fields(self):
        self.client.force_login(self.boss)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('name="first_name"', content)
        self.assertIn('name="phone"', content)
        self.assertIn('name="in_blacklist"', content)

    def test_cs_change_page_shows_whitelist_fields(self):
        """CS must still see the whitelist fields as editable inputs."""
        self.client.force_login(self.cs)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('name="first_name"', content)
        self.assertIn('name="phone"', content)
        self.assertIn('name="in_blacklist"', content)

    # ── Superuser: preserved behaviour ───────────────────────────────────────

    def test_superuser_change_page_sees_password_field(self):
        """Superuser must still see the password hash (current behaviour, unchanged)."""
        self.client.force_login(self.su)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('pbkdf2_sha256', content,
                      'Superuser must still be able to see/edit the password field')

    # ── Role-based access ────────────────────────────────────────────────────

    def test_warehouse_change_page_forbidden(self):
        """仓库 has no customer view permission → 403."""
        self.client.force_login(self.wh)
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 403)

    def test_non_superuser_cannot_access_superuser_account(self):
        """Boss and CS must get 403 on a superuser account's change page."""
        su_url = reverse('admin:Customer_customerinfo_change', args=[self.su.pk])
        for user in [self.boss, self.cs]:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(su_url)
                self.assertEqual(resp.status_code, 403)

    # ── Changelist / history ─────────────────────────────────────────────────

    def test_changelist_no_password_hash(self):
        for user in [self.boss, self.cs]:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(self.changelist_url)
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn('pbkdf2_sha256', resp.content.decode())

    def test_history_no_password_hash(self):
        for user in [self.boss, self.cs]:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                resp = self.client.get(self.history_url)
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn('pbkdf2_sha256', resp.content.decode())

    # ── POST: CS whitelist save succeeds ─────────────────────────────────────

    def test_cs_post_whitelist_fields_succeeds(self):
        """CS can save whitelist fields; non-whitelist fields (username, level) unchanged."""
        self.client.force_login(self.cs)
        original_username = self.customer.username
        original_level = self.customer.level
        resp = self.client.post(self.change_url, {
            '_save': '1',
            'first_name': 'CSChanged',
            'last_name': 'TestLast',
            'phone': '5559876543',
            # in_blacklist absent → False (checkbox)
        })
        self.assertEqual(resp.status_code, 302,
                         'CS POST of whitelist fields must redirect (success)')
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.first_name, 'CSChanged')
        self.assertEqual(self.customer.phone, '5559876543')
        self.assertEqual(self.customer.username, original_username,
                         'username must not be changed by CS POST')
        self.assertEqual(self.customer.level, original_level,
                         'level must not be changed by CS POST')

    # ── POST: excluded fields cannot be tampered ─────────────────────────────

    def test_boss_post_cannot_tamper_password(self):
        """Boss POSTing a password value must not change the stored hash."""
        self.client.force_login(self.boss)
        original_hash = self.customer.password
        # We deliberately do not provide all required fields; even if the form
        # is invalid and nothing is saved, the password must remain unchanged.
        self.client.post(self.change_url, {
            '_save': '1',
            'username': self.customer.username,
            'password': 'TAMPERED_BY_BOSS',
        })
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.password, original_hash,
                         'Password hash must not change after boss POST with tampered password')

    def test_cs_post_cannot_tamper_password(self):
        """CS POSTing a password value must not change the stored hash."""
        self.client.force_login(self.cs)
        original_hash = self.customer.password
        self.client.post(self.change_url, {
            '_save': '1',
            'first_name': self.customer.first_name,
            'last_name': self.customer.last_name or '',
            'phone': self.customer.phone or '',
            'password': 'TAMPERED_BY_CS',
        })
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.password, original_hash,
                         'Password hash must not change after CS POST with tampered password')

    def test_cs_post_cannot_escalate_privileges(self):
        """CS POSTing is_staff / is_superuser must have no effect."""
        self.client.force_login(self.cs)
        original_is_staff = self.customer.is_staff
        self.client.post(self.change_url, {
            '_save': '1',
            'first_name': self.customer.first_name,
            'last_name': self.customer.last_name or '',
            'phone': self.customer.phone or '',
            'is_staff': 'on',
            'is_superuser': 'on',
        })
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.is_staff, original_is_staff,
                         'is_staff must not change via CS POST')
        self.assertFalse(self.customer.is_superuser,
                         'is_superuser must not change via CS POST')
