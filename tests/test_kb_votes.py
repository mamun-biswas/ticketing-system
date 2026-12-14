"""Knowledge-base "Was this article helpful?" voting (fix, Dec 2026).

Bug: every vote ended in "Please choose yes or no." The double-submit guard in static/js/app.js disabled the clicked
Yes/No button during the submit event, and browsers leave a disabled button's name=value out of the posted data, so
`helpful` never arrived. Fix: `keepSubmitter` copies the clicked button into a hidden field before buttons are
disabled (also for data-loading and data-confirm forms). The browser behaviour itself was checked with Playwright; these
tests pin the server side for every role and audience and the script contract.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.knowledge_base import services as kb
from apps.knowledge_base.models import KBArticle, KBCategory, KBVote
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S, A = KBArticle.Status, KBArticle.Audience
STATIC = Path(settings.BASE_DIR) / "static"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class VoteTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin", "System Administrator")
        self.tm = make_user("tm", "Ticket Manager")
        self.sup = make_user("sup", "Support Staff")
        self.vm = make_user("vm", "Vendor Manager")
        self.req = make_user("req", "Requester")
        self.va = make_user("va", "Vendor User", vendor=Vendor.objects.create(name="Acme Software", status="active"))
        self.aud = make_user("aud", "Auditor")
        cat = KBCategory.objects.create(name="Test votes")
        self.staff_only = self.article("Staff runbook", A.STAFF, cat)
        self.everyone = self.article("Public how-to", A.EVERYONE, cat)

    def article(self, title, audience, cat):
        art = kb.create_article(actor=self.tm, title=title, article_type=KBArticle.ArticleType.HOWTO, category=cat,
                                summary="Summary", body="Body", audience=audience)
        kb.change_status(article=art, actor=self.tm, new_status=S.PUBLISHED)
        return art

    def vote(self, user, article, answer):
        self.client.force_login(user)
        return self.client.post(reverse("kb:article_vote", args=[article.pk]), {"helpful": answer}, follow=True)

    def test_staff_vote_on_staff_only_article(self):
        for user in (self.admin, self.tm, self.sup, self.vm):
            r = self.vote(user, self.staff_only, "yes")
            self.assertContains(r, "Thank you for your feedback.")
            self.assertTrue(KBVote.objects.get(article=self.staff_only, user=user).helpful, user.username)
            self.assertEqual(r.context["my_vote"], True)

    def test_everyone_article_votes_for_all_readers(self):
        for user in (self.admin, self.sup, self.req, self.va):
            self.assertContains(self.vote(user, self.everyone, "no"), "Thank you for your feedback.")
        self.assertEqual(KBVote.objects.filter(article=self.everyone, helpful=False).count(), 4)

    def test_change_vote_and_counts(self):
        self.vote(self.admin, self.staff_only, "yes")
        r = self.vote(self.admin, self.staff_only, "no")
        self.assertEqual(KBVote.objects.filter(article=self.staff_only, user=self.admin).count(), 1)
        self.assertEqual((r.context["votes"], r.context["my_vote"]), ({"yes": 0, "no": 1}, False))
        self.assertContains(r, 'value="no" type="submit" aria-pressed="true"')

    def test_readers_without_access_or_permission(self):
        self.assertEqual(self.vote(self.req, self.staff_only, "yes").status_code, 404)  # staff article hidden
        self.assertEqual(self.vote(self.va, self.staff_only, "yes").status_code, 404)
        self.assertEqual(self.vote(self.aud, self.staff_only, "yes").status_code, 403)  # auditors read, never vote
        self.assertFalse(KBVote.objects.filter(article=self.staff_only).exists())

    def test_missing_or_bad_answer_still_rejected(self):
        for data in ({}, {"helpful": "maybe"}):
            self.client.force_login(self.admin)
            r = self.client.post(reverse("kb:article_vote", args=[self.staff_only.pk]), data, follow=True)
            self.assertContains(r, "Please choose yes or no.")
        self.assertFalse(KBVote.objects.exists())

    def test_vote_buttons_carry_name_and_value(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse("kb:article_detail", args=[self.staff_only.pk])).content.decode()
        self.assertRegex(html, r'<button[^>]*name="helpful" value="yes" type="submit"')
        self.assertRegex(html, r'<button[^>]*name="helpful" value="no" type="submit"')


class SubmitGuardScriptTests(TestCase):
    """The browser bug lived in app.js; pin the contract so the guard cannot drop the clicked button again."""

    def setUp(self):
        self.js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")

    def test_keep_submitter_helper(self):
        self.assertIn("function keepSubmitter(form, submitter)", self.js)
        self.assertIn('copy.type = "hidden"', self.js)
        self.assertIn("data-submitter-copy", self.js)

    def test_every_disabling_guard_keeps_the_submitter_first(self):
        # each place that disables submit buttons (double-submit guard, data-loading) copies the submitter just before
        for match in re.finditer(r"button\[type=['\"]?submit['\"]?\]\"\)\.forEach\(function \(b\) \{ b\.(disabled = true|setAttribute\(\"disabled\")", self.js):
            before = self.js[max(0, match.start() - 200):match.start()]
            self.assertIn("keepSubmitter(", before, self.js[match.start() - 80:match.end()])
        self.assertEqual(len(re.findall(r"keepSubmitter\((f|form), e\.submitter\)", self.js)), 3)  # guard, loading, confirm

    def test_success_button_contrast_token(self):
        css = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
        self.assertIn("--tv-success-solid: #15803d;", css)  # white text 5.0:1 (WCAG AA) in both themes
        self.assertRegex(css, r"\.btn-success \{[^}]*--bs-btn-bg: var\(--tv-success-solid\)")
