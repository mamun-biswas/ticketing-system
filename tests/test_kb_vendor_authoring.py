"""Vendor users in the knowledge base (owner request, Dec 2026; migration knowledge_base 0004).

Vendor users keep reading published "All signed-in users" articles and voting, and may now:
1. write articles (saved as drafts), 2. edit their OWN drafts (not in review/published, not other people's),
3. link published articles they can see to tickets of their vendor (and unlink only the links they made).
They never publish, even if a custom role grants `publish_kbarticle`.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog
from apps.knowledge_base import services as kb
from apps.knowledge_base.models import KBArticle, KBCategory, KBTicketLink
from apps.notifications.models import Notification
from apps.tickets import services as tickets
from apps.tickets.models import Category
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = KBArticle.Status
A = KBArticle.Audience


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class VendorKBBase(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.va = make_user("va", "Vendor User", vendor=self.acme)
        self.va2 = make_user("va2", "Vendor User", vendor=self.acme)
        self.vo = make_user("vo", "Vendor User", vendor=self.other)
        self.tm = make_user("tm", "Ticket Manager")
        self.sup = make_user("sup", "Support Staff")
        self.cat = KBCategory.objects.create(name="Test KB category")
        tcat = Category.objects.filter(parent__isnull=True).first()
        self.ticket = tickets.create_ticket(actor=self.va, requester=self.va, title="Meter sync fails", description="Details",
                                            category=tcat)
        self.other_ticket = tickets.create_ticket(actor=self.vo, requester=self.vo, title="Other vendor issue",
                                                  description="Details", category=tcat)
        self.public = self.article(self.tm, "Reset a meter reader", audience=A.EVERYONE, status=S.PUBLISHED)
        self.staff_only = self.article(self.tm, "Internal runbook", audience=A.STAFF, status=S.PUBLISHED)

    def article(self, author, title, audience=A.EVERYONE, status=S.DRAFT):
        art = kb.create_article(actor=author, title=title, article_type=KBArticle.ArticleType.HOWTO, category=self.cat,
                                summary="Short summary", body="## Steps\n1. Do it", audience=audience)
        if status != S.DRAFT:
            KBArticle.objects.filter(pk=art.pk).update(status=status)
            art.refresh_from_db()
        return art

    def login(self, user):
        self.client.force_login(user)

    def form_data(self, **extra):
        data = {"title": "Vendor fix for sync", "article_type": "howto", "category": self.cat.pk, "summary": "How to fix",
                "body": "## Steps\n1. Restart the agent", "tags": "sync, meter", "audience": "everyone", "review_by": ""}
        data.update(extra)
        return data


class PermissionTests(VendorKBBase):
    def test_role_grants(self):
        codes = set(Group.objects.get(name="Vendor User").permissions.filter(content_type__app_label="knowledge_base")
                    .values_list("codename", flat=True))
        self.assertEqual(codes, {"view_kbarticle", "add_kbvote", "add_kbarticle", "link_article"})
        self.assertFalse(codes & {"change_kbarticle", "publish_kbarticle", "view_internal_article",
                                  "view_unpublished_article", "view_kbcategory", "add_kbcategory", "view_kbarticlerevision"})

    def test_sidebar_shows_write_article(self):
        self.login(self.va)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("kb:article_create"), html)
        self.assertNotIn(reverse("kb:category_list"), html)


class AddArticleTests(VendorKBBase):
    def test_vendor_creates_draft(self):
        self.login(self.va)
        self.assertEqual(self.client.get(reverse("kb:article_create")).status_code, 200)
        r = self.client.post(reverse("kb:article_create"), self.form_data())
        art = KBArticle.objects.get(title="Vendor fix for sync")
        self.assertRedirects(r, reverse("kb:article_detail", args=[art.pk]))
        self.assertEqual((art.status, art.author, art.version), (S.DRAFT, self.va, 1))
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.CREATE, object_id=str(art.pk)).exists())
        self.assertIn(art, kb.visible_articles(self.va))
        self.assertNotIn(art, kb.visible_articles(self.va2))  # drafts stay private to the author
        self.assertNotIn(art, kb.visible_articles(self.vo))

    def test_create_from_own_vendor_ticket_only(self):
        self.login(self.va)
        r = self.client.get(reverse("kb:article_create") + f"?ticket={self.ticket.pk}")
        self.assertEqual(r.context["form"].initial.get("title"), "Meter sync fails")
        r = self.client.get(reverse("kb:article_create") + f"?ticket={self.other_ticket.pk}")
        self.assertNotEqual(r.context["form"].initial.get("title"), "Other vendor issue")
        self.client.post(reverse("kb:article_create") + f"?ticket={self.other_ticket.pk}", self.form_data(title="X"))
        self.assertIsNone(KBArticle.objects.get(title="X").source_ticket)

    def test_my_articles_scope(self):
        mine = self.article(self.va, "My vendor draft")
        self.login(self.va)
        r = self.client.get(reverse("kb:article_list"), {"scope": "mine"})
        self.assertEqual([a.pk for a in r.context["articles"]], [mine.pk])


class EditOwnDraftTests(VendorKBBase):
    def setUp(self):
        super().setUp()
        self.draft = self.article(self.va, "Vendor draft")

    def test_edit_own_draft(self):
        self.login(self.va)
        url = reverse("kb:article_edit", args=[self.draft.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, self.form_data(title="Vendor draft v2", change_note="Clarified"))
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.title, self.draft.version), ("Vendor draft v2", 2))
        self.assertEqual(self.client.get(reverse("kb:article_history", args=[self.draft.pk])).status_code, 200)

    def test_cannot_edit_after_submitting_or_publishing(self):
        self.assertTrue(kb.can_edit(self.va, self.draft))
        kb.change_status(article=self.draft, actor=self.va, new_status=S.REVIEW)
        self.assertFalse(kb.can_edit(self.va, self.draft))
        self.login(self.va)
        self.assertEqual(self.client.get(reverse("kb:article_edit", args=[self.draft.pk])).status_code, 403)
        with self.assertRaises(PermissionDenied):
            kb.update_article(article=self.draft, actor=self.va, title="Hack", article_type="howto", category=self.cat,
                              summary="s", body="b", tags="", audience=A.EVERYONE, review_by=None)
        # sent back with a note -> editable again
        kb.change_status(article=self.draft, actor=self.tm, new_status=S.DRAFT, note="Add a screenshot step")
        self.assertTrue(kb.can_edit(self.va, self.draft))
        kb.change_status(article=self.draft, actor=self.tm, new_status=S.PUBLISHED)
        self.assertFalse(kb.can_edit(self.va, self.draft))

    def test_cannot_edit_other_peoples_articles(self):
        colleague = self.article(self.va2, "Colleague draft")
        staff_draft = self.article(self.sup, "Staff draft")
        self.login(self.va)
        for art in (colleague, staff_draft):
            self.assertEqual(self.client.get(reverse("kb:article_edit", args=[art.pk])).status_code, 404)  # invisible
        self.assertEqual(self.client.get(reverse("kb:article_edit", args=[self.public.pk])).status_code, 403)
        self.assertFalse(kb.can_edit(self.va, self.public))

    def test_even_change_permission_does_not_open_other_articles(self):
        self.va.user_permissions.add(Permission.objects.get(codename="change_kbarticle"),
                                     Permission.objects.get(codename="publish_kbarticle"))
        va = User.objects.get(pk=self.va.pk)  # fresh permission cache
        self.assertFalse(kb.can_edit(va, self.public))
        self.assertEqual(kb.allowed_transitions(va, self.draft), [(S.REVIEW, "Submit for review")])
        with self.assertRaises(PermissionDenied):
            kb.change_status(article=self.draft, actor=va, new_status=S.PUBLISHED)

    def test_submit_for_review_notifies_publishers(self):
        self.login(self.va)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("kb:article_status", args=[self.draft.pk]), {"status": "review"})
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, S.REVIEW)
        self.assertTrue(Notification.objects.filter(recipient=self.tm, title="Article waiting for review").exists())
        self.assertFalse(Notification.objects.filter(recipient=self.va2).exists())
        with self.captureOnCommitCallbacks(execute=True):
            kb.change_status(article=self.draft, actor=self.tm, new_status=S.PUBLISHED)
        self.assertTrue(Notification.objects.filter(recipient=self.va, title="Your article was published").exists())

    def test_detail_offers_submit_not_publish(self):
        self.login(self.va)
        r = self.client.get(reverse("kb:article_detail", args=[self.draft.pk]))
        self.assertEqual([k for k, _ in r.context["status_form"].fields["status"].choices], [S.REVIEW])
        self.assertTrue(r.context["can_edit"])


class LinkTests(VendorKBBase):
    def link_url(self, ticket):
        return reverse("kb:ticket_link_article", args=[ticket.pk])

    def test_link_public_article_to_own_vendor_ticket(self):
        self.login(self.va)
        r = self.client.post(self.link_url(self.ticket), {"article": self.public.pk})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[self.ticket.pk]), fetch_redirect_response=False)
        link = KBTicketLink.objects.get(article=self.public, ticket=self.ticket)
        self.assertEqual(link.linked_by, self.va)
        self.assertTrue(AuditLog.objects.filter(object_id=str(self.public.pk), changes__linked_ticket__1=self.ticket.number).exists())

    def test_cannot_link_to_other_vendor_ticket(self):
        self.login(self.va)
        self.assertEqual(self.client.post(self.link_url(self.other_ticket), {"article": self.public.pk}).status_code, 404)
        self.assertFalse(KBTicketLink.objects.exists())

    def test_cannot_link_staff_only_or_unpublished(self):
        draft = self.article(self.va, "My draft")
        self.login(self.va)
        for art in (self.staff_only, draft):
            self.client.post(self.link_url(self.ticket), {"article": art.pk})
        self.assertFalse(KBTicketLink.objects.exists())
        with self.assertRaises(ValidationError):
            kb.link_ticket(article=self.staff_only, ticket=self.ticket, actor=self.va)  # service checks visibility too

    def test_panel_choices_and_unlink_buttons(self):
        kb.link_ticket(article=self.public, ticket=self.ticket, actor=self.tm)
        mine = self.article(self.tm, "Second public", status=S.PUBLISHED)
        self.login(self.va)
        self.client.post(self.link_url(self.ticket), {"article": mine.pk})
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        html = r.content.decode()
        self.assertIn(reverse("kb:ticket_unlink_article", args=[self.ticket.pk, mine.pk]), html)
        self.assertNotIn(reverse("kb:ticket_unlink_article", args=[self.ticket.pk, self.public.pk]), html)
        self.assertNotIn("Internal runbook", html)  # staff-only article never offered
        self.assertNotIn('id="linkArticleSelect"', html)  # every visible article is linked: nothing left to offer...
        self.assertIn(reverse("kb:ticket_unlink_article", args=[self.ticket.pk, mine.pk]), html)  # ...but unlink stays
        self.article(self.tm, "Third public", status=S.PUBLISHED)
        html = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).content.decode()
        self.assertIn('id="linkArticleSelect"', html)
        self.assertIn("Third public", html)

    def test_vendor_unlinks_only_own_links(self):
        kb.link_ticket(article=self.public, ticket=self.ticket, actor=self.tm)
        mine = self.article(self.tm, "Second public", status=S.PUBLISHED)
        kb.link_ticket(article=mine, ticket=self.ticket, actor=self.va)
        self.login(self.va)
        self.client.post(reverse("kb:ticket_unlink_article", args=[self.ticket.pk, self.public.pk]))
        self.assertTrue(KBTicketLink.objects.filter(article=self.public).exists())
        self.client.post(reverse("kb:ticket_unlink_article", args=[self.ticket.pk, mine.pk]))
        self.assertFalse(KBTicketLink.objects.filter(article=mine).exists())
        # staff can still remove any link, including the vendor's
        kb.link_ticket(article=mine, ticket=self.ticket, actor=self.va)
        kb.unlink_ticket(article=mine, ticket=self.ticket, actor=self.tm)
        self.assertFalse(KBTicketLink.objects.filter(article=mine).exists())

    def test_staff_rules_unchanged(self):
        self.assertTrue(kb.can_edit(self.tm, self.public))
        sup_draft = self.article(self.sup, "Sup draft")
        kb.change_status(article=sup_draft, actor=self.sup, new_status=S.REVIEW)
        self.assertTrue(kb.can_edit(self.sup, sup_draft))  # internal authors keep editing while in review
        kb.link_ticket(article=self.staff_only, ticket=self.ticket, actor=self.tm)
        self.assertTrue(kb.can_unlink(self.sup, KBTicketLink.objects.get(article=self.staff_only)))
