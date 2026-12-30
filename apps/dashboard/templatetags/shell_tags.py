"""Application shell: sidebar navigation (permission-filtered) and small helpers for the top bar.

The navigation is defined once here; `layout/base.html` renders it with `{% sidebar_nav %}`.
Visibility rules are the same as the former hand-written sidebar (see tests/test_phase1, test_phase6, test_phase9).
"""
import hashlib
import os
from functools import lru_cache

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import conditional_escape
from django.utils.safestring import mark_safe
from django.utils.timesince import timesince

register = template.Library()


def _any(user, *perms):
    return any(user.has_perm(p) for p in perms)


def _groups(request):
    user = request.user
    match = request.resolver_match
    vn = match.view_name if match else ""
    ns = match.namespace if match else ""
    scope = request.GET.get("scope", "")
    vendor_user = bool(getattr(user, "vendor_id", None))

    def item(label, url_name, icon, active, perm=True, query=""):
        if not perm:
            return None
        return {"label": label, "url": reverse(url_name) + query, "icon": icon, "active": bool(active)}

    groups = [{"key": "main", "label": "", "items": [
        item("Dashboard", "dashboard:home", "icon-layout-dashboard", ns == "dashboard")]}]
    if _any(user, "tickets.view_ticket", "tickets.add_ticket"):
        groups.append({"key": "tickets", "label": "Tickets", "items": [
            item("Tickets", "tickets:ticket_list", "icon-ticket", "tickets:ticket" in vn and "create" not in vn and scope != "mine",
                 user.has_perm("tickets.view_ticket")),
            item("My tickets", "tickets:ticket_list", "icon-user-check", vn == "tickets:ticket_list" and scope == "mine",
                 user.has_perm("tickets.view_ticket"), "?scope=mine"),
            item("New ticket", "tickets:ticket_create", "icon-circle-plus", vn == "tickets:ticket_create", user.has_perm("tickets.add_ticket")),
        ]})
    if _any(user, "knowledge_base.view_kbarticle", "knowledge_base.add_kbarticle"):
        groups.append({"key": "kb", "label": "Knowledge base", "items": [
            item("Articles", "kb:article_list", "icon-book-open-text", "kb:article" in vn and vn != "kb:article_create",
                 user.has_perm("knowledge_base.view_kbarticle")),
            item("Write article", "kb:article_create", "icon-square-pen", vn == "kb:article_create", user.has_perm("knowledge_base.add_kbarticle")),
            item("KB categories", "kb:category_list", "icon-bookmark", "kb:category" in vn, user.has_perm("knowledge_base.view_kbcategory")),
        ]})
    if _any(user, "incidents.view_incident", "incidents.add_incident"):
        groups.append({"key": "incidents", "label": "Incidents", "items": [
            item("Incidents", "incidents:incident_list", "icon-octagon-alert", "incidents:incident" in vn and "create" not in vn,
                 user.has_perm("incidents.view_incident")),
            item("Declare incident", "incidents:incident_create", "icon-circle-plus", vn == "incidents:incident_create",
                 user.has_perm("incidents.add_incident")),
        ]})
    if user.has_perm("sla.view_slapolicy"):
        groups.append({"key": "sla", "label": "Service levels", "items": [
            item("SLA overview", "sla:overview", "icon-gauge", vn == "sla:overview"),
            item("SLA policies", "sla:policy_list", "icon-sliders-horizontal", "sla:policy" in vn or "sla:rule" in vn),
            item("Business calendars", "sla:calendar_list", "icon-calendar-range", "sla:calendar" in vn or "sla:holiday" in vn,
                 user.has_perm("sla.view_slacalendar")),
        ]})
    if not vendor_user and _any(user, "reports.view_ticket_reports", "reports.view_vendor_reports", "reports.view_sla_reports"):
        groups.append({"key": "reports", "label": "Reports", "items": [
            item("Reports", "reports:index", "icon-chart-column", ns == "reports")]})
    if _any(user, "vendors.view_vendor", "vendors.view_vendorcontract"):
        vendor_pages = vn in ("vendors:vendor_list", "vendors:vendor_detail", "vendors:vendor_create", "vendors:vendor_update") or \
            (ns == "vendors" and any(k in vn for k in ("contact", "service", "document")))
        groups.append({"key": "vendors", "label": "Vendors", "items": [
            item("Vendors", "vendors:vendor_list", "icon-building-2", vendor_pages, user.has_perm("vendors.view_vendor")),
            item("Contracts", "vendors:contract_list", "icon-file-text", "vendors:contract" in vn, user.has_perm("vendors.view_vendorcontract")),
        ]})
    if _any(user, "accounts.view_user", "accounts.view_department", "auth.view_group", "tickets.view_category",
            "audit_logs.view_auditlog", "audit_logs.view_loginhistory", "operations.view_systemstatus"):
        groups.append({"key": "admin", "label": "Administration", "items": [
            item("Users", "accounts:user_list", "icon-users", "accounts:user_" in vn, user.has_perm("accounts.view_user")),
            item("Departments", "accounts:department_list", "icon-network", "accounts:department_" in vn, user.has_perm("accounts.view_department")),
            item("Roles", "accounts:role_list", "icon-shield-check", "accounts:role_" in vn, user.has_perm("auth.view_group")),
            item("Ticket categories", "tickets:category_list", "icon-tags", "tickets:category" in vn, user.has_perm("tickets.view_category")),
            item("Audit log", "audit_logs:log_list", "icon-scroll-text", "audit_logs:log_" in vn, user.has_perm("audit_logs.view_auditlog")),
            item("Login history", "audit_logs:login_list", "icon-log-in", "audit_logs:login_" in vn, user.has_perm("audit_logs.view_loginhistory")),
            item("System status", "operations:status", "icon-activity", vn.startswith("operations:"), user.has_perm("operations.view_systemstatus")),
        ]})
    for g in groups:
        g["items"] = [i for i in g["items"] if i]
        g["active"] = any(i["active"] for i in g["items"])
    return [g for g in groups if g["items"]]


@register.inclusion_tag("layout/_sidebar_nav.html", takes_context=True)
def sidebar_nav(context):
    return {"groups": _groups(context["request"])}


@register.simple_tag(takes_context=True)
def palette_data(context):
    """Command palette (Ctrl+K, UI/UX audit M6): the same permission-filtered pages as the sidebar, the user-menu
    pages and the searches the user may run. Rendered with json_script; nothing the user cannot open is listed."""
    request = context["request"]
    user = request.user
    items = [{"label": i["label"], "url": i["url"], "icon": i["icon"], "section": g["label"] or "Go to"}
             for g in _groups(request) for i in g["items"]]
    items += [{"label": label, "url": reverse(name), "icon": icon, "section": "Your account"} for label, name, icon in (
        ("Notifications", "notifications:list", "icon-bell"), ("Notification settings", "notifications:settings", "icon-sliders-horizontal"),
        ("My profile", "accounts:profile", "icon-user"), ("Change password", "accounts:password_change", "icon-key-round"))]
    search = {}
    if user.has_perm("tickets.view_ticket"):
        search["tickets"] = reverse("tickets:ticket_list")
    if user.has_perm("incidents.view_incident"):
        search["incidents"] = reverse("incidents:incident_list")
    if user.has_perm("knowledge_base.view_kbarticle"):
        search["kb"] = reverse("kb:article_list")
    return {"items": items, "search": search}


@register.filter
def initials(user):
    """Two-letter avatar initials from a user's name (falls back to the username) or from a plain name string."""
    if isinstance(user, str):
        name = user.strip() or "?"
    else:
        name = (user.get_full_name() or user.get_username() or "?").strip()
    parts = [p for p in name.replace(".", " ").replace("_", " ").split() if p]
    letters = (parts[0][0] + parts[-1][0]) if len(parts) > 1 else name[:2]
    return letters.upper()


@register.filter
def email_wrap(address):
    """E-mail address with line-break opportunities after "@" and before each "." of the domain (UI/UX audit L6), so a
    narrow panel wraps "name@ / example. / test" instead of breaking in the middle of a word. Escaped; empty stays empty."""
    address = str(address or "")
    if not address:
        return ""
    local, at, domain = address.partition("@")
    parts = [conditional_escape(local)]
    if at:
        parts.append("@<wbr>" + "<wbr>.".join(conditional_escape(d) for d in domain.split(".")))
    return mark_safe('<span class="tv-email">' + "".join(parts) + "</span>")


# Legal-form words skipped by org_initials ("Demo Softworks Ltd" -> "DS", "Sample Networks (Pvt.) Ltd." -> "SN").
ORG_SUFFIXES = {"ltd", "limited", "plc", "inc", "incorporated", "co", "corp", "corporation", "company", "llc", "llp",
                "pvt", "private", "pte", "gmbh", "ag", "sa", "bv", "&"}


@register.filter
def org_initials(name):
    """Two-letter mark for an organisation: like `initials`, but trailing legal-form words (Ltd, PLC, Inc, Co, Pvt ...)
    are ignored (UI/UX audit L5). A name made only of such words keeps them."""
    words = [w.strip("().,") for w in str(name or "").split()]
    words = [w for w in words if w]
    while len(words) > 1 and words[-1].lower() in ORG_SUFFIXES:
        words.pop()
    return initials(" ".join(words) or "?")


@register.filter
def role_names(user):
    return ", ".join(user.groups.order_by("name").values_list("name", flat=True)) or ("Administrator" if user.is_superuser else "")


@register.filter
def role_list(user):
    """Role names as a list (account menu chips); superusers without roles show "Administrator"."""
    return list(user.groups.order_by("name").values_list("name", flat=True)) or (["Administrator"] if user.is_superuser else [])


@register.filter
def ago(value):
    """Short relative time: "3 days ago" (largest unit only)."""
    if not value:
        return ""
    from django.utils import timezone
    if (timezone.now() - value).total_seconds() < 60:
        return "just now"
    return f"{timesince(value, depth=1)} ago"


@lru_cache(maxsize=256)
def _fingerprint(path, mtime):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:10]


@register.simple_tag
def asset(path):
    """Static URL with a content fingerprint (`app.css?v=1a2b3c4d5e`), so browsers never keep an outdated CSS/JS file."""
    url = static(path)
    found = finders.find(path)
    if not found:
        return url
    return f"{url}?v={_fingerprint(found, os.path.getmtime(found))}"


@register.filter
def role_description(name):
    """Plain-language description of a default role (empty for custom roles)."""
    from apps.accounts.roles import ROLE_DESCRIPTIONS

    return ROLE_DESCRIPTIONS.get(str(name), "")


MODULE_NAMES = {"accounts": "Users & departments", "auth": "Roles", "audit_logs": "Audit log", "tickets": "Tickets",
                "vendors": "Vendors & contracts", "notifications": "Notifications", "sla": "Service levels (SLA)",
                "incidents": "Incidents", "knowledge_base": "Knowledge base", "reports": "Reports", "dashboard": "Dashboard",
                "operations": "Operations (jobs, system status)"}


@register.filter
def has_required(form):
    """True when a visible field of the form must be filled in (components/required_note.html)."""
    return any(f.field.required for f in form.visible_fields()) if form else False


@register.filter
def form_error_count(form):
    """Number of problems in a bound form: each field error plus each form-wide error (error summary, audit M2)."""
    return sum(len(errors) for errors in form.errors.values())


@register.filter
def module_name(app_label):
    """Readable module name for an app label (used to group permissions)."""
    return MODULE_NAMES.get(app_label, str(app_label).replace("_", " ").capitalize())


@register.simple_tag
def brand(name="APP_SHORT_NAME"):
    """Branding value from settings for pages rendered without context processors (500/400/CSRF error pages)."""
    from django.conf import settings

    return getattr(settings, name, "") if name in {"APP_NAME", "APP_SHORT_NAME", "ORG_NAME"} else ""


@register.filter
def page_window(page_obj, each_side=1):
    """Page numbers for the pagination component (visual refinement phase 3): first, last, the current page and
    `each_side` pages around it; None marks a gap (shown as an ellipsis). 1 2 [3] 4 ... 9 - never more than 7 entries."""
    try:
        current, last = int(page_obj.number), int(page_obj.paginator.num_pages)
        each_side = int(each_side)
    except (AttributeError, TypeError, ValueError):
        return []
    lo, hi = max(1, current - each_side), min(last, current + each_side)
    if lo <= 3:  # no gap of a single page at the start
        lo = 1
    if hi >= last - 2:
        hi = last
    pages = []
    if lo > 1:
        pages += [1, None]
    pages += list(range(lo, hi + 1))
    if hi < last:
        pages += [None, last]
    return pages


@register.filter
def or_dash(value):
    """Visual refinement phase 5: the value, or the muted placeholder every page uses for "no value"
    (`<span class="text-secondary">—</span>`, the same as the hand-written ones). Replaces `|default:"—"`, which printed the
    dash in full text colour so sparse columns looked busy."""
    if value in (None, "") or value is False:
        return mark_safe('<span class="text-secondary">—</span>')
    return conditional_escape(value)
