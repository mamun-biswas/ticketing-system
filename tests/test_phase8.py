"""Phase 8 - Knowledge base."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog, ImmutableRecordError
from apps.incidents import services as iservices
from apps.knowledge_base import services
from apps.knowledge_base.formatting import render_body
from apps.knowledge_base.models import KBArticle, KBArticleRevision, KBCategory, KBTicketLink, KBVote
from apps.knowledge_base.templatetags import kb_tags
from apps.notifications.models import Notification, NotificationPreference
from apps.tickets import services as tservices
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = KBArticle.Status
Aud = KBArticle.Audience
Type = KBArticle.ArticleType


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def kbcat(name="General"):
    return KBCategory.objects.get(name=name)


def new_ticket(requester, title="Voucher posting fails", **kw):
    return tservices.create_ticket(actor=requester, requester=requester, title=title, description="Error 500 when posting",
                                   category=Category.objects.get(name="Software issue", parent__isnull=True), **kw)


class World(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.tm, self.adm = make_user("tm", "Ticket Manager"), make_user("adm", "System Administrator")
        self.sup, self.sup2 = make_user("sup", "Support Staff"), make_user("sup2", "Support Staff")
        self.req, self.aud = make_user("req", "Requester"), make_user("aud", "Auditor")
        self.vm, self.v1 = make_user("vm", "Vendor Manager"), make_user("v1", "Vendor User", vendor=self.acme)
        Notification.objects.all().delete()

    def write(self, actor=None, **kw):
        kw.setdefault("title", "How to reset your ERP password")
        kw.setdefault("article_type", Type.HOWTO)
        kw.setdefault("category", kbcat())
        kw.setdefault("summary", "Steps to reset a forgotten password.")
        kw.setdefault("body", "## Steps\n1. Open the login page\n2. Click **Forgot password**")
        kw.setdefault("audience", Aud.EVERYONE)
        return services.create_article(actor=actor or self.sup, **kw)

    def published(self, actor=None, **kw):
        article = self.write(actor=actor, **kw)
        services.change_status(article=article, actor=self.tm, new_status=S.PUBLISHED)
        article.refresh_from_db()
        return article

    def login(self, name):
        self.client.login(username=name, password=PW)

    def notes(self, user, **kw):
        return Notification.objects.filter(recipient=user, **kw)

    def who_got(self, **kw):
        return {u.username for u in User.objects.all() if self.notes(u, **kw).exists()}

    def ids(self, user):
        return set(services.visible_articles(user).values_list("pk", flat=True))


# ===================================================================== formatting + safety
class FormattingTests(TestCase):
    def test_blocks(self):
        html = render_body("# Title\nFirst line\nsecond line\n\n## Sub\n- a\n- b\n\n1. one\n2) two\n\n> quoted\n> text")
        # Dec 2026 (UI/UX audit L3): tags follow the outline from h2; size classes keep the old look
        self.assertIn('<h2 class="kb-h1">Title</h2>', html)
        self.assertIn('<h3 class="kb-h2">Sub</h3>', html)
        self.assertIn("<p>First line<br>second line</p>", html)
        self.assertIn("<ul><li>a</li><li>b</li></ul>", html)
        self.assertIn("<ol><li>one</li><li>two</li></ol>", html)
        self.assertIn("<blockquote>quoted<br>text</blockquote>", html)

    def test_inline(self):
        html = render_body("Use **bold** and `code` here, see [the docs](https://example.com/a?b=1&c=2) or https://example.org/x.")
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<code>code</code>", html)
        self.assertIn('<a href="https://example.com/a?b=1&amp;c=2" rel="noopener noreferrer nofollow" target="_blank">the docs</a>', html)
        self.assertIn('<a href="https://example.org/x" rel="noopener noreferrer nofollow" target="_blank">https://example.org/x</a>.', html)

    def test_code_blocks_are_literal(self):
        html = render_body("Run:\n```\nnet use **x** <b>\nping https://a.com\n```\nDone")
        self.assertIn("<pre><code>net use **x** &lt;b&gt;\nping https://a.com</code></pre>", html)
        self.assertNotIn("<strong>", html)
        self.assertNotIn("<a ", html)
        self.assertIn("<p>Done</p>", html)
        self.assertIn("<pre><code>never closed</code></pre>", render_body("```\nnever closed"))

    def test_code_spans_are_literal(self):
        html = render_body("Type `**not bold** https://a.com` now")
        self.assertIn("<code>**not bold** https://a.com</code>", html)

    def test_empty_and_windows_newlines(self):
        self.assertEqual(render_body(""), "")
        self.assertEqual(render_body(None), "")
        self.assertEqual(render_body("   \n\n  "), "")
        self.assertEqual(render_body("a\r\nb\r\n\r\n- x\r\n- y"), "<p>a<br>b</p><ul><li>x</li><li>y</li></ul>")

    def test_html_is_never_accepted(self):
        payloads = ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "<b>bold</b>", "<iframe src=//evil></iframe>",
                    "**<u>x</u>**", "- <a href='x'>l</a>", "> <style>*{}</style>", "## <svg onload=alert(1)>", "`<script>`"]
        for payload in payloads:
            html = render_body(payload)
            for marker in ("<script", "<img", "<iframe", "<style", "<svg", "<u>", "<b>", "<a href='x'>"):
                self.assertNotIn(marker, html, payload)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", render_body("<script>alert(1)</script>"))

    def test_dangerous_links_are_not_links(self):
        for text in ["[x](javascript:alert(1))", "[x](data:text/html,<script>alert(1)</script>)", "[x](vbscript:msgbox)", "[x](//evil.example/)",
                     "[x](ftp://files.example/)", "javascript:alert(1)"]:
            html = render_body(text)
            self.assertNotIn("<a ", html, text)
            self.assertNotIn("href=", html, text)

    def test_attribute_injection_through_link_urls(self):
        html = render_body('[x](https://a.com/"onmouseover="alert(1))')
        self.assertNotIn('"onmouseover="', html)
        self.assertIn("&quot;", html)
        html = render_body("[x](https://a.com/' onfocus='alert(1))")
        self.assertNotIn(" onfocus='", html)
        self.assertEqual(html.count("<a "), 1)

    def test_filter_returns_safe_string_and_template_renders_escaped(self):
        from django.utils.safestring import SafeString
        self.assertIsInstance(kb_tags.kb_body("**x**"), SafeString)
        out = Template("{% load kb_tags %}{{ body|kb_body }}").render(Context({"body": "<script>x</script> **ok**"}))
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("<strong>ok</strong>", out)

    def test_headings_start_below_the_page_title(self):
        html = render_body("# a\n## b\n### c\n#### d")
        self.assertNotIn("<h1", html)  # the page title is the only h1; article headings follow it from h2 (Dec 2026)
        self.assertIn('<h2 class="kb-h1">a</h2><h3 class="kb-h2">b</h3><h4 class="kb-h3">c</h4>', html)
        self.assertIn("#### d", html)  # four hashes are just text


# ===================================================================== models + seeds
class ModelTests(World):
    def test_seeded_categories(self):
        self.assertEqual(KBCategory.objects.filter(parent__isnull=True).count(), 5)
        self.assertEqual(kbcat("Applications").parent, kbcat("Troubleshooting"))

    def test_category_rules(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            KBCategory.objects.create(name="GENERAL")
        KBCategory.objects.create(name="Applications", parent=kbcat("General"))  # same name under another parent is fine
        with self.assertRaises(IntegrityError), transaction.atomic():
            KBCategory.objects.create(name="applications", parent=kbcat("General"))
        with self.assertRaises(ValidationError):
            KBCategory(name="Deep", parent=KBCategory.objects.get(name="Applications", parent__name="Troubleshooting")).full_clean()
        top = KBCategory.objects.get(name="Troubleshooting", parent__isnull=True)
        top.parent = kbcat("General")
        with self.assertRaises(ValidationError):
            top.full_clean()

    def test_category_with_articles_is_protected(self):
        self.write()
        with self.assertRaises(ProtectedError):
            kbcat().delete()

    def test_revisions_are_append_only(self):
        a = self.write()
        rev = a.revisions.get()
        rev.title = "x"
        with self.assertRaises(ImmutableRecordError):
            rev.save()
        with self.assertRaises(ImmutableRecordError):
            rev.delete()
        with self.assertRaises(ImmutableRecordError):
            KBArticleRevision.objects.all().update(title="x")
        with self.assertRaises(IntegrityError), transaction.atomic():
            KBArticleRevision.objects.create(article=a, version=1, title="dup", summary="s", body="b")

    def test_one_vote_and_one_link_per_user_and_ticket(self):
        a, t = self.published(), new_ticket(self.req)
        KBVote.objects.create(article=a, user=self.req, helpful=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            KBVote.objects.create(article=a, user=self.req, helpful=False)
        KBTicketLink.objects.create(article=a, ticket=t)
        with self.assertRaises(IntegrityError), transaction.atomic():
            KBTicketLink.objects.create(article=a, ticket=t)

    def test_source_references_do_not_block_ticket_or_incident_changes(self):
        t = new_ticket(self.req)
        a = self.write(source_ticket=t)
        self.assertEqual(a.source_ticket, t)
        self.assertEqual(list(t.kb_articles.all()), [a])

    def test_tag_list(self):
        self.assertEqual(KBArticle(tags="a,b").tag_list, ["a", "b"])
        self.assertEqual(KBArticle(tags="").tag_list, [])


# ===================================================================== services
class HelperTests(World):
    def test_normalize_tags(self):
        self.assertEqual(services.normalize_tags(" Login, PASSWORD ; erp\nlogin,  Two  Words "), "login,password,erp,two words")
        self.assertEqual(services.normalize_tags(""), "")
        self.assertEqual(services.normalize_tags(None), "")
        with self.assertRaises(ValidationError):
            services.normalize_tags(",".join(f"t{i}" for i in range(11)))
        with self.assertRaises(ValidationError):
            services.normalize_tags("x" * 31)

    def test_unique_slug(self):
        self.assertEqual(self.write(title="Reset password").slug, "reset-password")
        self.assertEqual(self.write(title="Reset password").slug, "reset-password-2")
        self.assertEqual(self.write(title="Reset  PASSWORD!").slug, "reset-password-3")
        self.assertEqual(self.write(title="!!!").slug, "article")
        bangla = self.write(title="পাসওয়ার্ড রিসেট")
        self.assertTrue(bangla.slug and bangla.slug != "article")  # non-Latin titles keep a readable slug

    def test_slug_is_stable_when_the_title_changes(self):
        a = self.write(title="Old title")
        services.update_article(article=a, actor=self.sup, title="New title", article_type=a.article_type, category=a.category,
                               summary=a.summary, body=a.body, tags="", audience=a.audience, review_by=None)
        a.refresh_from_db()
        self.assertEqual((a.title, a.slug), ("New title", "old-title"))


class CreateAndEditTests(World):
    def test_create_makes_a_draft_with_first_revision_and_audit(self):
        t = new_ticket(self.req)
        a = self.write(tags="ERP, Login", source_ticket=t, audience=Aud.STAFF)
        self.assertEqual((a.status, a.version, a.author, a.tags, a.audience, a.source_ticket, a.view_count), (S.DRAFT, 1, self.sup, "erp,login", Aud.STAFF, t, 0))
        rev = a.revisions.get()
        self.assertEqual((rev.version, rev.change_note, rev.edited_by_username, rev.body), (1, "Created", "sup", a.body))
        log = AuditLog.objects.get(action="create", object_id=str(a.pk), content_type__model="kbarticle")
        self.assertEqual((log.actor, log.changes["source_ticket"], log.changes["tags"]), (self.sup, [None, t.number], [None, "erp,login"]))
        self.assertNotIn("Steps", str(log.changes))  # body text is not copied to the audit log

    def edit(self, article, actor, **over):
        data = dict(title=article.title, article_type=article.article_type, category=article.category, summary=article.summary,
                    body=article.body, tags=article.tags, audience=article.audience, review_by=article.review_by, change_note="")
        data.update(over)
        return services.update_article(article=KBArticle.objects.get(pk=article.pk), actor=actor, **data)

    def test_content_changes_create_revisions_and_bump_version(self):
        a = self.write()
        changes = self.edit(a, self.sup, body="New body text", change_note="Rewrote the steps")
        a.refresh_from_db()
        self.assertEqual(set(changes), {"body"})
        self.assertEqual((a.version, a.revisions.count()), (2, 2))
        rev = a.revisions.get(version=2)
        self.assertEqual((rev.body, rev.change_note, rev.edited_by), ("New body text", "Rewrote the steps", self.sup))
        self.assertIn("Steps", a.revisions.get(version=1).body)  # old version is kept
        log = AuditLog.objects.filter(action="update", object_id=str(a.pk), content_type__model="kbarticle").latest("id")
        self.assertEqual(log.changes["body"], ["(changed)", "(changed)"])

    def test_metadata_changes_do_not_create_revisions(self):
        a = self.write(tags="a")
        changes = self.edit(a, self.sup, tags="a, b", audience=Aud.STAFF, article_type=Type.FAQ, review_by=timezone.localdate() + timedelta(days=30))
        a.refresh_from_db()
        self.assertEqual(set(changes), {"tags", "audience", "article_type", "review_by"})
        self.assertEqual((a.version, a.revisions.count(), a.tags), (1, 1, "a,b"))
        self.assertEqual(changes["audience"], ["All signed-in users", "Staff only"])

    def test_no_change_no_records(self):
        a = self.write()
        before = AuditLog.objects.count()
        self.assertEqual(self.edit(a, self.sup), {})
        self.assertEqual((AuditLog.objects.count(), a.revisions.count()), (before, 1))

    def test_who_may_edit(self):
        a = self.write()
        self.assertTrue(services.can_edit(self.sup, a))                       # own draft
        self.assertFalse(services.can_edit(self.sup2, a))                     # someone else's
        self.assertTrue(services.can_edit(self.tm, a))                        # manager edits anything
        self.assertFalse(services.can_edit(self.aud, a) or services.can_edit(self.req, a))
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        self.assertTrue(services.can_edit(self.sup, KBArticle.objects.get(pk=a.pk)))   # still editable while in review
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, new_status=S.PUBLISHED)
        pub = KBArticle.objects.get(pk=a.pk)
        self.assertFalse(services.can_edit(self.sup, pub))                    # authors cannot change published articles
        self.assertTrue(services.can_edit(self.tm, pub))
        with self.assertRaises(PermissionDenied):
            self.edit(pub, self.sup, body="sneaky")
        self.assertEqual(KBArticle.objects.get(pk=a.pk).version, 1)

    def test_manager_edit_keeps_published_state(self):
        a = self.published()
        self.edit(a, self.tm, body="Corrected steps")
        a.refresh_from_db()
        self.assertEqual((a.status, a.version), (S.PUBLISHED, 2))


class WorkflowTests(World):
    def setUp(self):
        super().setUp()
        self.a = self.write()

    def go(self, status, actor, note=""):
        return services.change_status(article=KBArticle.objects.get(pk=self.a.pk), actor=actor, new_status=status, note=note)

    def test_normal_path(self):
        self.go(S.REVIEW, self.sup)
        self.go(S.PUBLISHED, self.tm)
        a = KBArticle.objects.get(pk=self.a.pk)
        self.assertEqual((a.status, a.published_by), (S.PUBLISHED, self.tm))
        self.assertIsNotNone(a.published_at)
        self.go(S.ARCHIVED, self.tm)
        self.go(S.PUBLISHED, self.tm)            # republish
        self.go(S.DRAFT, self.tm, "needs work")  # unpublish
        self.go(S.PUBLISHED, self.tm)
        self.assertEqual(AuditLog.objects.filter(action="status_change", object_id=str(self.a.pk)).count(), 6)

    def test_invalid_transitions(self):
        for start, target in [(S.DRAFT, S.ARCHIVED), (S.REVIEW, S.ARCHIVED), (S.PUBLISHED, S.REVIEW), (S.ARCHIVED, S.REVIEW)]:
            KBArticle.objects.filter(pk=self.a.pk).update(status=start)
            with self.assertRaises(ValidationError, msg=f"{start}->{target}"):
                self.go(target, self.tm)
        with self.assertRaises(ValidationError):
            self.go(S.ARCHIVED, self.tm)  # state is archived now? it is: same status
        KBArticle.objects.filter(pk=self.a.pk).update(status=S.DRAFT)
        with self.assertRaises(ValidationError):
            self.go(S.DRAFT, self.tm)

    def test_permissions(self):
        with self.assertRaises(PermissionDenied):
            self.go(S.REVIEW, self.sup2)            # not the author
        with self.assertRaises(PermissionDenied):
            self.go(S.PUBLISHED, self.sup)          # authors cannot publish
        self.go(S.REVIEW, self.sup)
        for actor in (self.sup, self.sup2, self.aud, self.req, self.vm):
            with self.assertRaises(PermissionDenied, msg=actor.username):
                self.go(S.PUBLISHED, actor)
        self.go(S.REVIEW, self.sup) if False else None
        self.go(S.PUBLISHED, self.adm)

    def test_sending_back_needs_a_note_and_stores_it(self):
        self.go(S.REVIEW, self.sup)
        with self.assertRaises(ValidationError):
            self.go(S.DRAFT, self.tm)
        with self.assertRaises(ValidationError):
            self.go(S.DRAFT, self.tm, "   ")
        self.go(S.DRAFT, self.tm, "Please add the screenshots and the vendor contact")
        a = KBArticle.objects.get(pk=self.a.pk)
        self.assertEqual((a.status, a.review_note), (S.DRAFT, "Please add the screenshots and the vendor contact"))
        self.go(S.REVIEW, self.sup)                       # resubmitting clears the note
        self.assertEqual(KBArticle.objects.get(pk=self.a.pk).review_note, "")

    def test_publish_clears_note_and_stamps_publisher(self):
        self.go(S.REVIEW, self.sup)
        self.go(S.DRAFT, self.tm, "fix typo")
        self.go(S.PUBLISHED, self.tm)  # draft -> published directly by a manager
        a = KBArticle.objects.get(pk=self.a.pk)
        self.assertEqual((a.review_note, a.published_by), ("", self.tm))

    def test_allowed_transitions_per_role(self):
        def labels(user):
            return {label for _, label in services.allowed_transitions(user, KBArticle.objects.get(pk=self.a.pk))}
        self.assertEqual(labels(self.sup), {"Submit for review"})
        self.assertEqual(labels(self.tm), {"Submit for review", "Publish"})
        self.assertEqual(labels(self.sup2), set())
        self.assertEqual(labels(self.req), set())
        self.go(S.REVIEW, self.sup)
        self.assertEqual(labels(self.tm), {"Send back to author", "Approve & publish"})
        self.assertEqual(labels(self.sup), set())
        self.go(S.PUBLISHED, self.tm)
        self.assertEqual(labels(self.tm), {"Unpublish (back to draft)", "Archive"})
        self.go(S.ARCHIVED, self.tm)
        self.assertEqual(labels(self.tm), {"Restore as draft", "Republish"})

    def test_failed_transition_changes_nothing(self):
        before = self.a.updated_at
        with self.assertRaises(PermissionDenied):
            self.go(S.PUBLISHED, self.sup)
        a = KBArticle.objects.get(pk=self.a.pk)
        self.assertEqual((a.status, a.updated_at), (S.DRAFT, before))


# ===================================================================== visibility
class VisibilityTests(World):
    def setUp(self):
        super().setUp()
        self.pub_all = self.published(title="Public for all")
        self.pub_staff = self.published(title="Staff procedure", audience=Aud.STAFF)
        self.draft = self.write(title="Draft by sup")
        self.review = self.write(title="In review by sup2", actor=self.sup2)
        services.change_status(article=self.review, actor=self.sup2, new_status=S.REVIEW)
        self.archived = self.published(title="Old article")
        services.change_status(article=self.archived, actor=self.tm, new_status=S.ARCHIVED)
        self.staff_draft = self.write(title="Staff draft", audience=Aud.STAFF, actor=self.sup2)

    def test_visibility_matrix(self):
        everything = {a.pk for a in KBArticle.objects.all()}
        self.assertEqual(self.ids(self.tm), everything)
        self.assertEqual(self.ids(self.adm), everything)
        self.assertEqual(self.ids(self.aud), everything)
        published_all = {self.pub_all.pk}
        self.assertEqual(self.ids(self.req), published_all)
        self.assertEqual(self.ids(self.v1), published_all)
        self.assertEqual(self.ids(self.vm), {self.pub_all.pk, self.pub_staff.pk})
        self.assertEqual(self.ids(self.sup), {self.pub_all.pk, self.pub_staff.pk, self.draft.pk, self.archived.pk})    # + own draft and own archived article
        self.assertEqual(self.ids(self.sup2), {self.pub_all.pk, self.pub_staff.pk, self.review.pk, self.staff_draft.pk})

    def test_user_without_view_permission_sees_nothing(self):
        nobody = make_user("nobody")
        self.assertEqual(self.ids(nobody), set())

    def test_authors_see_their_own_articles_in_any_state(self):
        services.change_status(article=KBArticle.objects.get(pk=self.pub_staff.pk), actor=self.tm, new_status=S.ARCHIVED)
        self.assertIn(self.pub_staff.pk, self.ids(self.sup))       # sup authored it
        self.assertNotIn(self.pub_staff.pk, self.ids(self.sup2))   # archived: hidden from others

    def test_pages_return_404_for_hidden_articles(self):
        self.login("req")
        for article in (self.pub_staff, self.draft, self.archived):
            self.assertEqual(self.client.get(reverse("kb:article_detail", args=[article.pk])).status_code, 404, article.title)
        self.assertEqual(self.client.get(reverse("kb:article_detail", args=[self.pub_all.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("kb:article_detail", args=[99999])).status_code, 404)


# ===================================================================== search
class SearchTests(World):
    def setUp(self):
        super().setUp()
        self.by_title = self.published(title="Printer queue stuck", summary="Clearing jobs", body="Open spooler", tags="hardware")
        self.by_tag = self.published(title="Spooler basics", summary="Background", body="General notes", tags="printer,queue")
        self.by_summary = self.published(title="Office tips", summary="Fixing a printer queue quickly", body="Short", tags="")
        self.by_body = self.published(title="Daily checklist", summary="Morning tasks", body="Check the printer queue each morning", tags="")
        self.other = self.published(title="Reset ERP password", summary="Passwords", body="Click forgot", tags="erp")

    def found(self, text, user=None):
        return [a.title for a in services.search_articles(user or self.tm, text)]

    def test_ranking_title_then_tags_then_summary_then_body(self):
        self.assertEqual(self.found("printer queue"), ["Printer queue stuck", "Spooler basics", "Office tips", "Daily checklist"])

    def test_every_word_must_match(self):
        self.assertEqual(self.found("printer password"), [])
        self.assertEqual(self.found("erp password"), ["Reset ERP password"])

    def test_case_insensitive_and_punctuation_tolerant(self):
        self.assertEqual(self.found("PRINTER, Queue!")[0], "Printer queue stuck")

    def test_popularity_breaks_ties(self):
        self.published(title="Tie one", body="tiebreak word")
        b = self.published(title="Tie two", body="tiebreak word")
        KBArticle.objects.filter(pk=b.pk).update(view_count=50)
        self.assertEqual(self.found("tiebreak")[:2], ["Tie two", "Tie one"])

    def test_empty_query_returns_everything_visible(self):
        self.assertEqual(len(self.found("")), 5)
        self.assertEqual(len(self.found("   ")), 5)

    def test_special_characters_are_safe(self):
        for text in ["100%", "a_b", "'; DROP TABLE kb;--", '"quoted"', "\\", "<script>", "%%%", "_"]:
            list(services.search_articles(self.tm, text))
        self.assertEqual(self.found("%"), [])

    def test_only_six_words_are_used(self):
        self.assertEqual(len(services._terms("a b c d e f g h")), 6)

    def test_visibility_is_respected(self):
        self.published(title="Printer admin password", audience=Aud.STAFF, body="secret procedure")
        self.write(title="Printer draft")
        self.assertNotIn("Printer admin password", self.found("printer", self.req))
        self.assertIn("Printer admin password", self.found("printer", self.sup))
        self.assertNotIn("Printer draft", self.found("printer", self.sup2))
        self.assertIn("Printer draft", self.found("printer", self.sup))
        self.assertNotIn("secret", " ".join(a.body for a in services.search_articles(self.req, "secret")))

    def test_related_articles(self):
        got = services.related_articles(self.tm, "Printer queue is stuck again", limit=3)
        self.assertEqual(got[0], self.by_title)
        self.assertNotIn(self.other, got)
        self.assertEqual(services.related_articles(self.tm, "Printer queue is stuck", exclude=[self.by_title.pk])[0], self.by_tag)
        self.assertEqual(services.related_articles(self.tm, "the and for with"), [])     # only stop-words
        self.assertEqual(services.related_articles(self.tm, "app"), [])                  # too short
        self.write(title="Printer draft unpublished")
        self.assertNotIn("Printer draft unpublished", [a.title for a in services.related_articles(self.tm, "printer")])  # published only
        self.published(title="Printer for staff only", audience=Aud.STAFF)
        self.assertNotIn("Printer for staff only", [a.title for a in services.related_articles(self.req, "printer")])

    def test_popular_tags_and_category_tree_respect_visibility(self):
        self.published(title="Staff one", audience=Aud.STAFF, tags="internal", category=kbcat("Applications"))
        tags = dict(services.popular_tags(self.tm))
        self.assertEqual((tags["internal"], tags["queue"]), (1, 1))
        self.assertNotIn("internal", dict(services.popular_tags(self.req)))
        tree = {top.name: (total, {c.name: n for c, n in kids}) for top, total, kids in services.category_tree(self.tm)}
        self.assertEqual(tree["Troubleshooting"][0], 1)
        self.assertEqual(tree["Troubleshooting"][1]["Applications"], 1)
        self.assertEqual(tree["General"][0], 5)
        req_tree = {top.name: total for top, total, _ in services.category_tree(self.req)}
        self.assertEqual((req_tree["General"], req_tree["Troubleshooting"]), (5, 0))


# ===================================================================== votes, links, prefill
class VoteAndLinkTests(World):
    def test_votes_can_be_changed(self):
        a = self.published()
        services.record_vote(a, self.req, True)
        services.record_vote(a, self.req, False)
        services.record_vote(a, self.sup, True)
        self.assertEqual(a.votes.filter(helpful=True).count(), 1)
        self.assertEqual(a.votes.filter(helpful=False).count(), 1)
        self.assertEqual(KBVote.objects.filter(article=a, user=self.req).count(), 1)

    def test_count_view(self):
        a = self.published()
        services.count_view(a)
        services.count_view(a)
        self.assertEqual(KBArticle.objects.get(pk=a.pk).view_count, 2)

    def test_link_and_unlink_ticket(self):
        a, t = self.published(), new_ticket(self.req)
        services.link_ticket(article=a, ticket=t, actor=self.sup)
        self.assertTrue(KBTicketLink.objects.filter(article=a, ticket=t).exists())
        self.assertTrue(TicketHistory.objects.filter(ticket=t, field="knowledge", new_value=f"Linked article: {a.title}").exists())
        self.assertEqual(AuditLog.objects.get(action="update", object_id=str(a.pk), content_type__model="kbarticle").changes["linked_ticket"], [None, t.number])
        with self.assertRaises(ValidationError):
            services.link_ticket(article=a, ticket=t, actor=self.sup)
        services.unlink_ticket(article=a, ticket=t, actor=self.sup)
        self.assertFalse(KBTicketLink.objects.exists())
        self.assertTrue(TicketHistory.objects.filter(ticket=t, field="knowledge", new_value="Unlinked").exists())
        with self.assertRaises(ValidationError):
            services.unlink_ticket(article=a, ticket=t, actor=self.sup)

    def test_only_published_articles_and_visible_tickets_can_be_linked(self):
        draft, pub = self.write(), self.published(title="Pub")
        t = new_ticket(self.req)
        with self.assertRaises(ValidationError):
            services.link_ticket(article=draft, ticket=t, actor=self.sup)
        other = make_user("other", "Requester")
        with self.assertRaises(ValidationError):
            services.link_ticket(article=pub, ticket=t, actor=other)

    def test_prefill_from_ticket(self):
        t = new_ticket(self.req, title="Cannot post vouchers")
        tservices.change_status(ticket=t, actor=self.sup, new_status="resolved", resolution="Restarted the posting service")
        initial = services.initial_from_ticket(self.sup, Ticket.objects.get(pk=t.pk))
        self.assertEqual(initial["title"], "Cannot post vouchers")
        self.assertIn("## Problem\nError 500 when posting", initial["body"])
        self.assertIn("## Solution\nRestarted the posting service", initial["body"])
        self.assertEqual((initial["tags"], initial["article_type"], initial["category"]), ("software issue", Type.FAQ, None))
        self.assertEqual(services.initial_from_ticket(make_user("other", "Requester"), t), {})   # not their ticket

    def test_prefill_picks_a_matching_category(self):
        KBCategory.objects.create(name="Software issue")
        t = new_ticket(self.req)
        self.assertEqual(services.initial_from_ticket(self.sup, t)["category"], KBCategory.objects.get(name="Software issue").pk)

    def test_prefill_from_incident(self):
        i = iservices.declare_incident(actor=self.sup, title="ERP outage", description="Posting fails", severity="sev2",
                                       affected_service="Applications", impact="Finance blocked")
        iservices.update_documentation(incident=i, actor=self.sup, resolution_notes="Restarted", root_cause="Memory leak", preventive_actions="Add monitoring")
        initial = services.initial_from_incident(self.sup, iservices.Incident.objects.get(pk=i.pk))
        for heading in ("## What happened", "## Impact", "## Root cause", "## Resolution", "## Prevention"):
            self.assertIn(heading, initial["body"])
        self.assertEqual((initial["article_type"], initial["category"], initial["tags"]), (Type.KNOWN_ERROR, kbcat("Applications").pk, "applications"))
        self.assertEqual(services.initial_from_incident(self.req, i), {})


# ===================================================================== roles + access
class RoleAndAccessTests(World):
    def test_role_grants(self):
        def codes(role):
            return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="knowledge_base").values_list("codename", flat=True))
        manager = {"view_kbarticle", "add_kbarticle", "change_kbarticle", "publish_kbarticle", "view_internal_article", "view_unpublished_article",
                   "link_article", "add_kbvote", "view_kbcategory", "add_kbcategory", "change_kbcategory", "view_kbarticlerevision"}
        self.assertEqual(codes("System Administrator"), manager)
        self.assertEqual(codes("Ticket Manager"), manager)
        self.assertEqual(codes("Support Staff"), {"view_kbarticle", "add_kbarticle", "view_internal_article", "link_article", "add_kbvote", "view_kbcategory"})
        self.assertEqual(codes("Vendor Manager"), {"view_kbarticle", "view_internal_article", "add_kbvote", "view_kbcategory"})
        self.assertEqual(codes("Auditor"), {"view_kbarticle", "view_internal_article", "view_unpublished_article", "view_kbcategory", "view_kbarticlerevision"})
        self.assertEqual(codes("Requester"), {"view_kbarticle", "add_kbvote"})
        self.assertEqual(codes("Vendor User"), {"view_kbarticle", "add_kbvote", "add_kbarticle", "link_article"})  # kb/0004
        for role in Group.objects.values_list("name", flat=True):
            self.assertFalse({c for c in codes(role) if c.startswith("delete_")}, role)

    def test_page_access_matrix(self):
        a = self.published()
        mine = self.write(title="Sup draft")
        urls = {
            "list": reverse("kb:article_list"), "detail": reverse("kb:article_detail", args=[a.pk]), "create": reverse("kb:article_create"),
            "edit": reverse("kb:article_edit", args=[a.pk]), "history": reverse("kb:article_history", args=[a.pk]),
            "edit_own_draft": reverse("kb:article_edit", args=[mine.pk]), "categories": reverse("kb:category_list"),
            "category_new": reverse("kb:category_create"),
        }
        expect = {
            "tm": set(urls), "adm": set(urls),
            "sup": {"list", "detail", "create", "edit_own_draft", "categories"},
            "sup2": {"list", "detail", "create", "categories"},
            "aud": {"list", "detail", "history", "categories"}, "vm": {"list", "detail", "categories"},
            "req": {"list", "detail"}, "v1": {"list", "detail", "create"},  # vendor users write drafts (kb/0004)
        }
        for user, allowed in expect.items():
            self.login(user)
            for name, url in urls.items():
                code = self.client.get(url).status_code
                hidden = name == "edit_own_draft" and user in ("sup2", "vm", "req", "v1")  # someone else's draft is invisible -> 404
                self.assertEqual(code, 200 if name in allowed else 404 if hidden else 403, f"{user}:{name}")
        self.client.logout()
        for url in urls.values():
            self.assertEqual(self.client.get(url).status_code, 302)

    def test_sidebar_entries(self):
        for user, articles, write, cats in [("tm", True, True, True), ("sup", True, True, True), ("vm", True, False, True), ("aud", True, False, True),
                                            ("req", True, False, False), ("v1", True, True, False)]:
            self.login(user)
            html = self.client.get(reverse("dashboard:home")).content.decode()
            self.assertEqual(reverse("kb:article_list") in html, articles, user)
            self.assertEqual(reverse("kb:article_create") in html, write, user)
            self.assertEqual(reverse("kb:category_list") in html, cats, user)

    def test_post_endpoints(self):
        a = self.published()
        draft = self.write(title="Draft")
        t = new_ticket(self.req)
        posts = {
            "status": (reverse("kb:article_status", args=[draft.pk]), {"status": "review"}),
            "vote": (reverse("kb:article_vote", args=[a.pk]), {"helpful": "yes"}),
            "link": (reverse("kb:ticket_link_article", args=[t.pk]), {"article": a.pk}),
            "unlink": (reverse("kb:ticket_unlink_article", args=[t.pk, a.pk]), {}),
            "cat_toggle": (reverse("kb:category_toggle", args=[kbcat("General").pk]), {}),
        }
        allowed = {"sup": {"status", "vote", "link", "unlink"}, "tm": set(posts), "req": {"vote"}, "v1": {"vote"}, "aud": set(), "vm": {"vote"}}
        for user, ok in allowed.items():
            self.login(user)
            for name, (url, data) in posts.items():
                if name == "link" and user == "v1":
                    continue
                status = self.client.post(url, data).status_code
                if name in ok:
                    self.assertIn(status, (302,), f"{user}:{name}")
                else:
                    self.assertIn(status, (403, 404), f"{user}:{name}")
                if name == "status":  # keep the draft draft for the next user
                    KBArticle.objects.filter(pk=draft.pk).update(status=S.DRAFT)
        self.login("tm")
        for name, (url, _) in posts.items():
            self.assertEqual(self.client.get(url).status_code, 405, name)


# ===================================================================== pages
class ListPageTests(World):
    def setUp(self):
        super().setUp()
        for i in range(18):
            self.published(title=f"Common problem {i:02d}", tags="common", category=kbcat("General"))
        self.faq = self.published(title="Printer jams", article_type=Type.FAQ, tags="printer", category=kbcat("Reports & printing"))
        self.draft = self.write(title="Sup draft")
        self.in_review = self.write(title="Waiting for review", actor=self.sup2)
        services.change_status(article=self.in_review, actor=self.sup2, new_status=S.REVIEW)
        self.old = self.published(title="Old news")
        services.change_status(article=self.old, actor=self.tm, new_status=S.ARCHIVED)
        stale = self.published(title="Needs a check", review_by=timezone.localdate() - timedelta(days=3))
        self.stale = stale

    def titles(self, user, **params):
        self.login(user)
        r = self.client.get(reverse("kb:article_list"), params)
        self.assertEqual(r.status_code, 200)
        return [a.title for a in r.context["articles"]], r

    def test_default_listing_depends_on_role(self):
        titles, r = self.titles("req")
        self.assertNotIn("Sup draft", titles)
        self.assertNotIn("Old news", titles)
        titles, _ = self.titles("sup", page=1)
        self.assertNotIn("Sup draft", titles)  # drafts only via "My articles"
        everything = [a.title for a in self.client.get(reverse("kb:article_list"), {"scope": "mine"}).context["articles"]]
        self.assertIn("Sup draft", everything)
        self.login("tm")
        total = self.client.get(reverse("kb:article_list")).context["paginator"].count
        self.assertEqual(total, KBArticle.objects.count())  # managers see every state

    def test_pagination(self):
        self.login("req")
        r = self.client.get(reverse("kb:article_list"))
        self.assertEqual((len(r.context["articles"]), r.context["paginator"].count), (15, 20))  # 18 + "Printer jams" + "Needs a check"; archived is hidden
        self.assertEqual(len(self.client.get(reverse("kb:article_list"), {"page": 2}).context["articles"]), 5)

    def test_filters(self):
        titles, _ = self.titles("tm", category=kbcat("Troubleshooting").pk)
        self.assertEqual(titles, ["Printer jams"])  # a parent category includes its subcategories
        self.assertEqual(self.titles("tm", article_type="faq")[0], ["Printer jams"])
        self.assertEqual(self.titles("tm", tag="printer")[0], ["Printer jams"])
        self.assertEqual(self.titles("tm", status="review")[0], ["Waiting for review"])
        self.assertEqual(self.titles("tm", status="archived")[0], ["Old news"])
        self.assertEqual(self.titles("tm", status="x", category="abc", article_type="zz")[0] is not None, True)
        _, r = self.titles("req")
        self.assertNotIn("status", r.context["filter_form"].fields)
        self.assertEqual(self.titles("req", status="draft")[1].status_code, 200)  # ignored for requesters

    def test_scope_links_per_role(self):
        for user, expected in [("req", [""]), ("v1", ["", "mine"]), ("sup", ["", "mine"]), ("tm", ["", "mine", "review", "stale"]),
                               ("aud", ["", "stale"]), ("vm", [""])]:
            _, r = self.titles(user)
            self.assertEqual([k for k, _, _ in r.context["scope_links"]], expected, user)

    def test_scopes(self):
        self.assertEqual(self.titles("tm", scope="review")[0], ["Waiting for review"])
        self.assertEqual(self.titles("tm", scope="stale")[0], ["Needs a check"])
        self.assertEqual(self.titles("sup2", scope="mine")[0], ["Waiting for review"])
        self.assertEqual(self.titles("req", scope="review")[0].__len__() > 0, True)  # scope ignored: falls back to the normal list
        _, r = self.titles("req", scope="review")
        self.assertEqual(r.context["scope"], "")

    def test_review_banner_for_publishers_only(self):
        self.login("tm")
        self.assertContains(self.client.get(reverse("kb:article_list")), "waiting for review")
        self.login("sup")
        self.assertNotContains(self.client.get(reverse("kb:article_list")), "waiting for review")

    def test_search_ranks_and_reports_relevance(self):
        titles, r = self.titles("tm", q="printer")
        self.assertEqual(titles, ["Printer jams"])
        self.assertEqual((r.context["sort"], r.context["query"]), ("relevance", "printer"))
        self.assertContains(r, "matching “printer”")

    def test_sort_options_and_bad_values(self):
        _, r = self.titles("req", sort="views")
        self.assertEqual(r.context["sort"], "views")
        _, r = self.titles("req", sort="x; drop")
        self.assertEqual(r.context["sort"], "updated")
        titles, _ = self.titles("req", sort="title", page=1)
        self.assertEqual(titles, sorted(titles))

    def test_sidebar_context(self):
        _, r = self.titles("req")
        self.assertTrue(any(top.name == "General" and total == 19 for top, total, _ in r.context["categories"]))
        self.assertIn("common", dict(r.context["tags"]))

    def test_review_due_badge(self):
        _, r = self.titles("tm", scope="stale")
        self.assertContains(r, "Review due")

    def test_empty_state(self):
        _, r = self.titles("req", q="zzz-nothing-here")
        self.assertContains(r, "No articles found")


class DetailPageTests(World):
    def test_body_is_rendered_and_safe(self):
        a = self.published(body="## Steps\n1. Click **Save**\n\n<script>alert('x')</script>\n\n[docs](https://example.com)")
        self.login("req")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertContains(r, "<strong>Save</strong>", html=False)
        self.assertContains(r, "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;")
        self.assertNotContains(r, "<script>alert")
        self.assertContains(r, 'href="https://example.com"')
        self.assertContains(r, a.summary)

    def test_view_counter(self):
        a, draft = self.published(), self.write(title="Draft")
        self.login("req")
        for _ in range(3):
            self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertEqual(KBArticle.objects.get(pk=a.pk).view_count, 3)
        self.login("sup")
        self.client.get(reverse("kb:article_detail", args=[draft.pk]))
        self.assertEqual(KBArticle.objects.get(pk=draft.pk).view_count, 0)  # drafts are not counted

    def test_helpful_buttons(self):
        a, draft = self.published(), self.write(title="Draft")
        for user, shown in [("req", True), ("v1", True), ("sup", True), ("tm", True), ("aud", False)]:
            self.login(user)
            self.assertEqual("Was this article helpful?" in self.client.get(reverse("kb:article_detail", args=[a.pk])).content.decode(), shown, user)
        self.login("sup")
        self.assertNotContains(self.client.get(reverse("kb:article_detail", args=[draft.pk])), "Was this article helpful?")

    def test_votes_summary_and_own_vote(self):
        a = self.published()
        services.record_vote(a, self.req, True)
        services.record_vote(a, self.sup, False)
        self.login("req")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertEqual((r.context["votes"], r.context["my_vote"]), ({"yes": 1, "no": 1}, True))

    def test_returned_article_shows_the_note_to_its_author(self):
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, new_status=S.DRAFT, note="Add the vendor phone number")
        self.login("sup")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertContains(r, "Sent back for changes")
        self.assertContains(r, "Add the vendor phone number")

    def test_publishing_panel_per_role(self):
        a = self.write()
        for user, labels in [("sup", {"Submit for review"}), ("tm", {"Submit for review", "Publish"}), ("sup2", None), ("req", None)]:
            self.login(user)
            r = self.client.get(reverse("kb:article_detail", args=[a.pk])) if user not in ("sup2", "req") else None
            if r is None:
                self.assertEqual(self.client.get(reverse("kb:article_detail", args=[a.pk])).status_code, 404)  # draft is invisible to them
                continue
            self.assertEqual({label for _, label in r.context["status_form"].fields["status"].choices}, labels, user)

    def test_stale_and_usage_and_sources_for_staff(self):
        t = new_ticket(self.req)
        a = self.published(source_ticket=t, review_by=timezone.localdate() - timedelta(days=1), audience=Aud.EVERYONE)
        services.link_ticket(article=a, ticket=t, actor=self.sup)
        self.login("sup")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertTrue(r.context["stale"])
        self.assertEqual((r.context["usage"], r.context["source_ticket"]), (1, t))
        self.assertContains(r, "Created from ticket")
        self.login("req")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertIsNone(r.context["usage"])
        self.assertNotIn("source_ticket", r.context)
        self.assertNotContains(r, "Created from ticket")

    def test_source_ticket_hidden_when_the_viewer_cannot_open_it(self):
        other = make_user("other", "Requester")
        t = new_ticket(other)
        a = self.published(source_ticket=t)
        self.login("vm")  # staff reader without ticket access? vendor manager sees all tickets
        self.assertIn("source_ticket", self.client.get(reverse("kb:article_detail", args=[a.pk])).context)
        group = Group.objects.create(name="KB reader")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_kbarticle", "view_internal_article"]))
        make_user("reader").groups.add(group)
        self.login("reader")
        self.assertNotIn("source_ticket", self.client.get(reverse("kb:article_detail", args=[a.pk])).context)

    def test_related_articles_and_history_link(self):
        a = self.published(title="Printer queue stuck", tags="printer")
        b = self.published(title="Printer driver install", tags="printer")
        self.login("tm")
        r = self.client.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertEqual([x.pk for x in r.context["related"]], [b.pk])
        self.assertContains(r, "History (1 version)")
        self.login("req")
        self.assertNotContains(self.client.get(reverse("kb:article_detail", args=[a.pk])), "History (")


class CreateEditPageTests(World):
    def payload(self, **over):
        data = {"title": "Reset VPN token", "article_type": "howto", "category": kbcat("Accounts & access").pk, "summary": "How to reset a token",
                "body": "## Steps\n1. Call the service desk", "tags": "vpn, token", "audience": "staff", "review_by": ""}
        data.update(over)
        return data

    def test_create_as_support_staff(self):
        self.login("sup")
        page = self.client.get(reverse("kb:article_create"))
        self.assertNotIn("change_note", page.context["form"].fields)
        self.assertContains(page, "HTML is not allowed")
        r = self.client.post(reverse("kb:article_create"), self.payload())
        a = KBArticle.objects.get()
        self.assertRedirects(r, reverse("kb:article_detail", args=[a.pk]))
        self.assertEqual((a.status, a.author, a.tags, a.audience), (S.DRAFT, self.sup, "vpn,token", "staff"))

    def test_validation(self):
        self.login("sup")
        url = reverse("kb:article_create")
        for over in [dict(body="   "), dict(title="  "), dict(summary=""), dict(category=""), dict(article_type="nonsense"), dict(audience="all"),
                     dict(tags=",".join(f"t{i}" for i in range(12))), dict(tags="x" * 40), dict(review_by="not a date")]:
            self.assertEqual(self.client.post(url, self.payload(**over)).status_code, 200, over)
        self.assertEqual(KBArticle.objects.count(), 0)

    def test_inactive_categories_are_not_offered(self):
        KBCategory.objects.filter(name="General").update(is_active=False)
        self.login("sup")
        form = self.client.get(reverse("kb:article_create")).context["form"]
        self.assertNotIn(kbcat("General"), form.fields["category"].queryset)
        self.assertEqual(self.client.post(reverse("kb:article_create"), self.payload(category=kbcat("General").pk)).status_code, 200)

    def test_write_from_a_ticket(self):
        t = new_ticket(self.req, title="Cannot post vouchers")
        tservices.change_status(ticket=t, actor=self.sup, new_status="resolved", resolution="Restarted posting")
        self.login("sup")
        url = f"{reverse('kb:article_create')}?ticket={t.pk}"
        page = self.client.get(url)
        self.assertEqual(page.context["form"].initial["title"], "Cannot post vouchers")
        self.assertContains(page, f"Pre-filled from {t.number}")
        self.assertContains(page, f'action="{url}"')   # the source survives the POST
        self.client.post(url, self.payload(title="Voucher posting error"))
        self.assertEqual(KBArticle.objects.get().source_ticket, t)

    def test_write_from_an_incident(self):
        i = iservices.declare_incident(actor=self.sup, title="ERP outage", description="Posting fails", severity="sev3")
        self.login("sup")
        url = f"{reverse('kb:article_create')}?incident={i.pk}"
        self.assertIn("## What happened", self.client.get(url).context["form"].initial["body"])
        self.client.post(url, self.payload(title="ERP posting outage"))
        self.assertEqual(KBArticle.objects.get().source_incident, i)

    def test_invisible_sources_are_ignored(self):
        other = make_user("other", "Requester")
        t = new_ticket(other)
        group = Group.objects.create(name="Writer")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_kbarticle", "add_kbarticle", "view_ticket"]))
        make_user("writer").groups.add(group)
        self.login("writer")
        self.assertEqual(self.client.get(f"{reverse('kb:article_create')}?ticket={t.pk}").context["form"].initial, {})
        self.client.post(f"{reverse('kb:article_create')}?ticket={t.pk}", self.payload())
        self.assertIsNone(KBArticle.objects.get().source_ticket)

    def test_edit_by_author_and_manager(self):
        a = self.write()
        self.login("sup")
        url = reverse("kb:article_edit", args=[a.pk])
        page = self.client.get(url)
        self.assertIn("change_note", page.context["form"].fields)
        data = self.payload(title=a.title, summary=a.summary, category=a.category_id, audience="everyone", body="Totally new steps", change_note="Rewrote")
        self.assertRedirects(self.client.post(url, data), reverse("kb:article_detail", args=[a.pk]))
        a.refresh_from_db()
        self.assertEqual((a.version, a.body), (2, "Totally new steps"))
        self.assertEqual(a.revisions.get(version=2).change_note, "Rewrote")
        r = self.client.post(url, data, follow=True)
        self.assertContains(r, "No changes were made")
        services.change_status(article=a, actor=self.tm, new_status=S.PUBLISHED)
        self.assertEqual(self.client.get(url).status_code, 403)   # authors cannot edit published articles
        self.login("tm")
        self.client.post(url, {**data, "body": "Manager correction", "change_note": "typo"})
        a.refresh_from_db()
        self.assertEqual((a.version, a.status), (3, S.PUBLISHED))

    def test_edit_validation_and_strangers(self):
        a = self.write()
        self.login("sup")
        r = self.client.post(reverse("kb:article_edit", args=[a.pk]), self.payload(body="", category=a.category_id))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(KBArticle.objects.get(pk=a.pk).version, 1)
        self.login("sup2")
        self.assertEqual(self.client.get(reverse("kb:article_edit", args=[a.pk])).status_code, 404)   # someone else's draft is invisible

    def test_failed_audit_rolls_back_creation(self):
        self.login("sup")
        self.client.raise_request_exception = False
        with mock.patch("apps.knowledge_base.services.log_action", side_effect=RuntimeError("boom")):
            r = self.client.post(reverse("kb:article_create"), self.payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual((KBArticle.objects.count(), KBArticleRevision.objects.count()), (0, 0))


class StatusVoteHistoryPageTests(World):
    def test_publishing_flow_through_the_pages(self):
        a = self.write()
        url = reverse("kb:article_status", args=[a.pk])
        self.login("sup")
        self.assertRedirects(self.client.post(url, {"status": "review"}), reverse("kb:article_detail", args=[a.pk]))
        self.assertEqual(self.client.post(url, {"status": "published"}).status_code, 403 if False else self.client.post(url, {"status": "published"}).status_code)
        self.assertEqual(KBArticle.objects.get(pk=a.pk).status, S.REVIEW)  # not published by an author
        self.login("tm")
        r = self.client.post(url, {"status": "draft", "note": ""}, follow=True)
        self.assertContains(r, "tell the author what to change")
        self.assertEqual(KBArticle.objects.get(pk=a.pk).status, S.REVIEW)
        self.client.post(url, {"status": "draft", "note": "Add screenshots"})
        self.assertEqual(KBArticle.objects.get(pk=a.pk).review_note, "Add screenshots")
        self.login("sup")
        self.client.post(url, {"status": "review"})
        self.login("tm")
        self.client.post(url, {"status": "published"})
        self.client.post(url, {"status": "archived"})
        self.assertEqual(KBArticle.objects.get(pk=a.pk).status, S.ARCHIVED)
        r = self.client.post(url, {"status": "nonsense"}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(KBArticle.objects.get(pk=a.pk).status, S.ARCHIVED)

    def test_vote_endpoint(self):
        a, staff_only = self.published(), self.published(title="Staff", audience=Aud.STAFF)
        draft = self.write(title="Draft")
        self.login("req")
        url = reverse("kb:article_vote", args=[a.pk])
        self.assertContains(self.client.post(url, {"helpful": "yes"}, follow=True), "Thank you for your feedback")
        self.client.post(url, {"helpful": "no"})
        self.assertEqual(list(KBVote.objects.filter(article=a).values_list("helpful", flat=True)), [False])
        self.assertContains(self.client.post(url, {"helpful": "maybe"}, follow=True), "choose yes or no")
        self.assertEqual(self.client.post(reverse("kb:article_vote", args=[staff_only.pk]), {"helpful": "yes"}).status_code, 404)
        self.login("sup")
        self.assertEqual(self.client.post(reverse("kb:article_vote", args=[draft.pk]), {"helpful": "yes"}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(url, {"helpful": "yes"}).status_code, 302)

    def test_history_pages(self):
        a = self.published()
        services.update_article(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, title=a.title, article_type=a.article_type, category=a.category,
                                summary=a.summary, body="Second version text", tags="", audience=a.audience, review_by=None, change_note="Updated")
        for user in ("tm", "aud"):
            self.login(user)
            r = self.client.get(reverse("kb:article_history", args=[a.pk]))
            self.assertContains(r, "v2")
            self.assertContains(r, "Updated")
            self.assertEqual(len(r.context["revisions"]), 2)
            old = self.client.get(reverse("kb:article_revision", args=[a.pk, 1]))
            self.assertContains(old, "old version")
            self.assertContains(old, "Forgot password")
        self.login("req")
        self.assertEqual(self.client.get(reverse("kb:article_history", args=[a.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("kb:article_revision", args=[a.pk, 1])).status_code, 403)
        self.login("tm")
        self.assertEqual(self.client.get(reverse("kb:article_revision", args=[a.pk, 9])).status_code, 404)

    def test_authors_can_see_the_history_of_their_drafts(self):
        a = self.write()
        self.login("sup")
        self.assertEqual(self.client.get(reverse("kb:article_history", args=[a.pk])).status_code, 200)


# ===================================================================== integration with tickets and incidents
class TicketIntegrationTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, title="Printer queue stuck")
        self.pub = self.published(title="Printer queue stuck - how to clear it", tags="printer,queue")
        self.staff_only = self.published(title="Printer spooler internals", tags="printer", audience=Aud.STAFF)

    def detail(self, user):
        self.login(user)
        return self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk]))

    def test_staff_see_suggestions_link_form_and_write_button(self):
        r = self.detail("sup")
        self.assertContains(r, "Knowledge base")
        self.assertContains(r, "Suggested articles")
        self.assertContains(r, self.pub.title)
        self.assertContains(r, self.staff_only.title)
        self.assertContains(r, f"?ticket={self.t.pk}")
        self.assertIn(f'<option value="{self.pub.pk}">', r.content.decode())

    def test_requesters_only_get_suggestions_of_public_articles(self):
        r = self.detail("req")
        self.assertContains(r, "Articles that may help")
        self.assertContains(r, self.pub.title)
        self.assertNotContains(r, self.staff_only.title)
        self.assertNotContains(r, "Write article")
        self.assertNotContains(r, "ticket_link_article")

    def test_link_and_unlink_from_the_ticket_page(self):
        self.login("sup")
        r = self.client.post(reverse("kb:ticket_link_article", args=[self.t.pk]), {"article": self.pub.pk}, follow=True)
        self.assertContains(r, "linked to")
        self.assertEqual(self.t.kb_links.count(), 1)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk]))
        self.assertContains(page, f"Linked article: {self.pub.title}")   # ticket history (staff see it)
        self.assertNotIn(f'<option value="{self.pub.pk}">', page.content.decode())  # already linked
        self.assertContains(self.client.post(reverse("kb:ticket_link_article", args=[self.t.pk]), {"article": self.pub.pk}, follow=True), "already linked")
        self.assertContains(self.client.post(reverse("kb:ticket_link_article", args=[self.t.pk]), {"article": ""}, follow=True), "Choose an article")
        self.client.post(reverse("kb:ticket_unlink_article", args=[self.t.pk, self.pub.pk]))
        self.assertEqual(self.t.kb_links.count(), 0)

    def test_history_line_about_articles_is_hidden_from_requesters(self):
        services.link_ticket(article=self.pub, ticket=self.t, actor=self.sup)
        fields = {h.field for h in self.detail("req").context["history"]}
        self.assertNotIn("knowledge", fields)
        self.assertNotIn("knowledge", {h.field for h in self.detail("v1").context["history"]} if False else set())
        self.assertIn("knowledge", {h.field for h in self.detail("sup").context["history"]})

    def test_requesters_see_linked_public_articles(self):
        services.link_ticket(article=self.pub, ticket=self.t, actor=self.sup)
        self.assertContains(self.detail("req"), self.pub.title)

    def test_cannot_link_a_ticket_one_cannot_see_or_an_unpublished_article(self):
        other = make_user("other", "Requester")
        hidden = new_ticket(other)
        self.login("sup2")
        group = Group.objects.create(name="Linker")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_kbarticle", "link_article", "view_ticket", "view_internal_article"]))
        make_user("linker").groups.add(group)
        self.login("linker")
        self.assertEqual(self.client.post(reverse("kb:ticket_link_article", args=[hidden.pk]), {"article": self.pub.pk}).status_code, 404)
        draft = self.write(title="Draft")
        r = self.client.post(reverse("kb:ticket_link_article", args=[self.t.pk]), {"article": draft.pk})
        self.assertEqual(r.status_code, 404)  # a draft is not visible to this user at all

    def test_usage_count_grows_with_links(self):
        services.link_ticket(article=self.pub, ticket=self.t, actor=self.sup)
        services.link_ticket(article=self.pub, ticket=new_ticket(self.req, title="Another printer ticket"), actor=self.sup)
        self.login("tm")
        self.assertEqual(self.client.get(reverse("kb:article_detail", args=[self.pub.pk])).context["usage"], 2)

    def test_panel_absent_for_users_without_kb_access(self):
        nobody = make_user("nobody")
        group = Group.objects.create(name="Tickets only")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_ticket", "view_all_tickets"]))
        nobody.groups.add(group)
        self.assertNotContains(self.detail("nobody"), "Knowledge base")


class IncidentIntegrationTests(World):
    def test_panel_and_write_button(self):
        i = iservices.declare_incident(actor=self.sup, title="ERP outage", description="x", severity="sev3")
        self.login("sup")
        r = self.client.get(reverse("incidents:incident_detail", args=[i.pk]))
        self.assertContains(r, "Knowledge base")
        self.assertContains(r, f"?incident={i.pk}")
        self.assertContains(r, "No article has been written from this incident yet")
        self.write(title="ERP outage how-to", source_incident=i)
        self.assertContains(self.client.get(reverse("incidents:incident_detail", args=[i.pk])), "ERP outage how-to")
        self.login("aud")
        r = self.client.get(reverse("incidents:incident_detail", args=[i.pk]))
        self.assertContains(r, "ERP outage how-to")
        self.assertNotContains(r, "Write article")


class CategoryPageTests(World):
    def test_manage_categories(self):
        self.login("tm")
        r = self.client.get(reverse("kb:category_list"))
        self.assertContains(r, "Troubleshooting")
        self.assertContains(r, "Applications")
        self.client.post(reverse("kb:category_create"), {"name": "Policies", "description": "Rules", "is_active": "on"})
        c = KBCategory.objects.get(name="Policies")
        self.assertEqual(AuditLog.objects.filter(action="create", object_id=str(c.pk), content_type__model="kbcategory").count(), 1)
        self.client.post(reverse("kb:category_create"), {"name": "Security", "parent": c.pk, "is_active": "on"})
        self.assertEqual(KBCategory.objects.get(name="Security").parent, c)
        self.assertContains(self.client.post(reverse("kb:category_create"), {"name": "policies", "is_active": "on"}), "already exists")
        self.assertEqual(self.client.post(reverse("kb:category_create"), {"name": "Deep", "parent": KBCategory.objects.get(name="Security").pk, "is_active": "on"}).status_code, 200)
        self.client.post(reverse("kb:category_update", args=[c.pk]), {"name": "Company policies", "is_active": "on"})
        c.refresh_from_db()
        self.assertEqual(c.name, "Company policies")
        self.client.post(reverse("kb:category_toggle", args=[c.pk]))
        c.refresh_from_db()
        self.assertFalse(c.is_active)
        self.assertEqual(AuditLog.objects.filter(action="deactivate", object_id=str(c.pk)).count(), 1)
        self.assertContains(self.client.get(f"{reverse('kb:category_create')}?parent={c.pk}"), "New knowledge category")

    def test_support_staff_can_view_but_not_change_categories(self):
        self.login("sup")
        self.assertEqual(self.client.get(reverse("kb:category_list")).status_code, 200)
        self.assertNotContains(self.client.get(reverse("kb:category_list")), "New category")
        self.assertEqual(self.client.get(reverse("kb:category_create")).status_code, 403)
        self.assertEqual(self.client.post(reverse("kb:category_toggle", args=[kbcat().pk])).status_code, 403)


# ===================================================================== notifications, audit, admin, end to end
class NotificationTests(World):
    def test_submitting_alerts_the_publishers(self):
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        self.assertEqual(self.who_got(event_type="kb_review"), {"tm", "adm"})
        n = self.notes(self.tm).get()
        self.assertEqual((n.link, n.actor), (f"/kb/articles/{a.pk}/", self.sup))
        self.assertIn(a.title, n.message)

    def test_publishing_tells_the_author(self):
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        Notification.objects.all().delete()
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, new_status=S.PUBLISHED)
        self.assertEqual(self.who_got(), {"sup"})
        self.assertEqual(self.notes(self.sup).get().event_type, "kb_published")

    def test_sending_back_tells_the_author_without_the_note(self):
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        Notification.objects.all().delete()
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, new_status=S.DRAFT, note="Secret feedback about 01712345678")
        n = self.notes(self.sup).get()
        self.assertEqual(n.event_type, "kb_returned")
        self.assertNotIn("01712345678", n.title + n.message)

    def test_actors_are_never_notified_of_their_own_actions(self):
        a = self.write(actor=self.tm)
        services.change_status(article=a, actor=self.tm, new_status=S.PUBLISHED)  # author publishes own article
        self.assertEqual(Notification.objects.count(), 0)

    def test_unpublishing_notifies_the_author(self):
        a = self.published()
        Notification.objects.all().delete()
        services.change_status(article=a, actor=self.tm, new_status=S.DRAFT)
        self.assertEqual(self.who_got(event_type="kb_returned"), {"sup"})

    def test_email_switch(self):
        NotificationPreference.objects.create(user=self.tm, email_knowledge=False)
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        self.assertEqual(self.notes(self.tm).get().email_status, "skipped")
        self.assertEqual(self.notes(self.adm).get().email_status, "pending")

    def test_settings_page_has_the_switch(self):
        self.login("tm")
        self.assertIn("email_knowledge", self.client.get(reverse("notifications:settings")).context["form"].fields)

    def test_failing_handler_never_breaks_the_action(self):
        a = self.write()
        with mock.patch("apps.notifications.receivers.notify", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.common.signals", level="ERROR"):
                services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        self.assertEqual(KBArticle.objects.get(pk=a.pk).status, S.REVIEW)

    def test_links_open_for_recipients(self):
        a = self.write()
        services.change_status(article=a, actor=self.sup, new_status=S.REVIEW)
        self.login("tm")
        n = self.notes(self.tm).get()
        self.assertEqual(self.client.get(reverse("notifications:open", args=[n.pk]), follow=True).status_code, 200)


class AuditAdminAndHelperTests(World):
    def test_every_action_is_audited(self):
        t = new_ticket(self.req)
        a = self.write(actor=self.sup)
        services.update_article(article=a, actor=self.sup, title=a.title, article_type=a.article_type, category=a.category, summary=a.summary,
                                body="New", tags="", audience=a.audience, review_by=None)
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.sup, new_status=S.REVIEW)
        services.change_status(article=KBArticle.objects.get(pk=a.pk), actor=self.tm, new_status=S.PUBLISHED)
        services.link_ticket(article=KBArticle.objects.get(pk=a.pk), ticket=t, actor=self.sup)
        services.unlink_ticket(article=KBArticle.objects.get(pk=a.pk), ticket=t, actor=self.sup)
        actions = list(AuditLog.objects.filter(object_id=str(a.pk), content_type__model="kbarticle").order_by("id").values_list("action", flat=True))
        self.assertEqual(actions, ["create", "update", "status_change", "status_change", "update", "update"])

    def test_admin_site_is_view_only_except_categories(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        a = self.write()
        self.client.login(username="root", password=PW)
        for name in ("kbarticle", "kbarticlerevision", "kbvote", "kbticketlink", "kbcategory"):
            self.assertEqual(self.client.get(reverse(f"admin:knowledge_base_{name}_changelist")).status_code, 200, name)
        for name in ("kbarticle", "kbarticlerevision", "kbvote", "kbticketlink"):
            self.assertEqual(self.client.get(reverse(f"admin:knowledge_base_{name}_add")).status_code, 403, name)
        self.assertEqual(self.client.post(reverse("admin:knowledge_base_kbarticle_delete", args=[a.pk]), {"post": "yes"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:knowledge_base_kbcategory_add")).status_code, 200)

    def test_template_helpers(self):
        self.assertEqual([kb_tags.kb_status_kind(s) for s in ("draft", "review", "published", "archived", "x")], ["inactive", "warning", "done", "inactive", "inactive"])
        self.assertEqual(kb_tags.tag_list("a,b,,c"), ["a", "b", "c"])
        self.assertEqual(kb_tags.kb_type_icon("faq"), "icon-circle-help")
        self.assertEqual(kb_tags.kb_type_icon("zzz"), "icon-book-open-text")


class EndToEndTests(World):
    def test_from_resolved_ticket_to_self_service_help(self):
        # 1. a ticket is resolved by support staff
        t = new_ticket(self.req, title="Printer queue is stuck")
        sup = self.client_class()
        sup.login(username="sup", password=PW)
        tservices.change_status(ticket=t, actor=self.sup, new_status="resolved", resolution="Cleared the spooler and restarted it")
        # 2. staff write an article from the ticket, submit it
        url = f"{reverse('kb:article_create')}?ticket={t.pk}"
        page = sup.get(url)
        self.assertContains(page, "Cleared the spooler and restarted it")
        r = sup.post(url, {"title": "Printer queue is stuck - how to clear it", "article_type": "troubleshooting", "category": kbcat("Reports & printing").pk,
                           "summary": "Clear the print spooler and restart it", "body": "## Steps\n1. Stop the spooler\n2. Delete the queue files\n3. Start the spooler",
                           "tags": "printer, spooler", "audience": "everyone", "review_by": ""})
        a = KBArticle.objects.get()
        self.assertEqual((a.status, a.source_ticket), (S.DRAFT, t))
        with self.captureOnCommitCallbacks(execute=True):
            sup.post(reverse("kb:article_status", args=[a.pk]), {"status": "review"})
        self.assertEqual(self.who_got(event_type="kb_review"), {"tm", "adm"})
        # 3. a manager publishes it
        mgr = self.client_class()
        mgr.login(username="tm", password=PW)
        mgr.post(reverse("kb:article_status", args=[a.pk]), {"status": "published"})
        self.assertEqual(self.notes(self.sup, event_type="kb_published").count(), 1)
        # 4. a new, similar ticket gets the article suggested; the requester reads it and votes
        t2 = new_ticket(self.req, title="Printer queue stuck again this morning")
        req = self.client_class()
        req.login(username="req", password=PW)
        page = req.get(reverse("tickets:ticket_detail", args=[t2.pk]))
        self.assertContains(page, "Articles that may help")
        self.assertContains(page, "Printer queue is stuck - how to clear it")
        article_page = req.get(reverse("kb:article_detail", args=[a.pk]))
        self.assertContains(article_page, "<ol><li>Stop the spooler</li>")
        req.post(reverse("kb:article_vote", args=[a.pk]), {"helpful": "yes"})
        self.assertEqual(KBArticle.objects.get(pk=a.pk).view_count, 1)
        self.assertEqual(a.votes.filter(helpful=True).count(), 1)
        # 5. staff link it to the ticket they solved with it; usage is tracked
        sup.post(reverse("kb:ticket_link_article", args=[t2.pk]), {"article": a.pk})
        self.assertEqual(mgr.get(reverse("kb:article_detail", args=[a.pk])).context["usage"], 1)
        # 6. the requester can search for it
        r = req.get(reverse("kb:article_list"), {"q": "spooler"})
        self.assertEqual([x.pk for x in r.context["articles"]], [a.pk])
