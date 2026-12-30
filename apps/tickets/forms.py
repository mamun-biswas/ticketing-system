from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse

from apps.accounts.models import Department
from apps.common.forms import AttachmentsMixin, BootstrapFormMixin, MultipleFileField  # shared with knowledge articles
from apps.vendors.models import Vendor

from . import services
from .models import Category, Ticket

User = get_user_model()


def user_label(user):
    return f"{user.display_name} ({user.username})"


def can_choose_requester(user):
    """Who may raise a ticket for someone else: `create_ticket_for_others` and never a vendor user (a vendor user's
    ticket is always their own, and vendor users never see the organisation's people - audit SEC-005, Dec 2026)."""
    return not getattr(user, "vendor_id", None) and user.has_perm("tickets.create_ticket_for_others")


def requester_choices(user):
    """People `user` may raise a ticket for (form and requester search share it)."""
    return services.visible_users(user).filter(is_active=True, vendor__isnull=True).order_by("username")


def search_requesters(user, term, limit=20):
    """(people, more) whose username, name or e-mail contains every word of `term` (requester search)."""
    return matching_people(requester_choices(user), term, limit, extra=("email",))


def matching_people(qs, term, limit=20, extra=()):
    """(people of `qs`, more) where every word of `term` is in the username, the name or one of the `extra` fields."""
    for word in term.split()[:5]:
        match = Q()
        for field in ("username", "first_name", "last_name", *extra):
            match |= Q(**{f"{field}__icontains": word})
        qs = qs.filter(match)
    rows = list(qs[:limit + 1])
    return rows[:limit], len(rows) > limit


class LongPeopleSelect(forms.Select):
    """Assignee filter of the ticket list. With `search_url` set, the page holds only the fixed choices ("Me", "Unassigned")
    and the chosen person; the searchable list loads the others while typing (audit PERF-010, 26 Dec 2026). The form still
    knows and validates every choice."""
    search_url = ""

    def optgroups(self, name, value, attrs=None):
        if not self.search_url:
            return super().optgroups(name, value, attrs)
        full = self.choices
        try:
            self.choices = [(k, label) for k, label in full if not str(k).isdigit() or str(k) in value]
            return super().optgroups(name, value, attrs)
        finally:
            self.choices = full

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if self.search_url and value and not str(value).isdigit():
            option["attrs"]["data-keep"] = ""  # stays in the list while searching
        return option


class RequesterSelect(forms.Select):
    """The requester list. With more than REQUESTER_CHOICES_INLINE_MAX people the page holds only "Myself" and the
    chosen person; the searchable list loads matches from `data-search-url` while typing (audit QUERY-004, Dec 2026:
    a list of 1,000 people made the New ticket page 76 KB). The form still validates against everybody allowed."""
    search_queryset = None  # set = search mode
    empty_label = ""

    def optgroups(self, name, value, attrs=None):
        if self.search_queryset is None:
            return super().optgroups(name, value, attrs)
        chosen = [int(v) for v in value if str(v).isdigit()]
        full = self.choices
        try:
            self.choices = [("", self.empty_label)] + [(u.pk, user_label(u)) for u in self.search_queryset.filter(pk__in=chosen)]
            return super().optgroups(name, value, attrs)
        finally:
            self.choices = full


class ParentAwareSelect(forms.Select):
    """Select that adds data-parent to each option so a little JS can filter subcategories."""

    parent_map = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        raw = getattr(value, "value", value)
        if raw in self.parent_map:
            option["attrs"]["data-parent"] = str(self.parent_map[raw])
        return option


def subcategory_filter_field():
    """Sub-category filter for list/report filter bars (pair it with a category filter, see setup_category_filters)."""
    return forms.ModelChoiceField(Category.objects.none(), required=False, label="Subcategory",
                                  empty_label="All subcategories", widget=ParentAwareSelect)


def setup_category_filters(form):
    """Fill the category + sub-category filters of `form` and link them for the browser.

    Every sub-category carries data-parent; static/js/app.js then lists only the chosen category's sub-categories
    (all of them, labelled "Category › Sub", while no category is chosen). Inactive categories stay selectable:
    old tickets keep them.
    """
    if "category" in form.fields:
        form.fields["category"].widget.attrs["data-category-select"] = ""
    field = form.fields.get("subcategory")
    if field is None:
        return
    subs = Category.objects.filter(parent__isnull=False).select_related("parent").order_by("parent__name", "name")
    widget = ParentAwareSelect(attrs={**field.widget.attrs, "data-subcategory-select": "", "data-subcategory-filter": ""})
    widget.parent_map = {s.pk: s.parent_id for s in subs}
    field.widget = widget  # before the queryset, so the widget receives its choices
    field.queryset = subs


def clean_category_filters(form, data):
    category, subcategory = data.get("category"), data.get("subcategory")
    if category and subcategory and subcategory.parent_id != category.pk:
        form.add_error("subcategory", f"“{subcategory.name}” is not a subcategory of “{category.name}”.")
    return data


class AssigneeSelect(forms.Select):
    """Assignee dropdown: options of vendor users carry `data-vendor` so the vendor field can follow the choice."""

    vendor_map = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        raw = str(getattr(value, "value", value))
        if raw in self.vendor_map:
            option["attrs"]["data-vendor"] = str(self.vendor_map[raw])
        return option


class _TicketFieldsForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Ticket
        fields = ["title", "description", "category", "subcategory", "priority"]
        widgets = {"description": forms.Textarea(attrs={"rows": 6})}

    def _setup_categories(self, current=None):
        cat_q = Q(parent__isnull=True, is_active=True)
        sub_q = Q(parent__isnull=False, is_active=True, parent__is_active=True)
        if current is not None:
            cat_q |= Q(pk=current.category_id)
            if current.subcategory_id:
                sub_q |= Q(pk=current.subcategory_id)
        self.fields["category"].queryset = Category.objects.filter(cat_q).order_by("name")
        subs = Category.objects.filter(sub_q).select_related("parent").order_by("parent__name", "name")
        widget = ParentAwareSelect(attrs={"class": "form-select", "data-subcategory-select": "1"})
        widget.parent_map = {s.pk: s.parent_id for s in subs}
        field = self.fields["subcategory"]
        field.widget = widget  # must be set before the queryset so the widget receives its choices
        field.required = False
        field.empty_label = "— None —"
        field.queryset = subs
        self.fields["category"].widget.attrs["data-category-select"] = "1"
        self.fields["category"].empty_label = "Choose a category"

    def _add_new_category_fields(self):
        """Lets users who may add categories type a new category/subcategory name instead of picking one."""
        self.fields["category"].required = False
        text = lambda ph: forms.TextInput(attrs={"class": "form-control", "placeholder": ph})
        self.fields["new_category"] = forms.CharField(
            required=False, max_length=100, label="New category", widget=text("e.g. Billing system"),
            help_text="Created when you save. Leave the category list above empty.")
        self.fields["new_subcategory"] = forms.CharField(
            required=False, max_length=100, label="New subcategory", widget=text("e.g. Meter readings"),
            help_text="Added under the category you chose or typed.")

    def clean(self):
        cd = super().clean()
        cat, sub = cd.get("category"), cd.get("subcategory")
        if "new_category" in self.fields:
            new_cat = " ".join((cd.get("new_category") or "").split())
            new_sub = " ".join((cd.get("new_subcategory") or "").split())
            cd["new_category"], cd["new_subcategory"] = new_cat, new_sub
            if new_cat and cat:
                self.add_error("new_category", "Choose an existing category or type a new one, not both.")
            elif not new_cat and not cat and "category" not in self.errors:
                self.add_error("category", "Select a category or type a new one.")
            if new_sub and sub:
                self.add_error("new_subcategory", "Choose an existing subcategory or type a new one, not both.")
            if new_cat and sub:
                self.add_error("subcategory", "An existing subcategory cannot belong to a new category.")
            if new_sub and not (cat or new_cat) and "category" not in self.errors:
                self.add_error("new_subcategory", "Choose or enter a category first.")
            if new_cat and not self.errors:  # reuse an existing category with the same name
                existing = Category.objects.filter(parent__isnull=True, name__iexact=new_cat).first()
                if existing and not existing.is_active:
                    self.add_error("new_category", f"“{existing.name}” already exists but is inactive. Reactivate it under Ticket categories.")
                elif existing:
                    cd["category"], cd["new_category"], cat, new_cat = existing, "", existing, ""
            if new_sub and cat and not self.errors:
                existing = Category.objects.filter(parent=cat, name__iexact=new_sub).first()
                if existing and not existing.is_active:
                    self.add_error("new_subcategory", f"“{existing.name}” already exists but is inactive. Reactivate it under Ticket categories.")
                elif existing:
                    cd["subcategory"], cd["new_subcategory"], sub = existing, "", existing
        if cat and sub and sub.parent_id != cat.pk:
            self.add_error("subcategory", "The subcategory does not belong to the selected category.")
        return cd


class TicketCreateForm(AttachmentsMixin, _TicketFieldsForm):
    requester = forms.ModelChoiceField(User.objects.none(), required=False, label="Requester", widget=RequesterSelect)
    file = MultipleFileField(required=False, label="Attachments")

    class Meta(_TicketFieldsForm.Meta):
        fields = ["title", "description", "category", "subcategory", "priority", "requester"]

    field_order = ["title", "description", "category", "new_category", "subcategory", "new_subcategory",
                   "priority", "requester", "file"]

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self._setup_categories()
        self.fields["priority"].initial = Ticket.Priority.MEDIUM
        if not user.has_perm("tickets.change_ticket"):
            del self.fields["priority"]  # requesters cannot set priority; staff triage it
        if can_choose_requester(user):
            qs = requester_choices(user)
            field = self.fields["requester"]
            field.queryset = qs
            field.label_from_instance = user_label
            field.empty_label = "— Myself —"
            if qs.count() > settings.REQUESTER_CHOICES_INLINE_MAX:
                field.widget.search_queryset, field.widget.empty_label = qs, field.empty_label
                field.widget.attrs.update({"data-search-url": reverse("tickets:requester_search"), "data-searchable": ""})
                field.help_text = "Type part of a name, username or e-mail address, then choose the person."
        else:
            del self.fields["requester"]
        if not user.has_perm("tickets.add_ticketattachment"):
            del self.fields["file"]
        self._setup_attachments()
        if user.has_perm("tickets.add_category"):
            self._add_new_category_fields()
        self.order_fields(self.field_order)

    def clean_title(self):
        return self.cleaned_data["title"].strip()

    def get_requester(self):
        return self.cleaned_data.get("requester") or self.user

    def get_priority(self):
        return self.cleaned_data.get("priority") or Ticket.Priority.MEDIUM


class TicketEditForm(_TicketFieldsForm):
    field_order = ["title", "description", "category", "new_category", "subcategory", "new_subcategory", "priority"]

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_categories(current=self.instance)
        if user.has_perm("tickets.add_category"):
            self._add_new_category_fields()
        self.order_fields(self.field_order)


class AssignForm(BootstrapFormMixin, forms.Form):
    assignee = forms.ModelChoiceField(
        User.objects.none(), required=False, empty_label="— Unassigned —", widget=AssigneeSelect,
        help_text="Organisation staff first, then vendor staff grouped by vendor. Choosing a vendor user sets the "
                  "vendor below to that user's vendor.")
    vendor = forms.ModelChoiceField(Vendor.objects.none(), required=False, empty_label="— No vendor —")

    def __init__(self, *args, actor, ticket, **kwargs):
        kwargs.setdefault("initial", {"assignee": ticket.assignee_id, "vendor": ticket.vendor_id})
        super().__init__(*args, **kwargs)
        users = (User.objects.filter(Q(pk__in=services.assignable_users(actor).values("pk")) | Q(pk=ticket.assignee_id))
                 .select_related("vendor"))
        field = self.fields["assignee"]
        field.queryset = users.order_by("username")
        field.label_from_instance = services.assignee_label
        field.choices = [("", field.empty_label)] + self._groups(users)
        field.widget.vendor_map = {str(u.pk): u.vendor_id for u in users if u.vendor_id}
        vendors = Vendor.objects.filter(Q(status="active") | Q(pk=ticket.vendor_id)).order_by("name")
        self.fields["vendor"].queryset = vendors
        field.widget.attrs["data-assignee-select"] = ""
        self.fields["vendor"].widget.attrs["data-vendor-select"] = ""

    @staticmethod
    def _groups(users):
        """Organisation staff first, then vendor staff grouped by vendor (optgroups)."""
        internal, by_vendor = [], {}
        for u in sorted(users, key=lambda u: (u.display_name.lower(), u.username)):
            if u.vendor_id:
                by_vendor.setdefault(u.vendor.name, []).append((str(u.pk), services.assignee_label(u)))
            else:
                internal.append((str(u.pk), services.assignee_label(u)))
        groups = [("Organisation staff", internal)] if internal else []
        return groups + [(f"Vendor: {name}", opts) for name, opts in sorted(by_vendor.items(), key=lambda kv: kv[0].lower())]

    @classmethod
    def grouped_choices(cls, actor):
        """Assignee optgroups for the ticket-list bulk bar (no current ticket)."""
        return cls._groups(services.assignable_users(actor).select_related("vendor"))

    def clean(self):
        data = super().clean()
        assignee, vendor = data.get("assignee"), data.get("vendor")
        if assignee is not None and assignee.vendor_id and vendor is not None and vendor.pk != assignee.vendor_id:
            self.add_error("vendor", f"{assignee.display_name} works for {assignee.vendor.name}. Choose "
                                     f"{assignee.vendor.name} or leave the vendor empty.")
        return data


class StatusForm(BootstrapFormMixin, forms.Form):
    status = forms.ChoiceField(choices=())
    resolution = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}),
                                 label="Resolution", help_text="Required when resolving or closing (unless one is already recorded).")
    reason = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}),
                             label="Reason for reopening", help_text="Required when reopening.")

    def __init__(self, *args, user, ticket, **kwargs):
        super().__init__(*args, **kwargs)
        self.ticket = ticket
        self.fields["status"].choices = services.allowed_status_choices(user, ticket)
        if ticket.resolution:
            self.fields["resolution"].initial = ""
            self.fields["resolution"].help_text = "A resolution is already recorded; enter text only to replace it."


class ApproveForm(BootstrapFormMixin, forms.Form):
    """Approval of a vendor-raised ticket; the approver confirms or sets the priority (vendors cannot set it)."""

    priority = forms.ChoiceField(choices=Ticket.Priority.choices, label="Priority")

    def __init__(self, *args, ticket, **kwargs):
        kwargs.setdefault("initial", {"priority": ticket.priority})
        super().__init__(*args, **kwargs)


class RejectForm(BootstrapFormMixin, forms.Form):
    reason = forms.CharField(label="Reason", min_length=services.REJECT_REASON_MIN, max_length=2000,
                             widget=forms.Textarea(attrs={"rows": 3}),
                             help_text="Shown to the vendor on the ticket. The ticket becomes read-only.")

    def clean_reason(self):
        return self.cleaned_data["reason"].strip()


class CommentForm(AttachmentsMixin, BootstrapFormMixin, forms.Form):
    body = forms.CharField(widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Write a comment…"}), max_length=5000, label="Comment")
    is_internal = forms.BooleanField(required=False, label="Internal note (hidden from the requester)")
    file = MultipleFileField(required=False, label="Attachments")

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if not user.has_perm("tickets.add_internal_note"):
            del self.fields["is_internal"]
        if not user.has_perm("tickets.add_ticketattachment"):
            del self.fields["file"]
        self._setup_attachments()

    def clean_body(self):
        body = self.cleaned_data["body"].strip()
        if not body:
            raise forms.ValidationError("Please write a comment.")
        return body


class DepartmentChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return obj.full_path + ("" if obj.is_active else " (inactive - ignored)")


class CategoryForm(BootstrapFormMixin, forms.ModelForm):
    # Who receives "New ticket" for this category - notification recipients only (no assignment, routing,
    # visibility or permission effect). docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md
    handling_departments = DepartmentChoiceField(
        queryset=Department.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        label="Handling departments (new-ticket alerts only)",
        help_text="Ticket assigners in the selected departments are told about new tickets in this category. "
                  "Sub-departments are only included when selected. This does not assign or route tickets. "
                  "Leave empty to notify all ticket assigners.")

    class Meta:
        model = Category
        fields = ["name", "parent", "is_active", "handling_departments"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        qs = Category.objects.filter(parent__isnull=True)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        self.fields["parent"].queryset = qs.order_by("name")
        self.fields["parent"].empty_label = "— None (top-level category) —"
        # active departments, plus inactive ones that are still mapped (shown as inactive until removed)
        mapped = list(self.instance.handling_departments.values_list("pk", flat=True)) if self.instance.pk else []
        departments = Department.objects.filter(Q(is_active=True) | Q(pk__in=mapped))
        self.fields["handling_departments"].queryset = departments
        # labels from one query of all departments (full path without a query per parent)
        every = {d.pk: d for d in Department.objects.only("pk", "name", "parent", "is_active")}

        def label(d):
            parts, seen, node = [], set(), d
            while node is not None and node.pk not in seen:
                parts.append(node.name)
                seen.add(node.pk)
                node = every.get(node.parent_id)
            return " / ".join(reversed(parts)) + ("" if d.is_active else " (inactive - ignored)")
        self.fields["handling_departments"].choices = sorted(
            ((d.pk, label(d)) for d in departments), key=lambda choice: choice[1].lower())
        if self.instance.pk and self.instance.parent_id or self.initial.get("parent") or self.data.get("parent"):
            self.fields["handling_departments"].help_text += " For a subcategory, leave empty to use the parent category's departments."

    def clean_name(self):
        return self.cleaned_data["name"].strip()


def assignee_filter_people(user, visible):
    """People who are the assignee of at least one ticket the user may see, by username (ticket list filter).

    For people who see every ticket, ask "has at least one assigned ticket" per user (EXISTS on the assignee index)
    instead of joining every ticket and removing duplicates: 100 -> 2 ms on SQLite, 323 -> 25 ms on PostgreSQL at
    100,000 tickets (audit PERF-008, Dec 2026). For everyone else the join over their few visible tickets stays: it is
    the faster form there (EXISTS would probe the visibility rule once per user). Same people, same order."""
    if user is None or services.sees_every_ticket(user):
        people = User.objects.filter(Exists(Ticket.objects.filter(assignee=OuterRef("pk"))))
    else:
        people = User.objects.filter(assigned_tickets__in=visible.values("pk")).distinct()
    return people.order_by("username").select_related("vendor")


class TicketFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Number, title, requester"}))
    status = forms.ChoiceField(required=False)
    priority = forms.ChoiceField(required=False, choices=[("", "All priorities")] + list(Ticket.Priority.choices))
    category = forms.ModelChoiceField(Category.objects.filter(parent__isnull=True).order_by("name"), required=False, empty_label="All categories")
    subcategory = subcategory_filter_field()
    assignee = forms.ChoiceField(required=False, widget=LongPeopleSelect)
    vendor = forms.ModelChoiceField(Vendor.objects.order_by("name"), required=False, empty_label="All vendors")
    department = forms.ModelChoiceField(Department.objects.order_by("name"), required=False, empty_label="All departments",
                                        label="Requester department")
    created_from = forms.DateField(required=False, label="Created from", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    created_to = forms.DateField(required=False, label="Created to", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = ([("", "All statuses"), ("active", "Not resolved/closed")] + list(Ticket.Status.choices))
        setup_category_filters(self)
        visible = services.visible_tickets(user) if user is not None else Ticket.objects.all()
        if user is not None and user.vendor_id:
            del self.fields["vendor"]  # vendor users must not see other vendors
            del self.fields["department"]  # nor the organisation's departments
        people = [(str(u.pk), services.assignee_label(u)) for u in assignee_filter_people(user, visible)]
        field = self.fields["assignee"]
        field.choices = [("", "Anyone"), ("me", "Me"), ("none", "Unassigned")] + people
        if user is not None and len(people) > settings.REQUESTER_CHOICES_INLINE_MAX:
            field.widget.search_url = reverse("tickets:assignee_search")
            field.widget.attrs.update({"data-search-url": field.widget.search_url, "data-searchable": ""})

    def clean(self):
        data = super().clean()
        start, end = data.get("created_from"), data.get("created_to")
        if start and end and start > end:
            self.add_error("created_to", "The end date must be on or after the start date.")
        return clean_category_filters(self, data)

