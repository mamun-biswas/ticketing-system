from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.models import TimeStampedModel

phone_validator = RegexValidator(
    r"^[0-9+\-()\s]{6,20}$", "Enter a valid phone number (digits, spaces, +, -, parentheses)."
)


class Department(TimeStampedModel):
    """Organisational department/section. Supports a parent for hierarchy."""

    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, unique=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"), name="uniq_department_name_ci",
                violation_error_message="A department with this name already exists.",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def full_path(self):
        parts, seen, node = [], set(), self
        while node is not None and node.pk not in seen:
            parts.append(node.name)
            seen.add(node.pk)
            node = node.parent
        return " / ".join(reversed(parts))

    def get_descendant_ids(self):
        """IDs of all descendants (used to prevent cycles)."""
        children_map = {}
        for pk, parent_id in Department.objects.values_list("pk", "parent_id"):
            children_map.setdefault(parent_id, []).append(pk)
        result, stack = set(), [self.pk]
        while stack:
            for child in children_map.get(stack.pop(), []):
                if child not in result:
                    result.add(child)
                    stack.append(child)
        return result

    def clean(self):
        super().clean()
        if self.code:
            self.code = self.code.strip().upper()
        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "A department cannot be its own parent."})
            if self.pk and self.parent_id in self.get_descendant_ids():
                raise ValidationError({"parent": "The parent cannot be one of this department's sub-departments."})


class User(AbstractUser):
    """Project user. Roles are Django Groups (see docs/ARCHITECTURE.md)."""

    employee_id = models.CharField(max_length=30, unique=True, null=True, blank=True)
    designation = models.CharField(max_length=100, blank=True)
    phone = models.CharField(max_length=20, blank=True, validators=[phone_validator])
    department = models.ForeignKey(
        Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="users"
    )
    # Set for staff of an external vendor organisation ("vendor users"); they only see tickets assigned to it.
    vendor = models.ForeignKey("vendors.Vendor", null=True, blank=True, on_delete=models.PROTECT,
                               related_name="users")
    # Somebody else knows the password (audit SEC-015, Dec 2026): set when an administrator creates the account or resets
    # the password, cleared when the person chooses an own one. `PasswordChangeRequiredMiddleware` enforces it. The
    # database default keeps the previous release working after a rollback.
    must_change_password = models.BooleanField(default=False, db_default=False, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "accounts_user"
        permissions = [
            ("assign_user_roles", "Can assign roles to users"),
            ("reset_user_password", "Can reset another user's password"),
        ]
        constraints = [
            models.UniqueConstraint(
                Lower("email"), condition=~models.Q(email=""), name="uniq_user_email_ci",
                violation_error_message="A user with this email address already exists.",
            ),
        ]

    @property
    def is_vendor_user(self):
        return self.vendor_id is not None

    @property
    def display_name(self):
        return self.get_full_name() or self.get_username()


class RoleProfile(models.Model):
    """Who a role (Group) is for (Dec 2026): internal organisation users or vendor users.

    A role without a profile counts as internal (see services.role_audience). Vendor roles may only hold the
    permissions of roles.VENDOR_ROLE_PERMISSION_MODULES and can only be given to vendor users, and the other way round.
    """

    class Audience(models.TextChoices):
        INTERNAL = "internal", "Internal organisation users"
        VENDOR = "vendor", "Vendor users"

    role = models.OneToOneField("auth.Group", on_delete=models.CASCADE, related_name="profile")
    audience = models.CharField(max_length=10, choices=Audience.choices, default=Audience.INTERNAL)

    class Meta:
        db_table = "accounts_roleprofile"

    def __str__(self):
        return f"{self.role.name}: {self.get_audience_display()}"

