"""New ticket "Requester": search as you type when there are many people (technical audit QUERY-004, Dec 2026).

Up to REQUESTER_CHOICES_INLINE_MAX people the whole list is in the page (unchanged). Above it the page holds only
"Myself" and the chosen person, and the searchable list loads matches from `tickets:requester_search`. The form
still accepts exactly the same people. Invented data only.
"""
import re

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kw):
    kw.setdefault("email", f"{username}@example.test")
    user = User.objects.create_user(username, password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Acme Software", status="active")
        cls.manager = make_user("mira", "Ticket Manager", first_name="Mira", last_name="Example")
        cls.requester = make_user("rafi", "Requester", first_name="Rafi", last_name="Example")
        cls.people = [make_user(f"person{i:02d}", "Requester", first_name=f"Person{i:02d}", last_name="Sample",
                                email=f"p{i:02d}@dept{i % 3}.example.test") for i in range(30)]
        cls.inactive = make_user("gone", "Requester", first_name="Gone", is_active=False)
        cls.vuser = make_user("vik", "Vendor User", vendor=cls.vendor, first_name="Vik")
        cls.super = make_user("root", is_superuser=True, is_staff=True, first_name="Root")
        cls.cat = Category.objects.create(name="Example category")

    def page(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("tickets:ticket_create")).content.decode()

    @staticmethod
    def requester_select(html):
        return re.search(r'<select name="requester".*?</select>', html, re.S).group(0)

    def search(self, user, q):
        self.client.force_login(user)
        return self.client.get(reverse("tickets:requester_search"), {"q": q})


class InlineListTests(Base):
    def test_small_organisation_keeps_the_full_list(self):
        select = self.requester_select(self.page(self.manager))
        self.assertNotIn("data-search-url", select)
        self.assertEqual(select.count("<option"), 1 + 32)  # Myself + 30 people + manager + requester


@override_settings(REQUESTER_CHOICES_INLINE_MAX=10)
class SearchModeTests(Base):
    def test_page_holds_only_myself_and_has_the_search_address(self):
        select = self.requester_select(self.page(self.manager))
        self.assertIn(f'data-search-url="{reverse("tickets:requester_search")}"', select)
        self.assertEqual(re.findall(r"<option[^>]*>([^<]*)", select), ["— Myself —"])

    def test_chosen_person_is_kept_when_the_form_is_shown_again(self):
        self.client.force_login(self.manager)
        r = self.client.post(reverse("tickets:ticket_create"), {"title": "", "description": "Example.",
                                                               "category": self.cat.pk, "requester": self.people[7].pk})
        select = self.requester_select(r.content.decode())
        self.assertIn(f'value="{self.people[7].pk}" selected', select)
        self.assertEqual(select.count("<option"), 2)

    def test_form_accepts_the_same_people_as_before(self):
        self.client.force_login(self.manager)
        data = {"title": "Example printer", "description": "Example.", "category": self.cat.pk, "priority": "medium"}
        r = self.client.post(reverse("tickets:ticket_create"), dict(data, requester=self.people[21].pk))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Ticket.objects.get(title="Example printer").requester, self.people[21])
        for refused in (self.inactive, self.vuser):
            with self.subTest(refused=refused.username):
                r = self.client.post(reverse("tickets:ticket_create"), dict(data, title="Refused", requester=refused.pk))
                self.assertEqual(r.status_code, 200)
                self.assertFalse(Ticket.objects.filter(title="Refused").exists())

    def test_search_matches_every_word_in_name_username_or_email(self):
        data = self.search(self.manager, "person0").json()
        self.assertEqual(len(data["results"]), 10)
        self.assertFalse(data["more"])
        self.assertEqual(data["results"][0], {"id": self.people[0].pk, "text": "Person00 Sample (person00)"})
        by_email = {r["id"] for r in self.search(self.manager, "dept1").json()["results"]}
        self.assertEqual(by_email, {p.pk for i, p in enumerate(self.people) if i % 3 == 1})
        both = self.search(self.manager, "sample person12").json()["results"]
        self.assertEqual([r["id"] for r in both], [self.people[12].pk])

    def test_twenty_at_a_time(self):
        data = self.search(self.manager, "sample").json()
        self.assertEqual(len(data["results"]), 20)
        self.assertTrue(data["more"])

    def test_search_leaves_out_people_the_form_would_refuse(self):
        ids = {r["id"] for r in self.search(self.manager, "e").json()["results"]} | \
            {r["id"] for r in self.search(self.manager, "gone").json()["results"]} | \
            {r["id"] for r in self.search(self.manager, "vik").json()["results"]} | \
            {r["id"] for r in self.search(self.manager, "root").json()["results"]}
        self.assertFalse(ids & {self.inactive.pk, self.vuser.pk, self.super.pk})

    def test_who_may_search(self):
        self.assertEqual(self.search(self.requester, "sample").status_code, 403)
        self.assertEqual(self.search(self.vuser, "sample").status_code, 403)
        role = Group.objects.create(name="Vendor custom example")  # even with the permission
        role.permissions.add(Permission.objects.get(codename="create_ticket_for_others"))
        self.vuser.groups.add(role)
        self.assertEqual(self.search(User.objects.get(pk=self.vuser.pk), "sample").status_code, 403)
        self.client.logout()
        r = self.client.get(reverse("tickets:requester_search"), {"q": "sample"})
        self.assertEqual(r.status_code, 302)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(reverse("tickets:requester_search"), {"q": "x"}).status_code, 405)
        response = self.search(self.manager, "sample")
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_search_queries_do_not_grow(self):
        self.client.force_login(self.manager)
        url = reverse("tickets:requester_search")
        counts = []
        for q in ("sample", "person1", "dept2 sample"):
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(url, {"q": q})
            counts.append(len(ctx))
        self.assertEqual(len(set(counts)), 1)
        self.assertLessEqual(counts[0], 5)  # session, user, 2 x permissions, the search

    def test_page_is_smaller(self):
        with self.settings(REQUESTER_CHOICES_INLINE_MAX=1000):
            inline = len(self.page(self.manager))
        self.assertLess(len(self.page(self.manager)), inline - 30 * 40)

    def test_page_script_supports_search_mode(self):
        from pathlib import Path
        from django.conf import settings
        js = Path(settings.BASE_DIR, "static", "js", "searchable-select.js").read_text(encoding="utf-8")
        for needle in ("data-search-url", "encodeURIComponent(term)", "mine !== seq", "Type at least 2 characters",
                       "if (list.hidden || !typed) { showValue(); }"):  # typed text survives new results
            self.assertIn(needle, js)


class VendorRequesterTests(Base):
    """SEC-005: vendor users never see the organisation's people on New ticket, whatever their role holds."""

    def vendor_with_permission(self):
        role = Group.objects.create(name="Vendor custom example")
        role.permissions.add(*Group.objects.get(name="Vendor User").permissions.all(),
                             Permission.objects.get(codename="create_ticket_for_others"))
        self.vuser.groups.add(role)
        return User.objects.get(pk=self.vuser.pk)

    def test_no_requester_field_or_names_for_vendor_users(self):
        vuser = self.vendor_with_permission()
        self.assertTrue(vuser.has_perm("tickets.create_ticket_for_others"))
        html = self.page(vuser)
        self.assertIn('name="title"', html)  # the page itself is available (vendor users raise tickets)
        self.assertNotIn('name="requester"', html)
        for person in (self.manager, self.requester, self.people[0]):
            self.assertNotIn(f"({person.username})", html)

    def test_posted_requester_is_ignored_as_before(self):
        vuser = self.vendor_with_permission()
        self.client.force_login(vuser)
        r = self.client.post(reverse("tickets:ticket_create"), {"title": "Example from vendor", "description": "Example.",
                                                               "category": self.cat.pk, "requester": self.people[3].pk})
        self.assertEqual(r.status_code, 302)
        ticket = Ticket.objects.get(title="Example from vendor")
        self.assertEqual((ticket.requester, ticket.status), (vuser, Ticket.Status.APPROVAL))

    def test_internal_staff_unchanged(self):
        self.assertIn('name="requester"', self.page(self.manager))
        self.assertNotIn('name="requester"', self.page(self.requester))  # no permission, as before

    def test_role_form_says_no_effect_for_vendor_users(self):
        from apps.accounts.roles import VENDOR_PERMISSION_NOTES
        self.assertEqual(VENDOR_PERMISSION_NOTES[("tickets", "create_ticket_for_others")][0], "no-effect")
        admin = make_user("ada", "System Administrator")
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("accounts:role_create")),
                            "No effect for vendor users: tickets they raise are always their own.")
