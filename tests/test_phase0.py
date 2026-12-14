from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class ScaffoldTests(TestCase):
    def test_all_project_apps_installed(self):
        for label in ["accounts", "dashboard", "tickets", "vendors", "sla", "incidents",
                      "knowledge_base", "notifications", "reports", "audit_logs"]:
            self.assertTrue(apps.is_installed(f"apps.{label}"), label)

    def test_custom_user_model(self):
        self.assertEqual(settings.AUTH_USER_MODEL, "accounts.User")
        self.assertEqual(get_user_model()._meta.label, "accounts.User")

    def test_secret_key_not_default_insecure(self):
        self.assertFalse(settings.SECRET_KEY.startswith("django-insecure"))

    def test_health_endpoint_is_public_and_minimal(self):
        r = self.client.get(reverse("dashboard:health"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok"})


class AuthFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("tester", password="Str0ng-Test-Pass!")

    def test_anonymous_redirected_to_login(self):
        r = self.client.get(reverse("dashboard:home"))
        self.assertRedirects(r, f"{reverse('accounts:login')}?next={reverse('dashboard:home')}")

    def test_login_page_renders(self):
        self.assertContains(self.client.get(reverse("accounts:login")), "Sign in")

    def test_login_success_shows_dashboard(self):
        r = self.client.post(reverse("accounts:login"), {"username": "tester", "password": "Str0ng-Test-Pass!"})
        self.assertRedirects(r, reverse("dashboard:home"))
        page = self.client.get(reverse("dashboard:home"))
        self.assertContains(page, "Dashboard")
        self.assertNotContains(page, "Development roadmap")  # Phase 10: shown to administrators only

    def test_login_failure_shows_error(self):
        r = self.client.post(reverse("accounts:login"), {"username": "tester", "password": "wrong"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Invalid username or password")

    def test_logout_requires_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("accounts:logout")).status_code, 405)
        r = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(r, reverse("accounts:login"))
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 302)
