# Titas Gas Ticketing System

Ticketing (issue tracking) and vendor management for Titas Gas Transmission and Distribution PLC.

A Django-based Ticketing (Issue Tracking) and Vendor Management System, designed to grow into a full ITSM platform and to reduce long-term dependency on external software vendors.

**Current status: Phases 0-10 complete, production-readiness review complete, plus later change requests (built-in job runner, tickets assignable to vendor users, attachments up to 25 MB with pasted screenshots and preview - `docs/phases/POST_PHASE_10_CHANGES.md`).** Login, users/departments/roles, audit log, vendors, tickets, vendor users, notifications, service levels (SLA), incident management, knowledge base, the live dashboard and reports with Excel/PDF export work; all pages use the redesigned interface (`docs/phases/UI_REDESIGN.md`). Phase 10 added a production run mode (Waitress + WhiteNoise), sign-in lockout, backups, a System status page and deployment documentation (`docs/DEPLOYMENT.md`). Remaining work: see `docs/DEVELOPMENT_PHASES.md` and `docs/PROJECT_STATUS.md`.

## Technology stack
Python 3.10+ · Django 5.2 LTS · SQLite (PostgreSQL-compatible) · Django Templates · Bootstrap 5.3 · Lucide icons · Inter font · Chart.js (all front-end libraries are bundled in `static/vendor/`, no internet needed at runtime) · openpyxl (Excel export) · reportlab (PDF export; Bangla via the bundled Hind Siliguri font and uharfbuzz) · Waitress + WhiteNoise (production server and static files) · pdf.js, mammoth, python-pptx, xlrd, defusedxml (attachment preview; LibreOffice optional). `setup.bat` installs everything from `requirements.txt` (internet needed once, during setup).

## Run on Windows (quick start)
1. Install Python 3.10+ from python.org (tick **Add Python to PATH**).
2. Extract the ZIP and open the folder.
3. Double-click `setup.bat` (creates `venv`, installs packages, creates `.env`, creates the SQLite database).
4. Create an administrator: open Command Prompt in the folder and run `venv\Scripts\python manage.py createsuperuser`.
5. Double-click `run.bat`.
6. Open http://127.0.0.1:8000/ and sign in.

## Manual commands
```
python -m venv venv
venv\Scripts\activate
python -m pip install -r requirements.txt
python scripts\init_env.py          # creates .env with a generated secret key
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
python manage.py test tests         # run automated tests
```

## Access
- Application: http://127.0.0.1:8000/
- Django admin: http://127.0.0.1:8000/admin/ (path can be changed with `DJANGO_ADMIN_URL`)
- Health probe: http://127.0.0.1:8000/health/

## Phase 1 features (how to use)
1. Sign in as the superuser you created. Sidebar -> **Administration**.
2. **Departments**: create your departments first (optional parent for sub-departments). Deactivate instead of deleting. Staff roles can view the list; Requesters cannot.
3. **Users**: *New user* (username, name, email, employee ID, designation, phone, department, roles, password). Users cannot self-register. Use *Edit*, *Reset password*, *Deactivate/Activate* on the user page. Inactive users cannot sign in.
4. **Roles**: six default roles (System Administrator, Ticket Manager, Support Staff, Vendor Manager, Requester, Auditor). Roles are assigned on the user form. Role permissions are viewed in *Roles*. A System Administrator can create, edit and delete **custom roles** there (*New role*: a name plus permissions selected from lists grouped by module; only permissions they hold themselves are offered). Deleting a role shows its members (other roles, open work) and can move them to another role; everything is audited. Every role is **for internal organisation users or for vendor users** (*Role for* on the role form): roles for vendor users offer every Tickets, Incidents and Knowledge base permission (with notes on those that have no effect for vendor users or show them internal information). On the user form, **User type** (*Internal organisation user* / *Vendor user*) shows only the matching roles, and *Vendor organisation* only for vendor users; vendor users keep the vendor rules whatever their role (their tickets need approval). The default roles cannot be changed in the application (a superuser can in `/admin/`, Groups). Passwords need at least **8 characters** (`PASSWORD_MIN_LENGTH` in `config/settings.py`).
5. **My profile** (top-right menu): edit your own name, email and phone; change your password.
Tip: give a normal administrator the **System Administrator** role (no need for superuser rights). Superuser accounts are hidden from non-superusers.

## Phase 2 features (how to use)
- **Administration -> Audit log**: who changed what, when, from which IP address. Filter by record name, actor, action, record type, record ID and date range; open *Details* to see before/after values. Entries are read-only and cannot be edited or deleted (not even by administrators).
- **Administration -> Login history**: successful sign-ins, sign-outs and failed attempts (passwords are never stored).
- **User page -> Recent activity**: last changes to that user, with a link to the full history.
- Who can see it: **System Administrator** and **Auditor** roles (permissions `view_auditlog`, `view_loginhistory`).
- Everything done in the application (users, departments, profile, password changes, activate/deactivate, role changes) and in the Django admin site (users, roles, permissions, departments) is recorded.

## Phase 3 features (how to use)
- **Vendors** (sidebar): list with search (name, registration no., contact, service), status filter, sorting, pagination, primary contact, active contracts and next expiry. *New vendor* -> open the vendor page to add **contact persons**, **services provided**, **contracts** and **documents**.
- **Contracts** (sidebar): all contracts across vendors; filter by vendor, status (draft / active / expired / terminated) and "expiring within 30/60/90 days". Contracts past their end date are shown as *Expired* automatically; contracts ending within 30 days are flagged.
- **Documents**: upload PDF, Word, Excel, PowerPoint, PNG/JPG, TXT or CSV (max 10 MB). Files are checked (type, size, content) and stored under `media/` with random names. They can only be downloaded through the application by users with permission; every download is written to the audit log. Documents can be marked **confidential** (needs the *view confidential vendor documents* permission). Documents and records are archived/deactivated, never deleted.
- Roles: **Vendor Manager** and **System Administrator** manage everything; **Auditor** has read-only access; **Ticket Manager** and **Support Staff** can view vendor profiles, contacts and services only; **Requester** has no vendor access.
- **Backups:** back up `db.sqlite3` **and** the `media/` folder together - with `python manage.py backup` (the database runs in WAL mode, so never copy `db.sqlite3` alone while the server runs; see docs/BACKUP_RESTORE.md). Saves at the same moment queue for up to `SQLITE_TIMEOUT` seconds (default 20) instead of failing.

## Phase 4 features (how to use)
- **Tickets** (sidebar): *Tickets* (everything you may see), *My tickets*, *New ticket*. Each ticket gets a number like `TKT-2026-000001`.
- **Create**: title, description, category and subcategory, optional attachment. Staff can also set the priority and raise a ticket on behalf of another user. Requesters always get priority *Medium* (staff triage it).
- **Workflow**: New -> Open -> In progress -> Pending -> Resolved -> Closed, and *Reopened*. Resolving or closing needs a resolution description; reopening needs a reason. Closed tickets are read-only until reopened.
- **Attachments**: add up to 10 files of up to **25 MB each** when creating a ticket or writing a comment (PDF, Word, Excel, PowerPoint, PNG/JPG, TXT, CSV). Choose files, drag them in, or **paste a screenshot with Ctrl+V** (it is added as `screenshot-<date>-<time>.png`); each chosen file shows a thumbnail or icon and can be removed before sending. On the ticket, the **eye icon** (or the file name) **previews every attachment** in a window with a Download button: images, PDFs (drawn by the bundled pdf.js - no browser PDF plug-in needed), text, CSV, and Word/Excel/PowerPoint (also old .doc/.xls/.ppt). If **LibreOffice** is installed on the server, Office files are shown exactly as they print (converted to PDF once and cached); without it, .docx/.xlsx/.xls/.pptx get a simplified preview (text, tables, pictures) and old .doc/.ppt show a note. Install LibreOffice (free) on the server for exact previews - see `docs/DEPLOYMENT.md`. Limits can be changed in `.env` (`TICKET_ATTACHMENT_MAX_MB`, `TICKET_ATTACHMENT_MAX_FILES`); vendor documents keep their 10 MB limit.
- **Assign**: Ticket Managers/Admins assign the ticket to organisation staff **or to a vendor user**, and optionally a vendor (active vendors only). The *Assignee* list shows *Organisation staff* first, then the vendor staff grouped per vendor with the vendor's name; choosing a vendor user sets the ticket's vendor to that user's vendor (a different vendor is refused, so the vendor user can always open the ticket). Support Staff can *Assign to me* on unassigned tickets. A new ticket becomes *Open* when it is assigned.
- **Conversation**: public comments (visible to the requester) and **internal notes** (staff only), each with an optional attachment. **History** on the right lists every change (who, what, when).
- **List**: search (number, title, requester), filters (status, priority, category, sub-category - narrowed to the chosen category, assignee, vendor), quick views (All / My tickets / Assigned to me / Unassigned / Not resolved or closed), sorting, pagination.
- **Categories** (Administration -> Ticket categories): two levels, editable, a generic starter set is included.
- **Vendor page** shows ticket statistics for that vendor.
- Who sees what: **Requesters** see only their own tickets; **Support Staff, Ticket Managers, Vendor Managers and Auditors** see all tickets; internal notes are visible to Support Staff, Ticket Managers, System Administrators and Auditors only; Vendor Managers and Auditors are read-only.
- **Backups:** back up `db.sqlite3` together with the `media/` folder (vendor documents and ticket attachments).

## Changes made before Phase 5
- **Add categories from the ticket form**: users who may add categories (Ticket Manager, System Administrator, Support Staff) see *"…or add a new category"* and *"…or add a new subcategory"* boxes on **New ticket** and **Edit ticket**. Type a name instead of choosing from the list; it is created together with the ticket (an existing name is reused, not duplicated). Full management (rename, deactivate) stays under **Administration -> Ticket categories** (Ticket Manager / System Administrator).
- **Vendor users**: staff of an external vendor can have their own login. Create them in **Administration -> Users -> New user**: choose the **Vendor organisation** and give them the **Vendor User** role. A vendor user
  - sees **only tickets assigned to their vendor** (nothing else in the application: no other vendors, users, audit log...); tickets assigned to them personally appear under *Assigned to me*;
  - can comment (public comments only, no internal notes), attach files, move the ticket between *In progress / Pending / Open* and mark it **Resolved** (with a resolution text);
  - **can raise tickets, which need approval**: *New ticket* creates the ticket as **Awaiting approval** (for their own vendor, medium priority until approved). A **System Administrator or Ticket Manager** sees it under *Tickets → Awaiting approval* and on the dashboard, then **approves** it (choosing the priority - it becomes a normal *New* ticket, the SLA clock starts at approval and the assigners are notified) or **rejects** it with a reason the vendor sees (the ticket becomes *Rejected* and read-only). While it waits nobody can assign or work on it, but both sides can comment. The vendor follows it under *My tickets* and is notified of the decision.
  - **cannot close or reopen tickets**, edit tickets, or assign them. Closing stays with your own staff.
  - can be chosen as the **assignee** of a ticket by your staff (only while their vendor is active);
  - **knowledge base**: reads articles for *All signed-in users*, **writes articles** (drafts - they can edit only their own drafts and submit them for review; your staff publish them) and **links published articles to their vendor's tickets** (and unlinks only the links they made).
  The role's permissions can be adjusted by a superuser in `/admin/` (Groups -> Vendor User); for example untick *Can mark tickets as resolved* if vendors should only comment.

## Phase 5 features (how to use)
- **Bell icon** (top bar) shows how many notifications are unread; click it for the **Notifications** page (All / Unread, *Open*, *Mark read*, *Mark all as read*). Your menu has **Notification settings**.
- **Who is notified**: managers when a new ticket needs assignment; the assignee when a ticket is assigned to (or taken away from) them; the requester when their ticket gets an assignee, changes status, is reopened or receives a comment; the vendor's users when a ticket is assigned to their vendor and on later updates; assignees when an internal note is added. You are never notified about your own actions, and nobody is notified about tickets they cannot see.
- **Email**: every notification can also be emailed (ticket number, title and a link - never comment text). Each user chooses which kinds of email they want in *Notification settings*. Out of the box emails are only **printed in the server window** (console); to send real emails fill in the email settings in `.env` (see `.env.example`: `DJANGO_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`, and `SITE_URL` = the address people use to open the application, for the links in emails).
- If the mail server is down the action still works; the email is marked *failed* and retried by `python manage.py send_pending_notifications` (the job runner started by `run.bat` does this every 10 minutes; on a server you can use Windows Task Scheduler instead: `scripts\register_tasks.bat`).
- Housekeeping: `python manage.py purge_notifications --days 90` deletes read notifications older than 90 days.

## Phase 6 features (how to use) - Service levels (SLA)
- **Every new ticket gets an SLA clock** from the active policy for its priority: a **first-response** target and a **resolution** target, counted in *working time* of the policy's **business calendar** (or 24x7). Starter configuration (edit it to match your agreements): Critical 30 min / 4 h around the clock; High 2 h / 8 h, Medium 4 h / 24 h, Low 8 h / 40 h in *Standard office hours* (Sunday-Thursday 09:00-17:00).
- **When the clock runs**: it starts when the ticket is created; it **pauses while the ticket is Pending** (can be switched off per policy) and once it is **Resolved/Closed**; reopening resumes it with the time that was left. Changing a ticket's priority switches it to the new priority's targets and keeps the time already used.
- **First response** counts when someone other than the requester writes the first *public* comment, or staff move the ticket to In progress / Pending / Resolved / Closed (assignment alone and internal notes do not count).
- **Where you see it**: a *Service level* panel on each ticket (progress bars, due dates, On track / At risk / Breached / Paused / Met / Met late) and an **SLA** column in the ticket list (on phones: the SLA state under the title when a ticket is at risk, breached or paused), plus the most urgent SLA fact in each ticket's header, linking to the panel. Requesters do not see SLA data; vendor users see it for their own tickets.
- **Service levels menu** (Ticket Managers, System Administrators; Auditors and Vendor Managers read-only): **SLA overview** (counts, tickets needing attention, compliance for the last 7/30/90 days), **SLA policies** (targets, calendar, pause rule, **escalation rules**), **Business calendars** (working days, hours, **holidays**).
- **Escalation rules**: per policy and per target, e.g. at 75% of the resolution time warn the assignee (and the vendor), at 100% (breach) alert assignee + ticket managers + vendor, at 150% alert managers again; optionally one named person. Each rule fires once per ticket and uses the notification system (bell + email, switch in *Notification settings*).
- **IMPORTANT - the check must run**: alerts are sent by `python manage.py check_sla` every 5 minutes. `run.bat` / `run_production.bat` start the job runner that does this (keep its *scheduled jobs* window open); on a server use Windows Task Scheduler (`scripts\register_tasks.bat`). You can also press **Run SLA check now** on the SLA overview. Without the check, breaches are still recorded the next time a ticket changes, but nobody is alerted on time.
- **Tickets created before Phase 6** have no SLA. To start SLAs for open tickets run `python manage.py sla_backfill` (optionally `--max-age-days 30`); the clock starts at the ticket's creation time, so old tickets may be breached at once - run `check_sla` afterwards.
- Policy changes apply to new tickets (running tickets keep their targets); calendar and holiday changes are picked up by the next check.

## Phase 7 features (how to use) - Incidents
An **incident** is a service disruption or major problem (for example "ERP posting is down") that may affect many tickets. Tickets stay the place for individual requests; the incident is the place to coordinate the response once.
- **Declare**: *Incidents -> Declare incident* (Support Staff, Ticket Managers, System Administrators), or press **Declare** in the *Incidents* box on a ticket (the form is pre-filled from the ticket and the ticket is linked). Fields: title, description, **severity** (SEV1 Critical, SEV2 High, SEV3 Medium, SEV4 Low - a guide is shown on the form), affected service, impact, **when it started** (not when it was reported), vendor involved, owner, linked tickets. Numbers look like `INC-2026-000001`.
- **Work it**: *Take ownership* (or a manager assigns an owner and a vendor); status **New -> Investigating -> Cause identified -> Monitoring -> Resolved -> Closed**; post **updates** to the timeline; every change (severity, owner, status, links...) is recorded on the **timeline** with who and when.
- **Link tickets**: type a ticket number on the incident page, or pick the incident in the *Incidents* box of a ticket. A ticket can belong to several incidents. Linking, resolving and reopening add a line to the ticket's history, and the assignees of linked tickets are notified when the incident is resolved or reopened.
- **Resolution documentation**: to **resolve**, describe how it was resolved (required). **SEV1 and SEV2 incidents need a documented root cause before they can be closed.** Also record preventive/follow-up actions. The documentation can still be improved after closing (post-incident review).
- **Reopen**: resolved or closed incidents can be reopened with a reason (Ticket Managers/Administrators). Closed incidents are read-only until reopened.
- **List**: counts of unresolved incidents per severity, quick views (All / Mine / Unassigned / Active), search, filters (status, severity, owner, vendor), sorting (worst severity first), duration so far / time to resolve.
- **Who**: System Administrator and Ticket Manager do everything; Support Staff declare, work, resolve, document, link tickets and post updates (not assign others, close or reopen); Auditor and Vendor Manager read only; Requesters and vendor users have no incident access.
- **Notifications** (bell + email, switch *"About incidents"* in Notification settings): new incidents go to the incident managers - SEV1/SEV2 to every responder; owners are told when assigned; status changes and updates reach the owner and reporter (and managers for SEV1/SEV2). No free text is sent.

## Phase 8 features (how to use) - Knowledge base
The **knowledge base** keeps answers so problems are solved once and reused: FAQs, troubleshooting steps, how-to guides and known errors (with workarounds).
- **Read and search**: *Knowledge base -> Articles*. Search looks for all words in title, tags, summary and text (best matches first); filter by category, type, tag (and status for editors); sort by newest, most viewed or title; browse by category or popular tag in the side panel. Every signed-in user can read published articles marked *All signed-in users*; articles marked *Staff only* are hidden from requesters and vendor users.
- **Write**: *Write article* (Support Staff, Ticket Managers, System Administrators). Fields: title, type, category, summary (shown in lists), text, tags (comma-separated, up to 10), audience, *review again by* date. Text formatting: `## Heading`, `- bullet`, `1. step`, `> note`, `**bold**`, `` `code` ``, code blocks between ``` lines, and links `[label](https://...)`. HTML is never rendered (it is shown as plain text).
- **From a ticket or incident**: press **Write article** in the *Knowledge base* box of a ticket (best once it is resolved) or of an incident: the form is pre-filled with the problem and the resolution/root cause, and the article remembers where it came from.
- **Review and publish**: Draft -> *Submit for review* -> a Ticket Manager/Administrator **publishes** it or **sends it back** with a note (required). Authors cannot publish their own articles unless they hold the publish permission. Published articles can be archived (hidden from readers) and restored. Managers see a *waiting for review* banner and the *Review* / *Review due* quick views.
- **History**: every change to title, summary or text creates a new version; managers and auditors can open *History* and view old versions.
- **Attachments** (Dec 2026): whoever writes or edits an article can attach documents and pictures - PDF, Word, Excel, PowerPoint, PNG/JPG, TXT or CSV, up to 10 files at a time, 25 MB each, 20 per article (`KB_ATTACHMENT_MAX_MB`, `_FILES`, `_PER_ARTICLE` in `.env`) - by choosing, dragging or pasting a screenshot (Ctrl+V), when writing and later on the edit page. Everyone who can read the article sees them under the text: click a file to **view it in the page** (pictures, PDFs page by page, Word/Excel/PowerPoint/CSV as a preview, text) or use **Download**. Editors remove a file on the edit page (*Attached files*); it is hidden from the article but kept in the records. Lists show a paperclip with the number of files. Every view and download is in the audit log.
- **On tickets**: the *Knowledge base* box suggests published articles that match the ticket title; staff (and vendor users, on their vendor's tickets) can **link** an article that helped (linking adds a line to the ticket history and counts as *Used in tickets* on the article) and unlink it.
- **Feedback**: readers answer *Was this article helpful?* (one vote per person, can be changed); views are counted.
- **Categories**: *Knowledge base -> KB categories* (managers): two levels, deactivate instead of delete. Starter categories: Getting started, Accounts & access, Troubleshooting (Applications, Network & connectivity, Reports & printing), Vendor processes, General.
- **Notifications** (switch *"About knowledge articles"*): publishers are told when an article is submitted for review; authors when it is published or sent back.

## Using the new interface (UI redesign, stage 1)
- **Sidebar**: **Search or jump to...** at the top opens the command palette; stays scrolled where you left it when you open a page from it; fold a group by clicking its heading; collapse the whole sidebar to icons with the button next to the logo (remembered per browser). On small screens open it with ☰.
- **Search tickets from anywhere**: the box in the top bar (press `/`).
- **Copy a reference**: the copy button next to a ticket or incident number copies the number or a link to the page.
- **Command palette**: press **Ctrl+K** (Mac ⌘+K) or the ⌘ button to jump to any page you may open, open a ticket by number (e.g. `2026-33`) or search tickets, incidents and the knowledge base. `?` lists the keyboard shortcuts (`g` then `t` = Tickets, ...); single-key shortcuts can be switched off there.
- **Ticket list**: quick views, filters (incl. requester department and created date range), removable filter chips, rows per page, ⋯ menu per row. Search, status, priority and assignee are always visible; the other filters are under **More filters** (the badge counts those set). Staff who can edit tickets can tick several tickets and **assign, set priority or change status** for up to 100 at once (each ticket is checked on its own; skipped tickets are listed with the reason). Details: `docs/phases/UI_REDESIGN.md`.
- Everything (fonts, icons, scripts) is bundled - no internet needed at runtime.

## Phase 9 features (how to use) - Dashboard & reports
- **Needs your action** (dashboard, requesters and vendor users): tickets waiting for your reply, resolved tickets to close or reopen, and - for vendor users - the organisation's open tickets, most urgent first.
- **Dashboard** (home page, everyone): live counts of total, open, pending and resolved/closed tickets and - for staff with SLA access - **overdue (SLA)** tickets; charts of tickets created/resolved over the last 30 days and tickets by status; unresolved tickets by priority; **SLA compliance** for the last 30 days (response and resolution, per priority); **vendor-wise tickets** (unresolved, total, % resolved); **recent activity**; quick chips for *Assigned to me*, *Unassigned* and *Active incidents*. Everything is limited to what you may see: requesters see their own tickets, vendor users their organisation's tickets, and SLA/vendor/incident figures appear only for people allowed to see them. Cards and chips link to the matching ticket list.
- **Reports** (*Reports* in the sidebar; System Administrator, Ticket Manager, Auditor - Vendor Managers get the vendor report):
  - **Ticket report** - tickets created in a period: totals, by status, by priority, by category, average resolution time, reopened tickets, SLA breaches, and the full ticket list.
  - **Vendor performance** - per vendor: tickets, unresolved, resolution rate, average resolution time, reopened, SLA met %, SLA breaches, incidents.
  - **SLA compliance** - response and resolution targets kept/missed per priority and per vendor, open tickets already breached.
  - **Employee-wise** - per assignee: assigned, unresolved, resolved, average resolution time, reopened, SLA results (plus unassigned tickets).
  - **Department-wise** - per requester department (sub-departments roll up when you filter by a parent department).
  - **Monthly & yearly** - created, resolved and closed tickets, average resolution time and SLA breaches per month of a chosen year, or per year (last 10 years).
- **Filters**: period (default: last 30 days; at most 5 years), requester department, category and sub-category, priority, vendor (depending on the report). Press **Run**.
- **Export**: **Excel** (one sheet per table plus a Summary sheet with the filters) or **PDF** (A4 landscape, page numbers). Exports use exactly the filters on screen, need the *export reports* permission and are recorded in the audit log (action *Exported*). The PDF lists at most 2,000 ticket rows (use Excel for more); a report holds at most 10,000 tickets (narrow the filters for more).

## Phase 10 features (how to use) - Production readiness
- **Run for real users**: follow `docs/DEPLOYMENT.md`. In short: `scripts\init_env.py --production` creates a production `.env` (fill in the `<...>` values), then `run_production.bat` migrates, collects static files, prints the status report and starts **Waitress** (`python manage.py serve`, default port 8000). `run.bat` stays the development server (this computer only).
- **System status** (*Administration → System status*, System Administrator): configuration checks in plain language (*Must fix / Should fix / Good*), whether the scheduled jobs are running, backups and recent job runs. Same report: `python manage.py system_status`.
- **Scheduled jobs**: `run.bat` and `run_production.bat` start a **job runner** (`python manage.py run_jobs`) in a minimised window named *scheduled jobs* - keep it open; it runs the SLA check every 5 minutes, email sending every 10 minutes and the daily clean-up (and, with `run_production.bat`, the daily backup). Alternatively `scripts\register_tasks.bat` (Administrator prompt) registers SLA check, email sending, notification cleanup and the daily backup in Windows Task Scheduler (`... server` also starts the application at boot). The SLA overview warns when automatic SLA checks stop.
- **Backup / restore**: `python manage.py backup` (or `scripts\backup.bat`) - database + uploaded files + checksums, newest 14 kept; `python manage.py restore` lists backups, `python manage.py restore <folder>` restores (safety copy first). See `docs/BACKUP_RESTORE.md`.
- **Sign-in lockout**: 5 wrong passwords for one account (or 20 from one address) block sign-in for 15 minutes; shown as *Sign-in blocked* in Login history. Vendor staff cannot sign in while their vendor is not active. Optional idle sign-out (`SESSION_IDLE_TIMEOUT_MINUTES`).
- **Logs**: `logs\app.log` and `logs\error.log` (every server error with details); branded error pages for users.
- **PostgreSQL** (optional, later): validated, see `docs/POSTGRESQL.md`. The system keeps using SQLite.
- **Accessibility**: pages are checked with axe-core 4.14 (WCAG 2.2 A/AA) in light and dark theme at desktop and phone width; header controls read out their visible text (e.g. the bell: "Notifications, 3 unread").
- **Forms**: after a failed save a summary at the top lists every problem with a link to the field; leaving a form or a half-written comment with unsaved changes asks first. On phones and tablets every button and field is at least 40 px for touch.
- **Audit archive**: `python manage.py archive_audit` exports audit-log and login-history entries older than two years to files (nothing is deleted) - yearly, see `docs/BACKUP_RESTORE.md`.

## Configuration
All environment-specific settings live in `.env` (template: `.env.example`). Branding (product name, short name, tagline, organisation, email subject prefix) can be changed there with `APP_NAME`, `APP_SHORT_NAME`, `APP_TAGLINE`, `ORG_NAME`, `NOTIFICATION_SUBJECT_PREFIX`; the logo files are in `static/img/` (`titas-logo.png`, `titas-logo-128.png`, favicons). Never commit `.env`. `AUDIT_TRUST_X_FORWARDED_FOR` (default False) should only be switched on behind a trusted reverse proxy. Production settings (HTTPS, lockout, idle timeout, admin URL, email queue mode, upload scan, logs, backups) are listed in `.env.production.example` and `docs/DEPLOYMENT.md`.

## Troubleshooting
- **"DJANGO_SECRET_KEY is not set"** - run `python scripts\init_env.py` (or `setup.bat`).
- **`python` not found** - reinstall Python with *Add Python to PATH*, then reopen the terminal.
- **Port 8000 busy** - run `python manage.py runserver 8080`.
- **Styles missing** - with `run.bat` confirm `static/vendor/` exists and `DJANGO_DEBUG=True`; with `DJANGO_DEBUG=False` use `run_production.bat` (it runs `collectstatic`; see `docs/DEPLOYMENT.md`).
- **"Too many failed sign-in attempts"** - wait the shown minutes (`LOGIN_LOCKOUT_MINUTES`), or an administrator signs in and the user retries afterwards; the attempts are listed in Login history.
- **Upgrading from an earlier phase**: copy your `db.sqlite3` and `.env` into the new folder, then run `python manage.py migrate` (Phase 2 adds `audit_logs.0001`-`0002`, Phase 3 adds `audit_logs.0003` and `vendors.0001`-`0002`, Phase 4 adds `audit_logs.0004` and `tickets.0001`-`0003`, the pre-Phase-5 changes and Phase 5 add `accounts.0004`, `tickets.0004`-`0005` and `notifications.0001`, Phase 6 adds `audit_logs.0005`, `notifications.0002` and `sla.0001`-`0003`, Phase 7 adds `notifications.0003` and `incidents.0001`-`0002`, Phase 8 adds `knowledge_base.0001`-`0003` and `notifications.0004`, Phase 9 adds `audit_logs.0006` and `reports.0001`-`0002`, Phase 10 adds `audit_logs.0007` and `operations.0001`-`0002`, the review step 4 update adds `accounts.0005`; also run `python -m pip install -r requirements.txt` because Phase 9 adds openpyxl and reportlab and Phase 10 adds waitress, whitenoise and Pillow 13). Copy your `media/` folder too if you already have uploaded documents.
- **Bangla shows as boxes or broken letters in PDF reports** - run `python -m pip install -r requirements.txt` (installs `uharfbuzz`) and keep the `apps/reports/fonts` folder; *System status -> Reports* says which part is missing.
- **Excel/PDF export fails with "No module named openpyxl/reportlab"** - run `python -m pip install -r requirements.txt` inside the virtual environment (or run `setup.bat` again).
- **A page looks broken right after an update** (odd spacing, oversized headings): press Ctrl+F5 once. From this version on, style files carry a version tag, so this should not happen again.
- **Reset the local database** - delete `db.sqlite3`, then run `python manage.py migrate`.

## Documentation
`CLAUDE.md` (development rules) · `docs/PROJECT_OVERVIEW.md` · `docs/ARCHITECTURE.md` · `docs/DATABASE_DESIGN.md` · `docs/UI_UX_DESIGN.md` · `docs/DEVELOPMENT_PHASES.md` · `docs/PROJECT_STATUS.md` · `docs/CHANGELOG.md` · `docs/DEPLOYMENT.md` · `docs/BACKUP_RESTORE.md` · `docs/POSTGRESQL.md` · `docs/phases/` (incl. `REVIEW_STEP_4.md`, `POST_PHASE_10_CHANGES.md`) · `docs/qa/` (full QA test plan, results, bug report, fix tracker) · `tests/README.md`
