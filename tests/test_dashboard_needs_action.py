"""Dashboard: "Needs your action" for requesters and vendor users (UI/UX audit M5, Dec 2026).

Real data only; no customisation (owner decision). Requester: own unresolved tickets whose latest visible comment is
someone else's (any unresolved status since the Dec 2026 fix, not only pending), own resolved tickets to close or reopen. Vendor user: the vendor's unresolved tickets whose latest
visible comment came from outside the vendor, the other unresolved ones (breached/at-risk SLA first, then oldest
update) and a note about tickets awaiting approval. Nothing for staff who work tickets or for read-only roles.
"""
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.dashboard import services
from apps.sla import services as sla_services
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example", **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


class Base(TestCase):
    def setUp(self):
        self.vendor = Vendor.objects.create(name="Acme Software", status="active")
        self.other_vendor = Vendor.objects.create(name="Beta Networks", status="active")
        self.manager = make_user("mira", "Ticket Manager")
        self.support = make_user("sami", "Support Staff")
        self.requester = make_user("rafi", "Requester")
        self.vuser = make_user("vik", "Vendor User", vendor=self.vendor)
        self.vcolleague = make_user("vera", "Vendor User", vendor=self.vendor)
        self.cat = Category.objects.create(name="Example category")

    def ticket(self, title, requester=None, actor=None):
        requester = requester or self.requester
        return ts.create_ticket(actor=actor or requester, requester=requester, title=title, description="Example.",
                                category=self.cat)

    def card(self, user):
        self.client.force_login(user)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        m = re.search(r'<section class="tv-card tv-actions mb-4".*?</section>', html, re.S)
        return m.group(0) if m else None

    @staticmethod
    def group(card, title):
        start = card.index(title)
        end = card.find('<div class="tv-actions-group">', start)
        return card[start:end if end > 0 else len(card)]


class WhoSeesItTests(Base):
    def test_only_requesters_and_vendor_users(self):
        self.assertIsNotNone(self.card(self.requester))
        self.assertIsNotNone(self.card(self.vuser))
        for user in (self.manager, self.support, make_user("adm", "System Administrator"),
                     make_user("aud", "Auditor"), make_user("vm", "Vendor Manager")):
            self.assertIsNone(self.card(user), user.username)

    def test_card_is_at_the_top(self):
        self.client.force_login(self.requester)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertLess(html.index("Needs your action"), html.index("tv-pipeline"))


class RequesterTests(Base):
    def test_waiting_for_reply_when_the_team_asked_last(self):
        asked = self.ticket("Printer jam")
        ts.change_status(ticket=asked, actor=self.support, new_status=Ticket.Status.PENDING, reason="Need details")
        ts.add_comment(ticket=Ticket.objects.get(pk=asked.pk), author=self.support, body="Which floor?")
        answered = self.ticket("Mail problem")
        ts.change_status(ticket=answered, actor=self.support, new_status=Ticket.Status.PENDING, reason="Need details")
        ts.add_comment(ticket=Ticket.objects.get(pk=answered.pk), author=self.support, body="Which mailbox?")
        ts.add_comment(ticket=Ticket.objects.get(pk=answered.pk), author=self.requester, body="The shared one.")
        silent = self.ticket("No comments")
        ts.change_status(ticket=silent, actor=self.support, new_status=Ticket.Status.PENDING, reason="Third party")
        noted = self.ticket("Internal note only")
        ts.change_status(ticket=noted, actor=self.support, new_status=Ticket.Status.PENDING, reason="x")
        ts.add_comment(ticket=Ticket.objects.get(pk=noted.pk), author=self.support, body="internal", is_internal=True)
        group = self.group(self.card(self.requester), "Waiting for your reply")
        self.assertIn("Printer jam", group)
        self.assertIn("Sami Example replied", group)
        self.assertIn(f'{reverse("tickets:ticket_detail", args=[asked.pk])}#composer', group)
        for title in ("Mail problem", "No comments", "Internal note only"):
            self.assertNotIn(title, group)  # answered / nobody asked / requester cannot see the note
        self.assertRegex(group, r'tv-badge-warning tv-num">1<')

    def test_resolved_to_confirm(self):
        t = self.ticket("Screen flickers")
        ts.change_status(ticket=t, actor=self.support, new_status=Ticket.Status.RESOLVED, resolution="New cable.")
        group = self.group(self.card(self.requester), "Resolved - is it fixed?")
        self.assertIn("Screen flickers", group)
        self.assertIn("Close the ticket if it is fixed, or reopen it if not.", group)

    def test_only_own_tickets(self):
        other = make_user("nila", "Requester")
        t = self.ticket("Somebody else's", requester=other)
        ts.change_status(ticket=t, actor=self.support, new_status=Ticket.Status.RESOLVED, resolution="Done.")
        self.assertNotIn("Somebody else", self.card(self.requester))

    def test_empty_groups_and_view_all(self):
        card = self.card(self.requester)
        self.assertEqual(card.count("Nothing here right now."), 2)
        for i in range(7):
            t = self.ticket(f"Resolved {i}")
            ts.change_status(ticket=t, actor=self.support, new_status=Ticket.Status.RESOLVED, resolution="Done.")
        group = self.group(self.card(self.requester), "Resolved - is it fixed?")
        self.assertEqual(group.count("<li>"), services.ACTION_LIMIT)
        self.assertIn('?status=resolved">View all 7', group)

    def test_no_resolved_group_without_close_or_reopen(self):
        role = Group.objects.create(name="Raise only")
        role.permissions.set(Group.objects.get(name="Requester").permissions.exclude(codename__in=["close_ticket", "reopen_ticket"]))
        user = User.objects.create_user("ro", email="ro@example.test", password=PW)
        user.groups.add(role)
        card = self.card(User.objects.get(pk=user.pk))
        self.assertIn("Waiting for your reply", card)
        self.assertNotIn("is it fixed", card)


class VendorTests(Base):
    def assigned(self, title):
        t = self.ticket(title)
        ts.assign_ticket(ticket=t, actor=self.manager, assignee=self.vuser, vendor=None)
        return Ticket.objects.get(pk=t.pk)

    def test_reply_needed_when_staff_spoke_last(self):
        asked = self.assigned("Patch window")
        ts.add_comment(ticket=asked, author=self.manager, body="When can you deploy?")
        answered = self.assigned("Licence renewal")
        ts.add_comment(ticket=answered, author=self.manager, body="Status?")
        ts.add_comment(ticket=Ticket.objects.get(pk=answered.pk), author=self.vcolleague, body="Tomorrow.")  # a colleague answered
        self.assigned("Disk space")
        card = self.card(self.vuser)
        reply = self.group(card, "Waiting for your reply")
        self.assertIn("Patch window", reply)
        self.assertIn("Mira Example replied", reply)
        self.assertIn("Acme Software was asked something.", reply)
        rest = self.group(card, "Open for Acme Software")
        self.assertIn("Licence renewal", rest)
        self.assertIn("Disk space", rest)
        self.assertNotIn("Patch window", rest)  # never in both groups

    def test_only_the_vendors_tickets(self):
        t = self.ticket("Other vendor's")
        other_user = make_user("otto", "Vendor User", vendor=self.other_vendor)
        ts.assign_ticket(ticket=t, actor=self.manager, assignee=other_user, vendor=None)
        self.assertNotIn("Other vendor", self.card(self.vuser))

    def test_open_group_orders_by_sla_urgency_then_age(self):
        old = self.assigned("Oldest quiet")
        breached = self.assigned("Breached one")
        at_risk = self.assigned("At risk one")
        Ticket.objects.filter(pk=old.pk).update(updated_at=timezone.now() - timezone.timedelta(days=3))
        states = {breached.pk: "breached", at_risk.pk: "at_risk"}
        with mock.patch.object(sla_services, "quick_state", side_effect=lambda sla, now=None: states.get(sla.ticket_id, "running")):
            rest = self.group(self.card(self.vuser), "Open for Acme Software")
        order = [rest.index(t) for t in ("Breached one", "At risk one", "Oldest quiet")]
        self.assertEqual(order, sorted(order))
        self.assertIn('tv-badge-danger">Breached', rest)

    def test_approval_note(self):
        ts.create_ticket(actor=self.vuser, requester=self.vuser, title="Raised by us", description="x", category=self.cat)
        card = self.card(self.vuser)
        self.assertIn("1 ticket raised by Acme Software is waiting for approval", card)
        self.assertIn("no action needed from you", card)
        self.assertNotIn("Raised by us", self.group(card, "Open for Acme Software"))


class RequesterRepliesOnWorkedTicketsTests(Base):
    """Owner report (Dec 2026): a requester's ticket assigned to a vendor user - a staff reply showed up in the vendor
    user's "Needs your action" but not in the requester's, because for requesters only `pending` tickets counted.
    Now the rule is the vendor users' one: any unresolved ticket where someone else wrote the latest visible comment."""

    def assigned_to_vendor(self, title):
        t = self.ticket(title)
        ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.manager, assignee=self.vuser, vendor=self.vendor)
        return Ticket.objects.get(pk=t.pk)

    def test_the_reported_scenario(self):
        t = self.assigned_to_vendor("VPN drops every hour")
        self.assertNotEqual(t.status, Ticket.Status.PENDING)
        ts.add_comment(ticket=t, author=self.manager, body="Vendor is checking the logs - can you send the time it dropped?")
        requester = self.group(self.card(self.requester), "Waiting for your reply")
        self.assertIn("VPN drops every hour", requester)
        self.assertIn("Mira Example replied", requester)
        self.assertIn(f'{reverse("tickets:ticket_detail", args=[t.pk])}#composer', requester)
        self.assertRegex(requester, r'tv-badge-warning tv-num">1<')
        vendor = self.group(self.card(self.vuser), "Waiting for your reply")
        self.assertIn("VPN drops every hour", vendor)  # unchanged for the vendor user

    def test_every_unresolved_status_counts(self):
        titles = {}
        for status in (Ticket.Status.OPEN, Ticket.Status.IN_PROGRESS, Ticket.Status.PENDING):
            t = self.assigned_to_vendor(f"Ticket {status}")
            if Ticket.objects.get(pk=t.pk).status != status:
                ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.manager, new_status=status, reason="Example")
            ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.support, body="Question for you.")
            titles[status] = t.title
        new = self.ticket("Brand new ticket")
        ts.add_comment(ticket=Ticket.objects.get(pk=new.pk), author=self.support, body="Seen, looking at it.")
        group = self.group(self.card(self.requester), "Waiting for your reply")
        for title in list(titles.values()) + ["Brand new ticket"]:
            self.assertIn(title, group)

    def test_vendor_reply_counts_too(self):
        t = self.assigned_to_vendor("Printer driver")
        ts.add_comment(ticket=t, author=self.vuser, body="Which printer model?")
        group = self.group(self.card(self.requester), "Waiting for your reply")
        self.assertIn("Printer driver", group)
        self.assertIn("Vik Example replied", group)

    def test_gone_once_the_requester_answers(self):
        t = self.assigned_to_vendor("Laptop fan")
        ts.add_comment(ticket=t, author=self.manager, body="When did it start?")
        ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.requester, body="Yesterday.")
        self.assertNotIn("Laptop fan", self.group(self.card(self.requester), "Waiting for your reply"))

    def test_internal_notes_never_count(self):
        t = self.assigned_to_vendor("Shared drive")
        ts.add_comment(ticket=t, author=self.manager, body="Requester asked earlier.")
        ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.requester, body="Any news?")
        ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.manager, body="internal only", is_internal=True)
        group = self.group(self.card(self.requester), "Waiting for your reply")
        self.assertNotIn("Shared drive", group)  # the latest comment the requester can see is their own
        self.assertNotIn("internal only", self.card(self.requester))

    def test_resolved_tickets_are_not_waiting(self):
        t = self.assigned_to_vendor("Monitor flicker")
        ts.add_comment(ticket=t, author=self.vuser, body="Replaced the cable.")
        ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.manager, new_status=Ticket.Status.RESOLVED,
                         resolution="Cable replaced.")
        card = self.card(self.requester)
        self.assertNotIn("Monitor flicker", self.group(card, "Waiting for your reply"))
        self.assertIn("Monitor flicker", self.group(card, "Resolved - is it fixed?"))

    def test_view_all_lists_the_open_tickets(self):
        for i in range(7):
            t = self.assigned_to_vendor(f"Waiting {i}")
            ts.add_comment(ticket=t, author=self.manager, body="Question.")
        group = self.group(self.card(self.requester), "Waiting for your reply")
        self.assertIn('?scope=open">View all 7', group)  # was ?status=pending, which hid these tickets
