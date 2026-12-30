"""Shell context: the current navigation section for the default breadcrumbs.

Pages can always override `{% block breadcrumbs %}`; this gives every page a sensible default
(Home / Section / Page) without each template repeating it.
"""
from django.conf import settings
from django.urls import NoReverseMatch, reverse

# (namespace, url-name prefix) -> (section label, index url name). Longest prefix wins.
SECTIONS = {
    ("tickets", "ticket"): ("Tickets", "tickets:ticket_list"),
    ("tickets", "category"): ("Ticket categories", "tickets:category_list"),
    ("tickets", "attachment"): ("Tickets", "tickets:ticket_list"),
    ("kb", "article"): ("Knowledge base", "kb:article_list"),
    ("kb", "ticket"): ("Knowledge base", "kb:article_list"),
    ("kb", "category"): ("KB categories", "kb:category_list"),
    ("incidents", ""): ("Incidents", "incidents:incident_list"),
    ("sla", "overview"): ("SLA overview", "sla:overview"),
    ("sla", "run"): ("SLA overview", "sla:overview"),
    ("sla", "policy"): ("SLA policies", "sla:policy_list"),
    ("sla", "rule"): ("SLA policies", "sla:policy_list"),
    ("sla", "calendar"): ("Business calendars", "sla:calendar_list"),
    ("sla", "holiday"): ("Business calendars", "sla:calendar_list"),
    ("reports", ""): ("Reports", "reports:index"),
    ("vendors", "contract"): ("Contracts", "vendors:contract_list"),
    ("vendors", ""): ("Vendors", "vendors:vendor_list"),
    ("accounts", "user"): ("Users", "accounts:user_list"),
    ("accounts", "department"): ("Departments", "accounts:department_list"),
    ("accounts", "role"): ("Roles", "accounts:role_list"),
    ("accounts", "profile"): ("My profile", "accounts:profile"),
    ("accounts", "password"): ("My profile", "accounts:profile"),
    ("audit_logs", "log"): ("Audit log", "audit_logs:log_list"),
    ("audit_logs", "login"): ("Login history", "audit_logs:login_list"),
    ("notifications", "settings"): ("Notifications", "notifications:list"),
    ("notifications", ""): ("Notifications", "notifications:list"),
    ("operations", ""): ("System status", "operations:status"),
}
# what "New" creates, for sections whose templates use the default path ("Ticket categories > New category")
NEW_LABELS = {("tickets", "category"): "New category", ("kb", "category"): "New category", ("sla", "policy"): "New policy",
              ("sla", "rule"): "New rule", ("sla", "calendar"): "New calendar", ("accounts", "department"): "New department"}
PAGE_LABELS = (("_create", "New"), ("_new", "New"), ("_update", "Edit"), ("_edit", "Edit"), ("_detail", "Details"),
               ("_history", "History"), ("_revision", "Version"), ("password_change", "Change password"),
               ("settings", "Settings"), ("detail", "Report"))


def navigation(request):
    match = getattr(request, "resolver_match", None)
    if not match or not match.namespace or match.namespace == "dashboard":
        return {"nav_section": None}
    best = None
    for (ns, prefix), value in SECTIONS.items():
        if ns == match.namespace and match.url_name.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, value)
    if best is None:
        return {"nav_section": None}
    label, index_name = best[1]
    try:
        url = reverse(index_name)
    except NoReverseMatch:
        url = ""
    is_index = match.view_name == index_name
    page = ""
    if not is_index:
        page = next((text for suffix, text in PAGE_LABELS if match.url_name.endswith(suffix)), "")
        if page == "New":
            page = NEW_LABELS.get((match.namespace, best[0]), page)
    return {"nav_section": {"label": label, "url": url, "is_index": is_index, "page": page}}


def branding(request):
    """Product and organisation names for templates (configured in settings / .env)."""
    return {"APP_NAME": settings.APP_NAME, "APP_SHORT_NAME": settings.APP_SHORT_NAME,
            "APP_TAGLINE": settings.APP_TAGLINE, "ORG_NAME": settings.ORG_NAME}
