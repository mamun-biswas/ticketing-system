"""Request transactions only for saving requests (technical audit ARCH-001, Dec 2026).

`apps.common.middleware.WriteRequestTransactionMiddleware` replaces ATOMIC_REQUESTS: POST/PUT/PATCH/DELETE views run in
one transaction (BEGIN IMMEDIATE on SQLite) that is rolled back when the view raises; GET/HEAD/OPTIONS views run
without a request transaction, so they never wait for SQLite's write lock. The test views below live in this module's
own URLconf; invented data only.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.http import Http404, JsonResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path, reverse

from apps.audit_logs.models import AuditLog
from apps.knowledge_base.models import KBArticle, KBCategory
from apps.notifications import services as notification_services
from apps.tickets import services as ts
from apps.tickets.models import Category

SQLITE = connection.vendor == "sqlite"
PW = "Str0ng-Test-Pass!"
User = get_user_model()


# ------------------------------------------------------------------ test-only views and URLconf
def probe(request):
    return JsonResponse({"in_atomic": connection.in_atomic_block, "depth": len(connection.savepoint_ids)})


@transaction.non_atomic_requests
def probe_non_atomic(request):
    return probe(request)


def save_then(request, outcome):
    Category.objects.create(name=f"Saved by {request.method} {outcome}")
    if outcome == "denied":
        raise PermissionDenied
    if outcome == "missing":
        raise Http404
    if outcome == "crash":
        raise ValueError("example failure")
    return JsonResponse({"saved": True})


urlpatterns = [
    path("probe/", probe, name="probe"),
    path("probe-non-atomic/", probe_non_atomic, name="probe_non_atomic"),
    path("save/<str:outcome>/", save_then, name="save"),
    path("", include("config.urls")),  # the real error pages link to application pages
]


@override_settings(ROOT_URLCONF=__name__)
class TransactionBoundaryTests(SimpleTestCase):
    """Real transactions (no test-case wrapper), so BEGIN statements and `in_atomic_block` can be observed."""

    databases = {"default"}

    def call(self, method, name="probe"):
        with CaptureQueriesContext(connection) as ctx:
            response = getattr(self.client, method)(reverse(name))
        begins = [q["sql"] for q in ctx.captured_queries if q["sql"].upper().startswith("BEGIN")]
        return response, begins

    def test_page_views_run_without_a_transaction(self):
        for method in ("get", "head", "options"):
            with self.subTest(method=method):
                response, begins = self.call(method)
                self.assertEqual(response.status_code, 200)
                if method == "get":
                    self.assertFalse(response.json()["in_atomic"])
                self.assertEqual(begins, [])

    def test_saving_requests_run_in_one_immediate_transaction(self):
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                response, begins = self.call(method)
                self.assertTrue(response.json()["in_atomic"])
                if SQLITE:
                    self.assertEqual(begins, ["BEGIN IMMEDIATE"])  # write lock taken at the start, as before

    def test_non_atomic_requests_marker_is_honoured(self):
        response, begins = self.call("post", "probe_non_atomic")
        self.assertFalse(response.json()["in_atomic"])
        self.assertEqual(begins, [])


@override_settings(ROOT_URLCONF=__name__)
class RollbackTests(TestCase):
    """Inside TestCase each request transaction is a savepoint; rolling it back must undo the view's save."""

    def post(self, outcome):
        self.client.raise_request_exception = False
        return self.client.post(reverse("save", args=[outcome]))

    def test_successful_save_is_kept(self):
        self.assertEqual(self.post("ok").status_code, 200)
        self.assertTrue(Category.objects.filter(name="Saved by POST ok").exists())

    def test_exception_rolls_back_and_error_page_still_renders(self):
        for outcome, status in (("denied", 403), ("missing", 404), ("crash", 500)):
            with self.subTest(outcome=outcome):
                response = self.post(outcome)
                self.assertEqual(response.status_code, status)
                self.assertFalse(Category.objects.filter(name=f"Saved by POST {outcome}").exists())

    def test_get_view_writes_are_not_rolled_back_by_a_request_transaction(self):
        self.client.raise_request_exception = False
        self.assertEqual(self.client.get(reverse("save", args=["denied"])).status_code, 403)
        self.assertTrue(Category.objects.filter(name="Saved by GET denied").exists())  # no request transaction on GET


class SettingsTests(SimpleTestCase):
    def test_middleware_is_last_and_atomic_requests_off(self):
        from django.conf import settings
        self.assertEqual(settings.MIDDLEWARE[-1], "apps.common.middleware.WriteRequestTransactionMiddleware")
        self.assertFalse(settings.DATABASES["default"]["ATOMIC_REQUESTS"])
        if SQLITE:  # CLAUDE.md: IMMEDIATE, timeout and WAL stay
            self.assertEqual(settings.DATABASES["default"]["OPTIONS"]["transaction_mode"], "IMMEDIATE")


class RealPagesTests(TestCase):
    """The application's own pages: page views write nothing except the documented single-statement updates."""

    @classmethod
    def setUpTestData(cls):
        def make(username, role):
            user = User.objects.create_user(username, email=f"{username}@example.test", password=PW,
                                            first_name=username.title(), last_name="Example")
            user.groups.add(Group.objects.get(name=role))
            return User.objects.get(pk=user.pk)
        cls.admin = make("ada", "System Administrator")
        cls.requester = make("rafi", "Requester")
        cls.cat = Category.objects.create(name="Example category")
        cls.ticket = ts.create_ticket(actor=cls.requester, requester=cls.requester, title="Example", description="Example.",
                                      category=cls.cat)

    def writes(self, user, url):
        self.client.force_login(user)
        self.client.get(url)  # warm-up
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertIn(response.status_code, (200, 302), url)
        return [q["sql"] for q in ctx.captured_queries
                if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) and "django_session" not in q["sql"]]

    def test_main_pages_write_nothing(self):
        pages = [(self.admin, "/"), (self.admin, reverse("tickets:ticket_list")),
                 (self.admin, reverse("tickets:ticket_detail", args=[self.ticket.pk])), (self.admin, reverse("sla:overview")),
                 (self.admin, reverse("reports:detail", args=["periods"])), (self.admin, reverse("kb:article_list")),
                 (self.admin, reverse("notifications:list")), (self.requester, "/"),
                 (self.requester, reverse("tickets:ticket_list"))]
        for user, url in pages:
            with self.subTest(user=user.username, url=url):
                self.assertEqual(self.writes(user, url), [])

    def test_documented_page_view_writes_still_happen(self):
        article = KBArticle.objects.create(title="Example article", body="Example.", status=KBArticle.Status.PUBLISHED,
                                           author=self.admin, category=KBCategory.objects.create(name="Example"))
        self.client.force_login(self.admin)
        self.client.get(reverse("kb:article_detail", args=[article.pk]))
        self.assertEqual(KBArticle.objects.get(pk=article.pk).view_count, 1)
        note = notification_services.notify(recipients=[self.admin], event_type="ticket_created", title="Example",
                                            link="/tickets/")[0]
        self.client.get(reverse("notifications:open", args=[note.pk]))
        note.refresh_from_db()
        self.assertTrue(note.is_read)
        before = AuditLog.objects.count()
        self.client.get(reverse("reports:detail", args=["periods"]) + "?export=xlsx")
        self.assertEqual(AuditLog.objects.count(), before + 1)


# ------------------------------------------------------------------ SLA figures: one computation at a time
class FakeUser:
    """Enough of a user for `cached_figures` (no database needed)."""
    vendor_id = None

    def __init__(self, pk=1):
        self.pk = pk

    def has_perm(self, perm):
        return True


@override_settings(SLA_FIGURES_CACHE_SECONDS=60,
                   CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                       "LOCATION": "arch001-figures"}})
class FiguresCacheTests(SimpleTestCase):
    """Page views run in parallel now (ARCH-001), so an expired figure must not be recomputed by every request."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def run_together(self, n, compute):
        import threading
        from apps.sla import services as sla
        results, barrier = [], threading.Barrier(n)

        def go():
            barrier.wait()
            results.append(sla.cached_figures("dashboard", FakeUser(), compute))
        threads = [threading.Thread(target=go) for _ in range(n)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        return results

    def slow_counter(self, value="fresh", delay=0.3):
        import time as _time
        calls = []

        def compute():
            calls.append(1)
            _time.sleep(delay)
            return value
        return compute, calls

    def test_missing_figure_is_computed_once_for_simultaneous_requests(self):
        compute, calls = self.slow_counter()
        results = self.run_together(6, compute)
        self.assertEqual(results, ["fresh"] * 6)
        self.assertEqual(len(calls), 1)

    def test_expired_figure_is_refreshed_once_and_others_get_the_previous_copy(self):
        from django.core.cache import cache
        from apps.sla import services as sla
        key = f"sla-figures:{sla._cache_version()}:dashboard:all"
        cache.set(key, (0, "previous"), 300)  # expired copy
        compute, calls = self.slow_counter("new", delay=0.5)
        results = self.run_together(6, compute)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(results), ["new"] + ["previous"] * 5)
        self.assertEqual(sla.cached_figures("dashboard", FakeUser(), lambda: "unused"), "new")  # now fresh

    def test_fresh_figure_is_reused_and_clear_starts_fresh(self):
        from apps.sla import services as sla
        self.assertEqual(sla.cached_figures("dashboard", FakeUser(), lambda: 1), 1)
        self.assertEqual(sla.cached_figures("dashboard", FakeUser(), lambda: 2), 1)
        sla.clear_figures_cache()  # "Run SLA check now" / check_sla
        self.assertEqual(sla.cached_figures("dashboard", FakeUser(), lambda: 3), 3)

    @override_settings(SLA_FIGURES_CACHE_SECONDS=0)
    def test_no_cache_when_disabled(self):
        compute, calls = self.slow_counter(delay=0)
        self.run_together(3, compute)
        self.assertEqual(len(calls), 3)
