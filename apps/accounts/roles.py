"""Default roles (Groups): descriptions, and the name of the role used for vendor staff.

Custom roles (Dec 2026) are ordinary Groups created on the *New role* page; they have no description here.
Every role is for one kind of user (RoleProfile.audience, Dec 2026): internal organisation users or vendor users.
"""

VENDOR_USER_ROLE = "Vendor User"

ROLE_DESCRIPTIONS = {
    "System Administrator": "Full control of users, departments and roles. Receives every new administrative permission.",
    "Ticket Manager": "Oversees tickets and assignments; can see staff and departments.",
    "Support Staff": "Works on assigned tickets.",
    "Vendor Manager": "Manages vendors, contracts and vendor performance.",
    "Requester": "End user who raises and follows their own requests.",
    "Auditor": "Read-only access for review and audit.",
    "Vendor User": "Staff of an external vendor. Sees only their vendor's tickets, raises tickets that need approval, can comment, update progress and mark work resolved (cannot close or reopen). Knowledge base: reads articles for all signed-in users, writes drafts (staff review and publish them) and links articles to their tickets. Incidents: views their vendor's incidents and posts updates on the timeline (no other changes).",
}

DEFAULT_ROLE_NAMES = tuple(ROLE_DESCRIPTIONS)

# Modules whose permissions can go into a custom role, in the order they are listed on the New role page.
# Django internals (admin, contenttypes, sessions, auth permissions/users) are never offered.
ROLE_PERMISSION_MODULES = ("tickets", "sla", "incidents", "knowledge_base", "vendors", "reports", "dashboard",
                           "notifications", "accounts", "auth", "audit_logs", "operations")
ROLE_NAME_MAX_LENGTH = 80

# Who a role is for (Dec 2026). Users are internal organisation staff (no vendor) or vendor users (vendor set); each
# can only hold roles for their kind. Default roles: only "Vendor User" is a vendor role.
AUDIENCE_INTERNAL = "internal"
AUDIENCE_VENDOR = "vendor"
VENDOR_DEFAULT_ROLES = (VENDOR_USER_ROLE,)

# Custom roles for vendor users may use every permission of these modules (Tickets, Incidents, Knowledge base; owner
# request Dec 2026). The fixed vendor rules are enforced in code on `User.vendor`, whatever the role holds: vendor users
# see only their vendor's tickets and incidents, tickets they raise wait for approval by the organisation (they can
# never approve), they edit only their own KB drafts and never publish, have no bulk actions and no reports.
VENDOR_ROLE_PERMISSION_MODULES = ("tickets", "incidents", "knowledge_base")

# Notes shown next to a permission when a role for vendor users is being made (see accounts/role_form.html):
# "no-effect" = a fixed vendor rule overrides it; "internal" = it shows the vendor's staff internal information.
VENDOR_PERMISSION_NOTES = {
    ("tickets", "approve_ticket"): ("no-effect", "No effect for vendor users: tickets they raise are always approved by the organisation."),
    ("tickets", "create_ticket_for_others"): ("no-effect", "No effect for vendor users: tickets they raise are always their own."),
    ("knowledge_base", "publish_kbarticle"): ("no-effect", "No effect for vendor users: only organisation staff publish articles."),
    ("knowledge_base", "change_kbarticle"): ("no-effect", "No effect for vendor users: they edit only their own drafts."),
    ("tickets", "view_internal_note"): ("internal", "Shows internal notes on their vendor's tickets to vendor staff."),
    ("tickets", "add_internal_note"): ("internal", "Lets vendor staff write internal notes."),
    ("knowledge_base", "view_internal_article"): ("internal", "Shows staff-only articles to vendor staff."),
    ("knowledge_base", "view_unpublished_article"): ("internal", "Shows every draft and article in review to vendor staff."),
}
