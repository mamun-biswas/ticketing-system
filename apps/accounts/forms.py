from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm, SetPasswordForm
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db.models import Q

from apps.common.forms import BootstrapFormMixin

from apps.vendors.models import Vendor

from . import services
from .models import Department, User
from .roles import AUDIENCE_INTERNAL, AUDIENCE_VENDOR, ROLE_NAME_MAX_LENGTH, VENDOR_PERMISSION_NOTES


def audience_choices():
    """Who a user or role is for, in the words used on the forms (Dec 2026)."""
    return [(AUDIENCE_INTERNAL, f"Internal organisation user ({settings.APP_SHORT_NAME})"), (AUDIENCE_VENDOR, "Vendor user")]


def password_help():
    """Password rules in plain words; the length follows settings.PASSWORD_MIN_LENGTH."""
    return f"At least {settings.PASSWORD_MIN_LENGTH} characters, not too common, not entirely numeric."


class StyledSetPasswordForm(BootstrapFormMixin, SetPasswordForm):
    pass


class StyledPasswordChangeForm(BootstrapFormMixin, PasswordChangeForm):
    """Own password change; ends a mandatory change (audit SEC-015), which needs a password that is really new."""

    def clean_new_password1(self):
        password = self.cleaned_data.get("new_password1")
        if password and self.user.must_change_password and self.user.check_password(password):
            raise ValidationError("Choose a password that is different from the current one.", code="password_unchanged")
        return password

    def save(self, commit=True):
        self.user.must_change_password = False  # saved together with the new password
        return super().save(commit=commit)


class _UserBaseForm(BootstrapFormMixin, forms.ModelForm):
    email = forms.EmailField(required=True)
    roles = forms.ModelMultipleChoiceField(
        queryset=Group.objects.order_by("name"), required=False, widget=forms.CheckboxSelectMultiple
    )
    user_type = forms.ChoiceField(
        label="User type", choices=(), help_text="Internal organisation users work for the organisation; vendor users "
        "are staff of an external vendor. The roles you can give depend on this.")
    vendor = forms.ModelChoiceField(
        Vendor.objects.none(), required=False, label="Vendor organisation", empty_label="— Select a vendor —",
        help_text="Vendor users see only their vendor's tickets and incidents; tickets they raise wait for approval by "
                  "the organisation.")

    def __init__(self, *args, actor, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        current = self.instance.department_id
        self.fields["department"].queryset = Department.objects.filter(
            Q(is_active=True) | Q(pk=current)
        ).order_by("name")
        self.fields["department"].empty_label = "— None —"
        self.fields["vendor"].queryset = Vendor.objects.filter(
            Q(status="active") | Q(pk=self.instance.vendor_id)).order_by("name")
        self.fields["user_type"].choices = audience_choices()
        if not self.is_bound:
            self.fields["user_type"].initial = services.user_audience(self.instance)
        elif not self.data.get(self.add_prefix("user_type")):
            self.fields["user_type"].required = False  # older clients that only send "vendor": clean_user_type decides
        self.role_audiences = services.audience_by_role()
        self.can_assign_roles = actor.has_perm("accounts.assign_user_roles")
        if not self.can_assign_roles:
            del self.fields["roles"]
        else:
            # only roles within the actor's own permissions can be given or taken away (audit SEC-008)
            self.assignable_role_ids = set(services.assignable_roles(actor).values_list("pk", flat=True))
            self.fields["roles"].queryset = Group.objects.filter(pk__in=self.assignable_role_ids).order_by("name")
            if self.instance.pk:
                self.fields["roles"].initial = [pk for pk in self.instance.groups.values_list("pk", flat=True)
                                                if pk in self.assignable_role_ids]

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise ValidationError("A user with this email address already exists.")
        return email

    def clean_user_type(self):
        value = self.cleaned_data.get("user_type")
        if not value:  # not sent (older clients): a vendor organisation or a vendor role means a vendor user
            role_ids = {int(v) for v in self.data.getlist(self.add_prefix("roles")) if str(v).isdigit()} \
                if "roles" in self.fields and hasattr(self.data, "getlist") else set()
            vendor_role = any(self.role_audiences.get(pk) == AUDIENCE_VENDOR for pk in role_ids)
            value = AUDIENCE_VENDOR if self.data.get(self.add_prefix("vendor")) or vendor_role else AUDIENCE_INTERNAL
        return value

    def role_options(self):
        """[(checkbox subwidget, audience), ...] so the page can show only the roles for the chosen user type."""
        return [(choice, self.role_audiences.get(int(str(choice.data["value"])), AUDIENCE_INTERNAL))
                for choice in self["roles"]]

    def selected_type(self):
        value = self["user_type"].value()
        return value if value in (AUDIENCE_INTERNAL, AUDIENCE_VENDOR) else AUDIENCE_INTERNAL

    def clean(self):
        cd = super().clean()
        vendor = cd.get("vendor")
        if "roles" in self.fields:
            if "roles" in self.errors:
                return cd
            roles = list(cd.get("roles", [])) + ([g for g in self.instance.groups.all()
                                                   if g.pk not in self.assignable_role_ids] if self.instance.pk else [])
            where = "roles"
        else:  # actor cannot change roles: judge by the roles the user already has
            roles = list(self.instance.groups.all()) if self.instance.pk else []
            where = "user_type"
        if self._is_bound_type_vendor(cd):
            if not vendor:
                self.add_error("vendor", "A vendor user must belong to a vendor organisation. Select it.")
            wrong = services.wrong_roles(AUDIENCE_VENDOR, roles)
            if wrong:
                self.add_error(where, "Vendor users can only have the roles for vendor users (such as “Vendor User”). Remove: " + ", ".join(wrong) + ".")
        else:
            cd["vendor"] = None  # internal organisation users never belong to a vendor
            wrong = services.wrong_roles(AUDIENCE_INTERNAL, roles)
            if wrong:
                self.add_error(where, "Internal organisation users cannot have roles for vendor users. Remove: "
                               + ", ".join(wrong) + ".")
        return cd

    def _is_bound_type_vendor(self, cd):
        return cd.get("user_type") == AUDIENCE_VENDOR

    def clean_employee_id(self):
        value = (self.cleaned_data.get("employee_id") or "").strip()
        return value or None

    def _save_roles(self, user):
        if self.can_assign_roles:
            # roles the actor may not change stay exactly as they are
            kept = [g for g in user.groups.all() if g.pk not in self.assignable_role_ids] if user.pk else []
            user.groups.set(list(self.cleaned_data.get("roles", [])) + kept)


class UserCreateForm(_UserBaseForm):
    password1 = forms.CharField(
        label="Password", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Confirm password", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "employee_id",
                  "designation", "phone", "department", "vendor", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].help_text = password_help()
        self.fields["password1"].widget.attrs["minlength"] = settings.PASSWORD_MIN_LENGTH

    def clean_password2(self):
        p1, p2 = self.cleaned_data.get("password1"), self.cleaned_data.get("password2")
        if p1 and p2 and p1 != p2:
            raise ValidationError("The two password fields didn't match.")
        return p2

    def _post_clean(self):
        super()._post_clean()
        password = self.cleaned_data.get("password2")
        if password:
            try:
                validate_password(password, self.instance)
            except ValidationError as exc:
                self.add_error("password2", exc)

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password1"])
        user.must_change_password = True  # the administrator knows this password (audit SEC-015)
        if commit:
            user.save()
            self._save_roles(user)
        return user


class UserUpdateForm(_UserBaseForm):
    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "employee_id",
                  "designation", "phone", "department", "vendor", "is_active"]

    def clean_is_active(self):
        active = self.cleaned_data["is_active"]
        if not active and self.instance.pk == self.actor.pk:
            raise ValidationError("You cannot deactivate your own account.")
        return active

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            self._save_roles(user)
        return user


class ProfileForm(BootstrapFormMixin, forms.ModelForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "phone"]

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise ValidationError("A user with this email address already exists.")
        return email


class UserFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search",
                        widget=forms.TextInput(attrs={"placeholder": "Name, username, email, employee ID"}))
    department = forms.ModelChoiceField(Department.objects.order_by("name"), required=False,
                                        empty_label="All departments")
    role = forms.ModelChoiceField(Group.objects.order_by("name"), required=False, empty_label="All roles")
    vendor = forms.ModelChoiceField(Vendor.objects.order_by("name"), required=False, empty_label="All vendors")
    status = forms.ChoiceField(required=False, choices=[("", "All statuses"), ("active", "Active"), ("inactive", "Inactive")])


class DepartmentFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Name or code"}))
    status = forms.ChoiceField(required=False, choices=[("", "All statuses"), ("active", "Active"), ("inactive", "Inactive")])


class DepartmentForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Department
        fields = ["name", "code", "parent", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        qs = Department.objects.filter(is_active=True)
        if self.instance.pk:
            exclude = {self.instance.pk} | self.instance.get_descendant_ids()
            qs = Department.objects.filter(Q(is_active=True) | Q(pk=self.instance.parent_id)).exclude(pk__in=exclude)
        self.fields["parent"].queryset = qs.order_by("name")
        self.fields["parent"].empty_label = "— None (top level) —"

    def clean_name(self):
        return self.cleaned_data["name"].strip()


class LockoutAuthenticationForm(AuthenticationForm):
    """Sign-in form that tells the person when their account or address is temporarily locked (Phase 10)."""

    locked_minutes = 0

    def clean(self):
        from apps.audit_logs.models import LoginEvent
        from apps.audit_logs.services import lockout_state, record_login_event

        username = self.cleaned_data.get("username")
        if username:
            locked, minutes = lockout_state(username, self.request)
            if locked:
                self.locked_minutes = minutes
                record_login_event(event=LoginEvent.BLOCKED, request=self.request, username=username)
                raise ValidationError(
                    "Too many failed sign-in attempts. Wait %(minutes)s minute(s) and try again, or ask an administrator.",
                    code="locked", params={"minutes": minutes})
        return super().clean()


# Django's built-in names for role (Group) permissions say "group"; the application calls them roles.
PERMISSION_LABELS = {("auth", "add_group"): "Can create custom roles", ("auth", "change_group"): "Can edit custom roles",
                     ("auth", "delete_group"): "Can delete custom roles", ("auth", "view_group"): "Can view roles"}


def permission_label(perm):
    return PERMISSION_LABELS.get((perm.content_type.app_label, perm.codename), perm.name)


class PermissionChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return permission_label(obj)


class RoleForm(BootstrapFormMixin, forms.Form):
    """Custom role: who it is for, a name and one or more permissions, offered grouped by module (Dec 2026).

    Roles for vendor users offer every permission of Tickets, Incidents and Knowledge base; the page
    hides the others when "Vendor users" is chosen and the server checks again. Who a role is for cannot change while
    users have it. When editing, permissions of the role that the actor may not change (`locked`) are kept as they are.
    """
    audience = forms.ChoiceField(label="Role for", widget=forms.RadioSelect, initial=AUDIENCE_INTERNAL,
                                 help_text="Roles for vendor users can use every Tickets, Incidents and Knowledge base "
                                           "permission. Vendor users always see only their vendor's work, and tickets "
                                           "they raise always wait for approval.")
    name = forms.CharField(label="Role name", max_length=ROLE_NAME_MAX_LENGTH,
                           help_text="For example “Helpdesk Lead”. Must differ from existing role names.")
    permissions = PermissionChoiceField(queryset=None, widget=forms.CheckboxSelectMultiple, label="Permissions",
                                        required=False)

    def __init__(self, *args, actor, role=None, **kwargs):
        self.actor, self.role = actor, role
        self.role_audience = services.role_audience(role) if role is not None else None
        if role is not None:  # also when bound: a disabled "Role for" field takes its value from here
            kwargs["initial"] = {"name": role.name, "audience": self.role_audience,
                                 "permissions": list(role.permissions.values_list("pk", flat=True))}
        super().__init__(*args, **kwargs)
        if self.is_bound and not self.data.get(self.add_prefix("audience")):
            self.fields["audience"].required = False  # older clients: clean_audience keeps the role's / internal
        self.fields["audience"].choices = [(AUDIENCE_INTERNAL, f"Internal organisation users ({settings.APP_SHORT_NAME})"),
                                           (AUDIENCE_VENDOR, "Vendor users")]
        self.fields["audience"].widget.attrs["class"] = "form-check-input"  # radio cards, see accounts/role_form.html
        self.audience_locked = role is not None and role.user_set.exists()
        if self.audience_locked:
            self.fields["audience"].disabled = True
            self.fields["audience"].help_text = "Users have this role, so who it is for cannot change."
        self.fields["permissions"].queryset = services.assignable_permissions(actor)
        self.vendor_ok = set(services.assignable_permissions(actor, AUDIENCE_VENDOR).values_list("pk", flat=True))
        self.locked = services.locked_permissions(actor, role) if role is not None else []
        for perm in self.locked:
            perm.label = permission_label(perm)

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if len(name) < 3:
            raise ValidationError("Enter at least 3 characters.")
        if services.role_name_taken(name, exclude=self.role):
            raise ValidationError("A role with this name already exists.")
        return name

    def clean_audience(self):
        return self.cleaned_data.get("audience") or self.role_audience or AUDIENCE_INTERNAL

    def clean_permissions(self):
        chosen = self.cleaned_data["permissions"]
        if not chosen and not self.locked:
            raise ValidationError("Select at least one permission.")
        return chosen

    def clean(self):
        cd = super().clean()
        if cd.get("audience") == AUDIENCE_VENDOR and "permissions" in cd:
            wrong = [permission_label(p) for p in cd["permissions"] if p.pk not in self.vendor_ok]
            if wrong:
                self.add_error("permissions", "Roles for vendor users can only have Tickets, Incidents and Knowledge "
                                              "base permissions. Remove: " + "; ".join(wrong) + ".")
        return cd

    def selected_audience(self):
        value = self["audience"].value()
        return value if value in (AUDIENCE_INTERNAL, AUDIENCE_VENDOR) else AUDIENCE_INTERNAL

    def grouped_permissions(self):
        """[(app_label, vendor_ok, [(checkbox subwidget, vendor_ok, vendor_note), ...]), ...] in module order.

        vendor_ok marks what a role for vendor users may have, so the page can hide the rest; vendor_note is
        (title, detail) from roles.VENDOR_PERMISSION_NOTES, shown only for roles for vendor users."""
        perms = {p.pk: p for p in self.fields["permissions"].queryset}
        groups = {}
        for widget in self["permissions"]:
            pk = int(str(widget.data["value"]))
            perm = perms[pk]
            note = VENDOR_PERMISSION_NOTES.get((perm.content_type.app_label, perm.codename))
            groups.setdefault(perm.content_type.app_label, []).append((widget, pk in self.vendor_ok, note))
        return [(app, any(ok for _, ok, _ in items), items) for app, items in groups.items()]



class RoleDeleteForm(BootstrapFormMixin, forms.Form):
    """Delete a custom role: optionally move its members to another role; otherwise confirm they lose it."""
    replacement = forms.ModelChoiceField(
        queryset=None, required=False, label="Give the members this role instead",
        empty_label="— No replacement: members just lose this role —")
    confirm = forms.BooleanField(required=False, label="I understand that the members lose this role and its permissions.")

    def __init__(self, *args, actor, role, members, **kwargs):
        super().__init__(*args, **kwargs)
        self.members = members
        self.fields["replacement"].queryset = services.replacement_roles(role).filter(
            pk__in=services.assignable_roles(actor).values("pk"))
        if not members or not actor.has_perm("accounts.assign_user_roles"):
            del self.fields["replacement"]
        if not members:
            del self.fields["confirm"]

    def clean(self):
        cd = super().clean()
        if self.members and not cd.get("replacement") and not cd.get("confirm"):
            self.add_error("confirm", "Tick this box, or choose a role for the members.")
        return cd
