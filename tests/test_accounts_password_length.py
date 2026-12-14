"""Minimum password length 8 instead of 10 (owner change, Dec 2026).

One setting (`settings.PASSWORD_MIN_LENGTH`) drives the validator and the help text, so the new-user form, the
password change page and the administrator's password reset all follow the same rule. The other validators
(common, numeric, similar to the user) are unchanged.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import password_validators_help_texts, validate_password
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Department

User = get_user_model()
PW = "Str0ng-Test-Pass!"


class PasswordLengthTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", email="adm@example.test", password=PW)
        self.admin.groups.add(Group.objects.get(name="System Administrator"))
        self.dept = Department.objects.create(name="Example Unit", code="EXU")
        self.client.force_login(self.admin)

    def new_user(self, username, password):
        return self.client.post(reverse("accounts:user_create"), {
            "username": username, "first_name": "Nila", "last_name": "Example", "email": f"{username}@example.test",
            "department": self.dept.pk, "is_active": "on", "password1": password, "password2": password})

    def test_setting_and_validator(self):
        self.assertEqual(settings.PASSWORD_MIN_LENGTH, 8)
        validate_password("Qz7#mRkw")  # 8 characters: accepted
        with self.assertRaisesMessage(ValidationError, "at least 8 characters"):
            validate_password("Qz7#mRk")  # 7 characters
        self.assertTrue(any("8 characters" in t for t in password_validators_help_texts()))

    def test_new_user_with_8_characters(self):
        r = self.new_user("nila", "Qz7#mRkw")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(User.objects.get(username="nila").check_password("Qz7#mRkw"))

    def test_new_user_with_7_characters_is_refused(self):
        r = self.new_user("nila", "Qz7#mRk")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "at least 8 characters")
        self.assertFalse(User.objects.filter(username="nila").exists())

    def test_other_rules_still_apply(self):
        for weak in ("12345678", "password"):  # entirely numeric / too common
            self.assertEqual(self.new_user("nila", weak).status_code, 200)
        self.assertFalse(User.objects.filter(username="nila").exists())

    def test_help_text_on_the_form(self):
        r = self.client.get(reverse("accounts:user_create"))
        self.assertContains(r, "At least 8 characters, not too common, not entirely numeric.")
        self.assertContains(r, 'minlength="8"')
        self.assertNotContains(r, "At least 10 characters")

    def test_admin_password_reset_and_own_change_use_8(self):
        target = User.objects.create_user("tara", email="tara@example.test", password=PW)
        r = self.client.post(reverse("accounts:user_password_reset", args=[target.pk]),
                             {"new_password1": "Wv3$pLxa", "new_password2": "Wv3$pLxa"})
        self.assertEqual(r.status_code, 302)
        target.refresh_from_db()
        self.assertTrue(target.check_password("Wv3$pLxa"))
        r = self.client.post(reverse("accounts:password_change"),
                             {"old_password": PW, "new_password1": "Hb5&tYqe", "new_password2": "Hb5&tYqe"})
        self.assertEqual(r.status_code, 302)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password("Hb5&tYqe"))
