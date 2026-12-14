"""UI/UX redesign, stage 1: design system, application shell and the redesigned ticket list."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import constants as msg
from django.template import Context, Template
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department
from apps.dashboard.templatetags import shell_tags
from apps.tickets import services as tservices
from apps.tickets.forms import TicketFilterForm
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class World(TestCase):
    def setUp(self):
        self.ops = Department.objects.create(name="Operations", code="OPS")
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.tm = make_user("tm", "Ticket Manager", first_name="Tina", last_name="Manager")
        self.req = make_user("req", "Requester", department=self.ops)
        self.v1 = make_user("v1", "Vendor User", vendor=self.acme)

    def ticket(self, title="Posting fails", requester=None, **kw):
        requester = requester or self.req
        return tservices.create_ticket(actor=requester, requester=requester, title=title, description="x",
                                       category=Category.objects.filter(parent__isnull=True).first(), **kw)

    def login(self, name):
        self.client.login(username=name, password=PW)


class AssetsAndShellTests(World):
    def test_bundled_assets_and_no_bootstrap_icons(self):
        self.login("tm")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        for asset in ("vendor/inter/inter.css", "vendor/lucide/lucide.css", "vendor/bootstrap/css/bootstrap.min.css", "css/app.css",
                      "js/theme-init.js", "js/app.js"):
            self.assertIn(asset, html)
        self.assertNotIn("bootstrap-icons", html)
        self.assertNotIn('class="bi ', html)
        self.assertIn('href="#tvContent"', html)          # skip link
        self.assertIn('id="tvContent"', html)
        self.assertIn("data-sidebar-collapse", html)
        self.assertIn('aria-label="Breadcrumb"', html)

    def test_sidebar_groups_follow_permissions(self):
        factory = RequestFactory()

        def groups(user, path="/"):
            request = factory.get(path)
            request.user = user
            from django.urls import resolve
            request.resolver_match = resolve(path)
            return {g["key"]: [i["label"] for i in g["items"]] for g in shell_tags._groups(request)}

        tm = groups(self.tm)
        self.assertIn("Ticket categories", tm["admin"])
        self.assertEqual(tm["tickets"], ["Tickets", "My tickets", "New ticket"])
        self.assertIn("reports", tm)
        req = groups(self.req)
        self.assertEqual(set(req), {"main", "tickets", "kb"})                # review L4: no Departments for Requester
        v1 = groups(self.v1)
        self.assertEqual(v1["tickets"], ["Tickets", "My tickets", "New ticket"])  # vendor users may raise tickets (with approval)
        self.assertNotIn("reports", v1)
        self.assertNotIn("admin", v1)

    def test_active_item_and_group(self):
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_list"), {"scope": "mine"}).content.decode()
        self.assertIn('class="tv-nav-link active" data-nav-tip="My tickets" aria-current="page"', html)
        self.assertIn('data-nav-group="tickets" data-has-active', html)

    def test_topbar_user_menu_and_search(self):
        self.login("tm")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn('<span class="tv-avatar">TM</span>', html)  # visible initials are part of the name (WCAG 2.5.3, Dec 2026)
        self.assertIn("Ticket Manager", html)
        self.assertIn('data-global-search', html)
        self.login("v1")  # vendor users can view tickets -> search shown; no reports
        self.assertIn("data-global-search", self.client.get(reverse("dashboard:home")).content.decode())

    def test_shell_filters(self):
        self.assertEqual(shell_tags.initials(self.tm), "TM")
        self.assertEqual(shell_tags.initials(self.req), "RE")
        self.assertEqual(shell_tags.role_names(self.tm), "Ticket Manager")
        self.assertEqual(shell_tags.ago(timezone.now() - timedelta(days=6, hours=4)), "6\xa0days ago")
        self.assertEqual(shell_tags.ago(None), "")


class BreadcrumbTests(World):
    def nav(self, url):
        self.login("tm")
        return self.client.get(url).context["nav_section"]

    def test_sections_and_pages(self):
        t = self.ticket()
        self.assertIsNone(self.nav(reverse("dashboard:home")))
        self.assertEqual(self.nav(reverse("tickets:ticket_detail", args=[t.pk])),
                         {"label": "Tickets", "url": reverse("tickets:ticket_list"), "is_index": False, "page": "Details"})
        self.assertEqual(self.nav(reverse("tickets:ticket_create"))["page"], "New")
        self.assertTrue(self.nav(reverse("vendors:contract_list"))["is_index"])
        self.assertEqual(self.nav(reverse("sla:calendar_list"))["label"], "Business calendars")
        self.assertEqual(self.nav(reverse("accounts:password_change"))["page"], "Change password")
        self.assertEqual(self.nav(reverse("reports:detail", args=["tickets"]))["label"], "Reports")

    def test_breadcrumb_markup(self):
        t = self.ticket()
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_detail", args=[t.pk])).content.decode()
        self.assertIn(f'<a href="{reverse("tickets:ticket_list")}">Tickets</a>', html)
        self.assertIn(f'<span aria-current="page">{t.number}</span>', html)       # the ticket page names the ticket


class DesignSystemFormTests(World):
    def test_labels_have_no_colon_and_errors_are_described(self):
        form = TicketFilterForm({"created_from": "2030-03-10", "created_to": "2030-03-01"}, user=self.tm)
        self.assertFalse(form.is_valid())
        self.assertNotIn(":</label>", str(form["q"].label_tag()))
        html = str(form["created_to"])
        self.assertIn('aria-invalid="true"', html)
        self.assertIn('aria-describedby="id_created_to_error"', html)

    def test_form_field_component_marks_required(self):
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_create")).content.decode()
        self.assertIn('<span class="tv-required" aria-hidden="true">*</span><span class="visually-hidden"> (required)</span>', html)

    def test_toasts(self):
        tpl = Template("{% extends 'layout/core.html' %}")
        from django.contrib.messages.storage.base import Message

        class Req:
            pass
        html = tpl.render(Context({"messages": [Message(msg.ERROR, "Broken"), Message(msg.SUCCESS, "Saved")]}))
        self.assertIn('tv-toast tv-toast-error" role="alert"', html)
        self.assertIn('data-bs-autohide="false"', html)
        self.assertIn('tv-toast tv-toast-success" role="status"', html)
        self.assertIn('data-bs-autohide="true"', html)


class TicketListRedesignTests(World):
    def test_page_size(self):
        for i in range(25):
            self.ticket(title=f"T{i}")
        self.login("tm")
        url = reverse("tickets:ticket_list")
        self.assertEqual(len(self.client.get(url).context["tickets"]), 20)
        self.assertEqual(len(self.client.get(url, {"per_page": 10}).context["tickets"]), 10)
        self.assertEqual(len(self.client.get(url, {"per_page": 50}).context["tickets"]), 25)
        self.assertEqual(self.client.get(url, {"per_page": 7}).context["per_page"], 20)     # not offered -> default
        self.assertEqual(self.client.get(url, {"per_page": "x"}).context["per_page"], 20)
        r = self.client.get(url, {"per_page": 10, "page": 2, "priority": "medium"})
        self.assertIn("per_page=10", r.context["querystring"])
        self.assertContains(r, 'name="per_page" value="10"')  # kept when filtering

    def test_date_range_and_department(self):
        old = self.ticket(title="Old")
        Ticket.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=40))
        self.ticket(title="New")
        other = make_user("other", "Requester")
        self.ticket(title="No dept", requester=other)
        self.login("tm")
        url = reverse("tickets:ticket_list")

        def titles(**params):
            return sorted(t.title for t in self.client.get(url, params).context["tickets"])
        today = timezone.localdate()
        self.assertEqual(titles(created_from=(today - timedelta(days=5)).isoformat()), ["New", "No dept"])
        self.assertEqual(titles(created_to=(today - timedelta(days=30)).isoformat()), ["Old"])
        self.assertEqual(titles(department=self.ops.pk), ["New", "Old"])
        r = self.client.get(url, {"created_from": "2030-03-10", "created_to": "2030-03-01"})
        self.assertContains(r, "The end date must be on or after the start date.")

    def test_filter_chips(self):
        self.ticket()
        self.login("tm")
        r = self.client.get(reverse("tickets:ticket_list"), {"priority": "high", "q": "post", "sort": "number"})
        chips = r.context["filter_chips"]
        self.assertEqual([(label, value) for label, value, _ in chips], [("Search", "post"), ("Priority", "High")])
        self.assertNotIn("priority=", chips[1][2])
        self.assertIn("q=post", chips[1][2])
        self.assertIn("sort=number", chips[1][2])
        self.assertContains(r, 'aria-label="Remove filter Priority: High"')
        self.assertContains(r, "Clear all")
        self.assertTrue(r.context["has_filters"])
        self.assertFalse(self.client.get(reverse("tickets:ticket_list")).context["has_filters"])

    def test_vendor_users_get_no_department_filter_or_column(self):
        t = self.ticket()
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=None, vendor=self.acme)
        self.login("v1")
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertNotIn("department", r.context["filter_form"].fields)
        self.assertNotContains(r, "Operations")
        self.assertNotContains(r, ">Vendor</th>")
        self.assertEqual(self.client.get(reverse("tickets:ticket_list"), {"department": self.ops.pk}).context["filter_chips"], [])

    def test_row_content_sla_due_and_actions(self):
        t = self.ticket(priority="critical")
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertIn("tv-prio tv-prio-critical", html)
        self.assertIn(">SLA · due</th>", html)
        self.assertIn("Due ", html)
        self.assertIn(f'aria-label="Actions for {t.number}"', html)
        self.assertIn(reverse("tickets:ticket_edit", args=[t.pk]), html)
        self.assertIn('aria-sort="descending"', html)                     # default sort: newest first
        self.login("req")
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertNotIn("SLA · due", html)
        self.assertNotIn(reverse("tickets:ticket_edit", args=[t.pk]), html)  # requesters cannot edit details

    def test_empty_states(self):
        self.login("tm")
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(r, "No tickets yet")
        self.assertContains(r, reverse("tickets:ticket_create"))
        r = self.client.get(reverse("tickets:ticket_list"), {"q": "zzz"})
        self.assertContains(r, "No tickets match your filters")
        self.assertContains(r, "Clear filters")


class SignInPageTests(World):
    def test_layout_and_accessibility(self):
        html = self.client.get(reverse("accounts:login") + "?next=/tickets/").content.decode()
        self.assertIn('class="tv-stub"', html)
        self.assertIn("<h1 class=\"tv-signin-title\">Sign in</h1>", html)
        self.assertIn('name="next" value="/tickets/"', html)
        self.assertIn('autocomplete="current-password"', html)
        self.assertIn('data-password-toggle="id_password"', html)
        self.assertIn('aria-label="Show password"', html)
        self.assertIn('data-caps-warning="capsHint"', html)
        self.assertIn("data-theme-toggle", html)
        self.assertNotIn("aria-invalid", html)

    def test_failed_sign_in_marks_fields(self):
        r = self.client.post(reverse("accounts:login"), {"username": "tm", "password": "wrong"})
        self.assertContains(r, "Invalid username or password")
        self.assertContains(r, 'role="alert"')
        self.assertContains(r, 'aria-invalid="true"', count=2)
        self.assertContains(r, 'value="tm"')

    def test_sign_in_still_works(self):
        r = self.client.post(reverse("accounts:login"), {"username": "tm", "password": PW, "next": "/tickets/"})
        self.assertRedirects(r, "/tickets/")


class DashboardRedesignTests(World):
    def test_pipeline_greeting_and_attention(self):
        from apps.dashboard import services as dash
        a = self.ticket(title="Open one")
        b = self.ticket(title="Done one")
        tservices.change_status(ticket=b, actor=self.tm, new_status="resolved", resolution="Fixed")
        data = dash.dashboard(self.tm)
        pipe = {s["value"]: (s["count"], s["pct"]) for s in data["pipeline"]}
        self.assertEqual(pipe["new"], (1, 50.0))
        self.assertEqual(pipe["resolved"], (1, 50.0))
        # approval statuses appear only when a vendor-raised ticket uses them
        self.assertEqual([s["value"] for s in data["pipeline"]],
                         [v for v, _ in Ticket.Status.choices if v not in ("approval", "rejected")])
        self.assertTrue(data["greeting"].startswith("Good ") and data["greeting"].endswith("Tina"))
        # requesters: their newest unresolved tickets
        req = dash.dashboard(self.req)
        self.assertEqual(req["attention_kind"], "open")
        self.assertEqual([r["ticket"].pk for r in req["attention"]], [a.pk])
        # staff with SLA access and a breached ticket: SLA list
        from apps.sla.models import TicketSLA
        TicketSLA.objects.filter(ticket=a).update(resolution_breached=True, resolution_breached_at=timezone.now())
        tm = dash.dashboard(self.tm)
        self.assertEqual(tm["attention_kind"], "sla")
        self.assertEqual(tm["attention"][0]["ticket"].pk, a.pk)

    def test_page(self):
        self.ticket()
        self.login("tm")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn("tv-pipeline-bar", html)
        self.assertIn(f'{reverse("tickets:ticket_list")}?status=new', html)
        self.assertIn("Latest open tickets", html)                 # nothing breached -> newest open tickets
        self.assertNotIn("0\xa0minutes ago", html)
        self.assertIn("just now", html)
        self.assertIn("Assigned to me", html)
        self.login("req")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn("Your open tickets", html)
        self.assertNotIn("SLA compliance", html)


class BrandingTests(World):
    def test_default_branding(self):
        self.login("tm")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn("<title>Dashboard | Titas Gas Ticketing System</title>", html)
        self.assertIn("img/titas-logo-128.png", html)
        self.assertIn('<span class="tv-brand-title">Titas Gas</span><span class="tv-brand-sub">Ticketing System</span>', html)
        self.assertIn("img/favicon.ico", html)
        self.assertNotIn("Service Desk", html)
        self.client.logout()
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertIn("Titas Gas Transmission and Distribution PLC logo", html)
        self.assertIn('<div class="tv-stub-app">Titas Gas Ticketing System</div>', html)

    def test_branding_comes_from_settings(self):
        from django.test import override_settings
        with override_settings(APP_NAME="Example Desk", APP_SHORT_NAME="Example", APP_TAGLINE="Desk", ORG_NAME="Example Org"):
            html = self.client.get(reverse("accounts:login")).content.decode()
            self.assertIn("<title>Sign in | Example Desk</title>", html)
            self.assertIn("Example Org", html)
            self.assertNotIn("Titas", html)

    def test_logo_files_exist(self):
        from django.contrib.staticfiles import finders
        for name in ("img/titas-logo.png", "img/titas-logo-128.png", "img/favicon.ico", "img/favicon-32.png", "img/apple-touch-icon.png"):
            self.assertIsNotNone(finders.find(name), name)

    def test_email_footer_names_the_app(self):
        from django.core import mail
        from apps.notifications import services as nservices
        from apps.notifications.models import EventType
        with self.captureOnCommitCallbacks(execute=True):
            nservices.notify(recipients=[self.tm], event_type=EventType.TICKET_ASSIGNED, title="TKT-1 assigned to you",
                             message="Assigned.", link="/tickets/1/")
        self.assertTrue(mail.outbox[-1].subject.startswith("[Titas Gas Ticketing] "))
        self.assertIn("Titas Gas Ticketing System", mail.outbox[-1].body)


class TicketDetailRedesignTests(World):
    def setUp(self):
        super().setUp()
        self.sup = make_user("sup", "Support Staff", first_name="Sam", last_name="Support")
        self.t = self.ticket(title="Export <b>times</b> out")
        tservices.add_comment(ticket=self.t, author=self.req, body="Still broken")
        tservices.add_comment(ticket=self.t, author=self.sup, body="Checking the logs", is_internal=True)
        tservices.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.sup, vendor=self.acme)

    def url(self):
        return reverse("tickets:ticket_detail", args=[self.t.pk])

    def test_activity_stream_for_staff(self):
        self.login("tm")
        r = self.client.get(self.url())
        kinds = [a["kind"] for a in r.context["activity"]]
        self.assertEqual(kinds[0], "event")                      # "created the ticket" comes first
        self.assertIn("note", kinds)
        self.assertEqual(r.context["activity_counts"], {"comments": 2, "events": kinds.count("event")})
        times = [a["at"] for a in r.context["activity"]]
        self.assertEqual(times, sorted(times))
        html = r.content.decode()
        self.assertIn("created the ticket", html)
        self.assertIn("assigned the ticket to <b>sup</b>", html)
        self.assertIn("set the vendor to <b>Acme Software</b>", html)
        self.assertIn("Internal note</span>", html)
        self.assertIn('data-activity-filter', html)
        self.assertIn('id="composer"', html)
        self.assertIn('data-show-for="resolved closed"', html)
        self.assertIn('id="assignPanel"', html)
        self.assertNotIn("<b>times</b>", html)                    # title is escaped everywhere
        self.assertIn("Export &lt;b&gt;times&lt;/b&gt; out", html)

    def test_requester_view_hides_internal_and_staff_controls(self):
        self.login("req")
        r = self.client.get(self.url())
        html = r.content.decode()
        self.assertNotIn("Checking the logs", html)
        self.assertNotIn("Internal note</span>", html)
        self.assertNotIn('name="is_internal"', html)
        self.assertNotIn('id="assignPanel"', html)
        self.assertEqual(r.context["activity_counts"]["comments"], 1)
        self.assertIn("Still broken", html)
        self.assertIn('<span class="tv-badge">Requester</span>', html)

    def test_history_event_sentences_escape_values(self):
        from apps.tickets.templatetags.ticket_tags import history_event
        h = tservices.record_history(self.t, self.tm, "priority", "Low", "<script>x</script>")
        ev = history_event(h)
        self.assertIn("&lt;script&gt;", str(ev["text"]))
        self.assertEqual(ev["icon"], "icon-pencil")
        sla = tservices.record_history(self.t, None, "sla", "", "Resolution SLA breached")
        self.assertEqual((history_event(sla)["icon"], history_event(sla)["tone"]), ("icon-alarm-clock", "danger"))
        st = tservices.record_history(self.t, self.tm, "status", "Open", "Resolved")
        self.assertIn("from <b>Open</b> to <b>Resolved</b>", str(history_event(st)["text"]))

    def test_closed_ticket_has_no_composer(self):
        tservices.change_status(ticket=self.t, actor=self.tm, new_status="closed", resolution="Done")
        self.login("tm")
        html = self.client.get(self.url()).content.decode()
        self.assertNotIn('id="composer"', html)
        self.assertIn("This ticket is closed. Reopen it to add comments.", html)
        self.assertIn("Resolution</h2>", html)


class TicketFormRedesignTests(World):
    def test_sections_and_labels(self):
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_create")).content.decode()
        for text in ("What's the problem?", "Classification", "Requester", "Attachment", "Create ticket", "Tips for a quick fix",
                     "Choose a category", "Can't find the right category?"):
            self.assertIn(text, html)
        self.login("req")
        html = self.client.get(reverse("tickets:ticket_create")).content.decode()
        self.assertNotIn('<legend class="tv-form-section-title">Requester</legend>', html)
        self.assertNotIn("Can't find the right category?", html)

    def test_edit_page(self):
        t = self.ticket()
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_edit", args=[t.pk])).content.decode()
        self.assertIn("Edit ticket", html)
        self.assertIn("Save changes", html)
        self.assertIn(f'<a href="{reverse("tickets:ticket_detail", args=[t.pk])}">{t.number}</a>', html)
        self.assertNotIn("Create ticket", html)

    def test_validation_errors_are_shown_inline(self):
        self.login("tm")
        r = self.client.post(reverse("tickets:ticket_create"), {"priority": "medium"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'class="tv-field-error"', count=3)
        self.assertContains(r, 'aria-invalid="true"')


class AssetVersionTests(World):
    def test_css_and_js_links_carry_a_content_fingerprint(self):
        import re
        self.login("tm")
        html = self.client.get(reverse("tickets:ticket_create")).content.decode()
        for path in ("css/app.css", "js/app.js", "js/tickets.js", "js/theme-init.js", "vendor/lucide/lucide.css"):
            self.assertRegex(html, re.escape(f"/static/{path}?v=") + r"[0-9a-f]{10}", path)
        self.assertIn("data-dropzone", html)
        self.assertIn(">New category", html)

    def test_fingerprint_changes_with_content(self):
        from apps.dashboard.templatetags.shell_tags import _fingerprint
        import tempfile, os
        with tempfile.NamedTemporaryFile("w", suffix=".css", delete=False) as fh:
            fh.write("a{}")
        first = _fingerprint(fh.name, 1)
        with open(fh.name, "w") as f2:
            f2.write("b{}")
        self.assertNotEqual(first, _fingerprint(fh.name, 2))
        os.unlink(fh.name)


# ===================================================================== stage 3: incidents, SLA, reports
from apps.incidents import services as iservices  # noqa: E402
from apps.incidents.models import IncidentUpdate  # noqa: E402
from apps.incidents.templatetags import incident_tags  # noqa: E402
from apps.sla.models import SLACalendar, SLAHoliday, SLAPolicy  # noqa: E402


class IncidentListStage3Tests(World):
    def setUp(self):
        super().setUp()
        for n in range(3):
            iservices.declare_incident(actor=self.tm, title=f"Outage {n}", description="d", severity="sev1" if n == 0 else "sev3")
        self.login("tm")

    def test_severity_badges_have_icon_and_text(self):
        r = self.client.get(reverse("incidents:incident_list"))
        self.assertContains(r, 'class="tv-badge tv-sev tv-sev-sev1"')
        self.assertContains(r, "icon-octagon-alert")
        self.assertContains(r, "tv-sev-kpi tv-sev-sev1 is-hot")  # active SEV1 highlights its tile
        self.assertContains(r, "tv-live-dot")

    def test_filter_chips_and_rows_per_page(self):
        r = self.client.get(reverse("incidents:incident_list"), {"severity": "sev3", "per_page": "10"})
        self.assertEqual(r.context["per_page"], 10)
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Severity"])
        self.assertEqual(len(r.context["incidents"]), 2)
        self.assertEqual(self.client.get(reverse("incidents:incident_list"), {"per_page": "999"}).context["per_page"], 20)

    def test_filter_chip_removal_link_keeps_other_filters(self):
        r = self.client.get(reverse("incidents:incident_list"), {"severity": "sev3", "q": "Outage"})
        chips = dict((label, url) for label, _, url in r.context["filter_chips"])
        self.assertIn("q=Outage", chips["Severity"])
        self.assertNotIn("severity", chips["Severity"])


class IncidentDetailStage3Tests(World):
    def setUp(self):
        super().setUp()
        self.sup = make_user("sup", "Support Staff", first_name="Sam", last_name="Support")
        self.t = self.ticket()
        self.i = iservices.declare_incident(actor=self.tm, title="Metering portal down", description="502 errors", severity="sev1",
                                            impact="All field offices", tickets=[self.t])
        iservices.add_update(incident=self.i, author=self.tm, message="Vendor engaged <b>now</b>")
        self.url = reverse("incidents:incident_detail", args=[self.i.pk])

    def test_record_page_layout(self):
        self.login("tm")
        r = self.client.get(self.url)
        for text in ('class="tv-stream"', 'id="activity"', "data-activity-filter", "data-status-form", 'id="composer"',
                     "tv-impact", "Take ownership", 'aria-label="Incident details and actions"', "Running for"):
            self.assertContains(r, text)
        self.assertContains(r, "Vendor engaged &lt;b&gt;now&lt;/b&gt;")  # update text is escaped
        self.assertEqual(r.context["update_counts"], {"updates": 1, "changes": 2})  # declared + linked ticket

    def test_read_only_viewer_sees_no_forms(self):
        make_user("aud", "Auditor")
        self.login("aud")
        r = self.client.get(self.url)
        self.assertNotContains(r, 'id="composer"')
        self.assertNotContains(r, "data-status-form")
        self.assertNotContains(r, "Take ownership")
        self.assertNotContains(r, reverse("incidents:incident_unlink", args=[self.i.pk, self.t.pk]))

    def test_closed_incident_explains_read_only(self):
        iservices.change_status(incident=self.i, actor=self.tm, new_status="resolved", resolution_notes="Fixed", root_cause="Cert")
        iservices.change_status(incident=self.i, actor=self.tm, new_status="closed")
        self.login("tm")
        self.assertContains(self.client.get(self.url), "This incident is closed. Reopen it to add updates.")

    def test_timeline_sentences_are_escaped(self):
        u = IncidentUpdate(kind="change", field="vendor", old_value="", new_value="<script>x</script>")
        text = str(incident_tags.incident_event(u)["text"])
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        status = incident_tags.incident_event(IncidentUpdate(kind="change", field="status", old_value="Identified", new_value="Resolved"))
        self.assertEqual(status["tone"], "ok")

    def test_severity_helpers(self):
        self.assertEqual(incident_tags.sev_code("SEV2 - High"), "SEV2")
        self.assertEqual(incident_tags.sev_name("SEV2 - High"), "High")
        self.assertEqual(len(set(incident_tags.SEVERITY_ICON.values())), 4)  # a distinct shape per severity


class IncidentFormStage3Tests(World):
    def test_declare_form_has_severity_picker_and_sections(self):
        self.login("tm")
        r = self.client.get(reverse("incidents:incident_create"))
        self.assertContains(r, 'role="radiogroup"')
        self.assertContains(r, 'value="sev3" checked', html=False)
        for text in ("What is happening?", "Scope and timing", "Response", "Declare incident", "Before you declare"):
            self.assertContains(r, text)

    def test_missing_severity_shows_error_next_to_picker(self):
        self.login("tm")
        r = self.client.post(reverse("incidents:incident_create"), {"title": "X", "description": "Y", "started_at": "2030-01-01T10:00"})
        self.assertContains(r, "tv-sev-picker is-invalid")
        self.assertContains(r, 'id="id_severity_error"')

    def test_documentation_page_breadcrumb(self):
        i = iservices.declare_incident(actor=self.tm, title="Batch late", description="d", severity="sev3")
        self.login("tm")
        r = self.client.get(reverse("incidents:incident_document", args=[i.pk]))
        self.assertContains(r, "Save documentation")
        self.assertContains(r, reverse("incidents:incident_detail", args=[i.pk]))


class SLAStage3Tests(World):
    def setUp(self):
        super().setUp()
        self.adm = make_user("adm", "System Administrator")
        self.cal = SLACalendar.objects.get(name="Standard office hours")
        SLAHoliday.objects.create(calendar=self.cal, date=timezone.localdate() - timedelta(days=3), name="Old holiday")
        SLAHoliday.objects.create(calendar=self.cal, date=timezone.localdate() + timedelta(days=3), name="Coming holiday")
        self.login("adm")

    def test_overview_kpis_in_priority_order(self):
        r = self.client.get(reverse("sla:overview"), {"days": "7"})
        self.assertEqual([k for k, _, _ in r.context["kpis"]], ["breached", "at_risk", "running", "paused"])
        self.assertContains(r, 'href="?days=7" class="active" aria-current="page"', html=False)
        self.assertContains(r, reverse("reports:detail", args=["sla"]))

    def test_policy_pages(self):
        p = SLAPolicy.objects.filter(is_active=True).first()
        self.assertContains(self.client.get(reverse("sla:policy_list")), f'aria-label="Actions for {p.name}"')
        r = self.client.get(reverse("sla:policy_detail", args=[p.pk]))
        self.assertContains(r, "How the clock runs")
        self.assertContains(r, "tv-target-pair")
        self.assertNotContains(r, 'href="#"')  # no dummy calendar link

    def test_calendar_week_strip_and_past_holidays(self):
        r = self.client.get(reverse("sla:calendar_detail", args=[self.cal.pk]))
        self.assertContains(r, "Sunday: working day")
        self.assertContains(r, "Friday: day off")
        self.assertContains(r, "(past)")
        self.assertContains(r, "Coming holiday")

    def test_calendar_form_day_picker(self):
        r = self.client.get(reverse("sla:calendar_update", args=[self.cal.pk]))
        self.assertContains(r, 'class="tv-day-pick"')
        self.assertContains(r, "Working time")
        self.assertNotContains(r, "style=\"max-width")


class ReportsStage3Tests(World):
    def setUp(self):
        super().setUp()
        self.adm = make_user("adm", "System Administrator")

    def test_index_cards(self):
        self.login("adm")
        r = self.client.get(reverse("reports:index"))
        self.assertContains(r, "tv-report-grid")
        self.assertContains(r, reverse("reports:detail", args=["vendors"]))

    def test_report_page_export_menu_and_switcher(self):
        self.ticket()
        self.login("adm")
        r = self.client.get(reverse("reports:detail", args=["tickets"]))
        self.assertContains(r, "Other reports")
        self.assertContains(r, "Excel workbook (.xlsx)")
        self.assertContains(r, "tv-kpis-dense")
        self.assertContains(r, "Run report")

    def test_no_export_menu_without_permission(self):
        user = make_user("viewer")
        user.groups.add(Group.objects.create(name="Report readers"))
        from django.contrib.auth.models import Permission
        user.groups.first().permissions.add(Permission.objects.get(codename="view_ticket_reports"))
        self.login("viewer")
        r = self.client.get(reverse("reports:detail", args=["tickets"]))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Excel workbook")
        self.assertNotContains(r, "export=")


class MobileBreadcrumbCSSTests(TestCase):
    def test_middle_crumbs_hidden_on_phones(self):
        from pathlib import Path
        from django.conf import settings
        css = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text()
        self.assertIn(".tv-crumbs li:not(:first-child):not(:last-child) { display: none; }", css)
        self.assertIn(".table-responsive { position: relative; }", css)


# ===================================================================== stage 4: vendors, contracts, knowledge base
from apps.knowledge_base import services as kbservices  # noqa: E402
from apps.knowledge_base.models import KBCategory  # noqa: E402
from apps.vendors.models import VendorContact, VendorContract  # noqa: E402
from apps.vendors.templatetags import vendor_tags  # noqa: E402


class VendorStage4Tests(World):
    def setUp(self):
        super().setUp()
        self.adm = make_user("adm", "System Administrator")
        today = timezone.localdate()
        Vendor.objects.create(name="Delta Field Services", status="suspended")
        self.soon = VendorContract.objects.create(vendor=self.acme, contract_no="A-1", title="Maintenance", status="active",
                                                  start_date=today - timedelta(days=90), end_date=today + timedelta(days=10), value=1000)
        VendorContract.objects.create(vendor=self.acme, contract_no="A-0", title="Old support", status="active",
                                      start_date=today - timedelta(days=400), end_date=today - timedelta(days=5))
        VendorContract.objects.create(vendor=self.acme, contract_no="A-2", title="Renewal", status="draft",
                                      start_date=today + timedelta(days=11), end_date=today + timedelta(days=400))
        VendorContact.objects.create(vendor=self.acme, name="Rafiq Hasan", phone="+8801711000001", is_primary=True)
        self.login("adm")

    def test_vendor_list_status_views_chips_and_page_size(self):
        r = self.client.get(reverse("vendors:vendor_list"), {"status": "suspended", "per_page": "10"})
        self.assertEqual([v.name for v in r.context["vendors"]], ["Delta Field Services"])
        self.assertEqual(r.context["per_page"], 10)
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Status"])
        links = {value: (count, active) for value, _, count, _, active in r.context["status_links"]}
        self.assertEqual(links[""][0], 2)
        self.assertEqual(links["suspended"], (1, True))
        self.assertContains(r, 'aria-sort="ascending"')
        self.assertEqual(self.client.get(reverse("vendors:vendor_list"), {"per_page": "7"}).context["per_page"], 20)

    def test_vendor_record_page(self):
        r = self.client.get(reverse("vendors:vendor_detail", args=[self.acme.pk]))
        self.assertEqual(r.context["running_contracts"], 1)        # expired and draft contracts do not count
        self.assertEqual(r.context["next_end"], self.soon)
        for text in ('aria-label="Sections on this page"', 'id="contracts"', 'id="contacts"', "tel:+8801711000001",
                     "Ends in 10 days", "Profile", 'aria-label="Vendor profile"'):
            self.assertContains(r, text)

    def test_contract_list_summary_and_sorting(self):
        r = self.client.get(reverse("vendors:contract_list"), {"sort": "number"})
        self.assertEqual(r.context["summary"], {"active": 1, "expiring": 1, "expired": 1, "draft": 1})
        self.assertEqual([c.contract_no for c in r.context["contracts"]], ["A-0", "A-1", "A-2"])
        self.assertEqual(self.client.get(reverse("vendors:contract_list"), {"sort": "bogus"}).context["sort"], "-end")
        self.assertContains(r, "Ended")

    def test_contract_record_page_progress(self):
        r = self.client.get(reverse("vendors:contract_detail", args=[self.soon.pk]))
        self.assertContains(r, "% of the period has passed")
        self.assertEqual(vendor_tags.contract_progress(self.soon), 90)

    def test_sectioned_vendor_forms(self):
        r = self.client.get(reverse("vendors:contract_create", args=[self.acme.pk]))
        for text in ("Period and value", "Add contract", "Contract tips"):
            self.assertContains(r, text)
        self.assertNotContains(r, 'style="max-width')
        r = self.client.get(reverse("vendors:document_create", args=[self.acme.pk]))
        self.assertContains(r, "data-dropzone")
        self.assertContains(r, "Every download")

    def test_initials_accepts_plain_names(self):
        self.assertEqual(shell_tags.initials("Acme Software"), "AS")
        self.assertEqual(shell_tags.initials("acme"), "AC")


class KnowledgeBaseStage4Tests(World):
    def setUp(self):
        super().setUp()
        self.cat = KBCategory.objects.filter(parent__isnull=True).first()
        self.a = kbservices.create_article(actor=self.tm, title="Printer queue is stuck", article_type="troubleshooting", category=self.cat,
                                           summary="Nothing prints.", body="1. Stop the spooler", tags="printer, queue", audience="everyone")
        kbservices.change_status(article=self.a, actor=self.tm, new_status="published")

    def test_list_hero_chips_and_sort_menu(self):
        self.login("tm")
        r = self.client.get(reverse("kb:article_list"), {"category": self.cat.pk})
        self.assertContains(r, 'role="search"')
        self.assertEqual(r.context["active_category_id"], self.cat.pk)
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Category"])
        self.assertContains(r, "Recently updated")
        self.assertContains(r, "tv-kb-troubleshooting")

    def test_article_page_reading_layout(self):
        self.login("req")
        r = self.client.get(reverse("kb:article_detail", args=[self.a.pk]))
        for text in ("tv-article-lead", "Was this article helpful?", 'aria-label="Article details"', "Everyone signed in"):
            self.assertContains(r, text)
        self.assertNotContains(r, "data-status-form")  # requesters cannot publish

    def test_editor_has_formatting_guide(self):
        self.login("tm")
        r = self.client.get(reverse("kb:article_create"))
        for text in ("What is it about?", "Audience and upkeep", "Save draft", "Formatting", "HTML is not allowed"):
            self.assertContains(r, text)

    def test_history_timeline(self):
        self.login("tm")
        r = self.client.get(reverse("kb:article_history", args=[self.a.pk]))
        self.assertContains(r, "tv-versions")
        self.assertContains(r, "Current")

    def test_helpful_percentage(self):
        from apps.knowledge_base.templatetags.kb_tags import helpful_pct
        self.assertEqual(helpful_pct(3, 1), 75)
        self.assertEqual(helpful_pct(0, 0), "")


class FormFieldHideLabelTests(TestCase):
    def test_hidden_label_stays_for_screen_readers(self):
        from django import forms as djforms
        from django.template.loader import render_to_string

        class F(djforms.Form):
            notes = djforms.CharField()

        html = render_to_string("components/form_field.html", {"field": F()["notes"], "hide_label": True})
        self.assertIn('class="form-label visually-hidden"', html)
        self.assertIn("Notes", html)


# ===================================================================== stage 5: administration, audit, notifications, profile
from apps.audit_logs.models import LoginHistory  # noqa: E402
from apps.audit_logs.templatetags import audit_tags  # noqa: E402
from apps.notifications.models import Notification  # noqa: E402
from apps.notifications.templatetags import notification_tags  # noqa: E402


class AdministrationStage5Tests(World):
    def setUp(self):
        super().setUp()
        self.adm = make_user("adm", "System Administrator", first_name="Ada", last_name="Admin")
        make_user("gone", "Requester", is_active=False)
        self.login("adm")

    def test_user_list_status_views_chips_and_page_size(self):
        r = self.client.get(reverse("accounts:user_list"), {"status": "inactive", "per_page": "10"})
        self.assertEqual([u.username for u in r.context["users"]], ["gone"])
        self.assertEqual(r.context["per_page"], 10)
        links = {v: (count, active) for v, _, count, _, active in r.context["status_links"]}
        self.assertEqual(links["inactive"], (1, True))
        r = self.client.get(reverse("accounts:user_list"), {"department": self.ops.pk})
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Department"])
        self.assertContains(r, 'aria-label="Remove filter Department: Operations"')

    def test_user_form_role_cards_and_password_toggle(self):
        r = self.client.get(reverse("accounts:user_create"))
        self.assertContains(r, "tv-role-picker")
        self.assertContains(r, "Works on assigned tickets.")          # role description shown next to the role
        self.assertContains(r, 'data-password-toggle="id_password1"')
        self.assertContains(r, 'id="id_password1_caps"')

    def test_user_record_page(self):
        r = self.client.get(reverse("accounts:user_detail", args=[self.tm.pk]))
        for text in ("Edit user", "Employee information", 'aria-label="User details"', "Recent activity"):
            self.assertContains(r, text)

    def test_role_pages(self):
        from django.contrib.auth.models import Group
        r = self.client.get(reverse("accounts:role_list"))
        self.assertContains(r, "tv-role-card")
        g = Group.objects.get(name="System Administrator")
        r = self.client.get(reverse("accounts:role_detail", args=[g.pk]))
        self.assertContains(r, "Users &amp; departments")             # permissions grouped by readable module name
        self.assertEqual(shell_tags.module_name("knowledge_base"), "Knowledge base")
        self.assertEqual(shell_tags.module_name("custom_app"), "Custom app")

    def test_department_and_category_pages(self):
        r = self.client.get(reverse("accounts:department_list"), {"q": "Oper"})
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Search"])
        r = self.client.get(reverse("accounts:department_create"))
        self.assertContains(r, "Sub-departments roll up in reports")
        self.assertNotContains(r, 'style="max-width')
        r = self.client.get(reverse("tickets:category_list"))
        self.assertContains(r, "tv-cat-child")
        self.assertNotContains(self.client.get(reverse("tickets:category_create")), 'style="max-width')


class AuditStage5Tests(World):
    def setUp(self):
        super().setUp()
        make_user("adm", "System Administrator")
        LoginHistory.objects.create(event="login_failed", username_attempted="mallory")
        from apps.audit_logs.services import log_action
        self.entry = log_action(actor=self.tm, action="create", obj=self.acme, changes={"name": [None, "Acme Software"], "notes": ["", ""]})
        self.login("adm")

    def test_audit_list_tabs_chips_and_badges(self):
        r = self.client.get(reverse("audit_logs:log_list"), {"action": "create"})
        self.assertContains(r, 'aria-label="Audit records"')
        self.assertEqual([c[0] for c in r.context["filter_chips"]], ["Action"])
        self.assertContains(r, "tv-badge-done")
        self.assertEqual(r.context["per_page"], 25)

    def test_login_history_failed_callout(self):
        r = self.client.get(reverse("audit_logs:login_list"))
        self.assertEqual(r.context["failed_24h"], 1)
        self.assertContains(r, "failed sign-in")
        self.assertContains(r, "icon-shield-x")

    def test_detail_diff_marks_before_and_after(self):
        r = self.client.get(reverse("audit_logs:log_detail", args=[self.entry.pk]))
        self.assertContains(r, "Audit entries cannot be changed or deleted")
        self.assertContains(r, '<span class="tv-diff-new"><span class="visually-hidden">After: </span>Acme Software</span>', html=False)
        self.assertNotContains(r, "tv-diff-old")                    # empty values are shown as a plain dash

    def test_action_helpers(self):
        self.assertEqual(audit_tags.audit_kind("delete"), "danger")
        self.assertEqual(audit_tags.audit_icon("unknown"), "icon-dot")
        self.assertEqual(audit_tags.login_kind("login_failed"), "danger")


class NotificationsStage5Tests(World):
    def setUp(self):
        super().setUp()
        Notification.objects.create(recipient=self.tm, event_type="sla_breach", title="TKT-1 breached", message="Resolution target missed")
        Notification.objects.create(recipient=self.tm, event_type="ticket_comment", title="TKT-2 comment", is_read=True)
        self.login("tm")

    def test_grouped_by_day_with_unread_marker(self):
        r = self.client.get(reverse("notifications:list"))
        self.assertContains(r, ">Today<", html=False)
        self.assertContains(r, "tv-notif is-unread")
        self.assertContains(r, "Unread: ")
        self.assertContains(r, "icon-alarm-clock-off")

    def test_unread_view_empty_state(self):
        Notification.objects.filter(recipient=self.tm).update(is_read=True)
        self.assertContains(self.client.get(reverse("notifications:list"), {"unread": "1"}), "all caught up")

    def test_day_label(self):
        from django.utils import timezone as tz
        self.assertEqual(notification_tags.day_label(tz.now()), "Today")
        self.assertEqual(notification_tags.day_label(tz.now() - timedelta(days=1)), "Yesterday")

    def test_settings_and_profile(self):
        r = self.client.get(reverse("notifications:settings"))
        self.assertContains(r, "What emails contain")
        r = self.client.get(reverse("accounts:profile"))
        self.assertContains(r, "Contact details")
        r = self.client.get(reverse("accounts:password_change"))
        self.assertContains(r, 'data-password-toggle="id_old_password"')


class ErrorPageStage5Tests(World):
    def test_404_page(self):
        self.login("req")
        r = self.client.get("/no-such-page/")
        self.assertEqual(r.status_code, 404)
        self.assertContains(r, "Page not found", status_code=404)
        self.assertContains(r, "Error 404", status_code=404)
