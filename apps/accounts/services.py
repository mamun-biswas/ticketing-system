"""Business rules for user management (views stay thin)."""
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone

from .models import RoleProfile, User
from .roles import (AUDIENCE_INTERNAL, AUDIENCE_VENDOR, DEFAULT_ROLE_NAMES, ROLE_PERMISSION_MODULES,
                    VENDOR_DEFAULT_ROLES, VENDOR_ROLE_PERMISSION_MODULES)

AUDIENCES = (AUDIENCE_INTERNAL, AUDIENCE_VENDOR)


def visible_users(actor):
    """Users the actor may see/manage. Superuser accounts are hidden from non-superusers."""
    qs = User.objects.all()
    if not actor.is_superuser:
        qs = qs.filter(is_superuser=False)
    return qs


# ------------------------------------------------------------------ delegation limits (audit SEC-008, Dec 2026)
# A person who manages users may only give roles - and only manage users - within their own permissions, the same
# rule role editing already follows (`assignable_permissions`). Default roles are unaffected: only the System
# Administrator role holds the user-management permissions, and it holds every permission.
# Permissions are read from roles and direct grants, never with `get_all_permissions()`: Django reports *no*
# permissions for a deactivated account, which would make a deactivated administrator look harmless.

def _permission_names(user_ids):
    """{user id: {"app_label.codename", ...}} from roles and direct grants, whether the account is active or not."""
    result = {pk: set() for pk in user_ids}
    via_roles = User.groups.through.objects.filter(user_id__in=user_ids, group__permissions__isnull=False).values_list(
        "user_id", "group__permissions__content_type__app_label", "group__permissions__codename")
    direct = User.user_permissions.through.objects.filter(user_id__in=user_ids).values_list(
        "user_id", "permission__content_type__app_label", "permission__codename")
    for rows in (via_roles, direct):
        for pk, app_label, codename in rows:
            result[pk].add(f"{app_label}.{codename}")
    return result


def _actor_permissions(actor):
    return actor.get_all_permissions() if actor.is_active else set()


def assignable_roles(actor):
    """Roles the actor may give or take away: every role for a superuser, otherwise the roles whose permissions the
    actor holds himself."""
    roles = Group.objects.order_by("name")
    if actor.is_superuser:
        return roles
    own = _actor_permissions(actor)
    needed = {}
    for pk, app_label, codename in Group.permissions.through.objects.values_list(
            "group_id", "permission__content_type__app_label", "permission__codename"):
        needed.setdefault(pk, set()).add(f"{app_label}.{codename}")
    return roles.exclude(pk__in=[pk for pk, perms in needed.items() if not perms <= own])


def unmanageable_user_ids(actor, users):
    """Ids of the given users the actor may not edit, activate/deactivate or reset the password of: superusers (for
    non-superusers) and users holding a permission the actor does not hold."""
    users = list(users)
    if actor.is_superuser:
        return set()
    own = _actor_permissions(actor)
    held = _permission_names([u.pk for u in users])
    return {u.pk for u in users if u.is_superuser or not held[u.pk] <= own}


def can_manage_user(actor, target):
    return target.pk not in unmanageable_user_ids(actor, [target])


def check_can_manage_user(actor, target):
    if not can_manage_user(actor, target):
        raise PermissionDenied("You cannot change a user who has permissions you do not have yourself.")


def set_user_active(*, actor, target, active):
    """Activate/deactivate a user. Users cannot deactivate themselves."""
    if target.is_superuser and not actor.is_superuser:
        raise PermissionDenied
    check_can_manage_user(actor, target)
    if target.pk == actor.pk and not active:
        raise ValidationError("You cannot deactivate your own account.")
    target.is_active = active
    target.updated_at = timezone.now()
    target.save(update_fields=["is_active", "updated_at"])
    return target


# ---------------------------------------------------------------- custom roles (Dec 2026)
def is_custom_role(role):
    """Default roles are part of the application (code and migrations rely on them); only other roles are editable."""
    return role.name not in DEFAULT_ROLE_NAMES


# ---------------------------------------------------------------- who a role is for (Dec 2026)
def role_audience(role):
    """"internal" or "vendor". Roles without a profile (made outside the role pages) count as internal,
    except the default "Vendor User" role."""
    try:
        return role.profile.audience
    except RoleProfile.DoesNotExist:
        return AUDIENCE_VENDOR if role.name in VENDOR_DEFAULT_ROLES else AUDIENCE_INTERNAL


def _vendor_q():
    return Q(profile__audience=AUDIENCE_VENDOR) | Q(profile__isnull=True, name__in=VENDOR_DEFAULT_ROLES)


def roles_for(audience):
    """Roles that users of this kind may hold."""
    qs = Group.objects.filter(_vendor_q()) if audience == AUDIENCE_VENDOR else Group.objects.exclude(_vendor_q())
    return qs.order_by("name")


def audience_by_role():
    """{role pk: audience} for every role (one query)."""
    vendor = set(Group.objects.filter(_vendor_q()).values_list("pk", flat=True))
    return {pk: AUDIENCE_VENDOR if pk in vendor else AUDIENCE_INTERNAL for pk in Group.objects.values_list("pk", flat=True)}


def user_audience(user):
    return AUDIENCE_VENDOR if getattr(user, "vendor_id", None) else AUDIENCE_INTERNAL


def wrong_roles(audience, roles):
    """Names of `roles` that users of this kind may not hold."""
    allowed = set(roles_for(audience).values_list("pk", flat=True))
    return sorted(r.name for r in roles if r.pk not in allowed)


def assignable_permissions(actor, audience=AUDIENCE_INTERNAL):
    """Permissions that may go into a custom role created or edited by `actor`.

    Only permissions the application actually uses (held by at least one default role) from the project's modules,
    so unused Django defaults such as "Can delete ticket" are never offered. A non-superuser can only hand out
    permissions they hold themselves (no privilege escalation through a role). Roles for vendor users get every such
    permission of Tickets, Incidents and Knowledge base (roles.VENDOR_ROLE_PERMISSION_MODULES); the fixed vendor rules
    are enforced in code on User.vendor whatever the role holds.
    """
    qs = Permission.objects.filter(group__name__in=DEFAULT_ROLE_NAMES,
                                   content_type__app_label__in=ROLE_PERMISSION_MODULES).distinct()
    if audience == AUDIENCE_VENDOR:
        qs = qs.filter(content_type__app_label__in=VENDOR_ROLE_PERMISSION_MODULES)
    if not actor.is_superuser:
        own = {tuple(full.split(".", 1)) for full in actor.get_all_permissions()}
        allowed = [p.pk for p in qs.select_related("content_type") if (p.content_type.app_label, p.codename) in own]
        qs = Permission.objects.filter(pk__in=allowed)
    order = Case(*[When(content_type__app_label=label, then=Value(i)) for i, label in enumerate(ROLE_PERMISSION_MODULES)],
                 output_field=IntegerField())
    return qs.select_related("content_type").annotate(module_order=order).order_by(
        "module_order", "content_type__model", "codename")


def locked_permissions(actor, role, audience=None):
    """Permissions of `role` that `actor` may not change (not offered to them). Editing keeps them as they are."""
    offered = set(assignable_permissions(actor, audience or role_audience(role)).values_list("pk", flat=True))
    return [p for p in role.permissions.select_related("content_type").order_by("content_type__app_label", "codename")
            if p.pk not in offered]


def role_name_taken(name, exclude=None):
    qs = Group.objects.filter(name__iexact=" ".join(name.split()))
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.exists()


def _perm_key(p):
    return f"{p.content_type.app_label}.{p.codename}"


def _perm_list(perms):
    return "; ".join(sorted(_perm_key(p) for p in perms))


def _check_choices(actor, permissions, audience=AUDIENCE_INTERNAL):
    allowed = set(assignable_permissions(actor, audience).values_list("pk", flat=True))
    if any(p.pk not in allowed for p in permissions):
        raise ValidationError("Choose permissions from the list.")


def _check_audience(audience):
    if audience not in AUDIENCES:
        raise ValidationError("Choose who the role is for.")


def audience_label(audience):
    return dict(RoleProfile.Audience.choices)[audience]


def create_role(*, actor, name, permissions, audience=AUDIENCE_INTERNAL, request=None):
    """Create a custom role for internal or vendor users with the chosen permissions; one audit entry."""
    from apps.audit_logs.models import AuditAction
    from apps.audit_logs.services import log_action

    if not actor.has_perm("auth.add_group"):
        raise PermissionDenied
    name = " ".join(name.split())
    if role_name_taken(name):
        raise ValidationError("A role with this name already exists.")
    permissions = list(permissions)
    if not permissions:
        raise ValidationError("Select at least one permission.")
    _check_audience(audience)
    _check_choices(actor, permissions, audience)
    role = Group.objects.create(name=name)
    RoleProfile.objects.create(role=role, audience=audience)
    role.permissions.set(permissions)
    log_action(actor=actor, action=AuditAction.CREATE, obj=role, request=request,
               changes={"name": [None, name], "for": [None, audience_label(audience)],
                        "permissions": [None, _perm_list(permissions)]})
    return role


def _actor_keeps(actor, role, codename_full, new_permissions=None, removing_membership=False):
    """Would `actor` still hold permission `codename_full` after the role changes / is deleted?"""
    if actor.is_superuser or not actor.groups.filter(pk=role.pk).exists():
        return True
    app_label, codename = codename_full.split(".")
    via_others = Permission.objects.filter(
        content_type__app_label=app_label, codename=codename).filter(
        Q(group__in=actor.groups.exclude(pk=role.pk)) | Q(user=actor)).exists()
    if via_others:
        return True
    if removing_membership:
        return False
    return any(_perm_key(p) == codename_full for p in new_permissions)


def update_role(*, actor, role, name, permissions, audience=None, request=None):
    """Rename a custom role and replace the permissions the actor may change; others are kept. Audited.

    `audience` (who the role is for) can only change while nobody has the role; every permission must then suit
    the new audience."""
    from apps.audit_logs.models import AuditAction
    from apps.audit_logs.services import log_action

    if not actor.has_perm("auth.change_group"):
        raise PermissionDenied
    if not is_custom_role(role):
        raise PermissionDenied("Default roles cannot be changed here.")
    name = " ".join(name.split())
    if role_name_taken(name, exclude=role):
        raise ValidationError("A role with this name already exists.")
    old_audience = role_audience(role)
    audience = audience or old_audience
    _check_audience(audience)
    if audience != old_audience and role.user_set.exists():
        raise ValidationError("Users have this role, so who it is for cannot change. Create a new role instead.")
    chosen = list(permissions)
    _check_choices(actor, chosen, audience)
    locked = locked_permissions(actor, role, old_audience)
    if audience == AUDIENCE_VENDOR and audience != old_audience:
        vendor_ok = set(assignable_permissions(actor, AUDIENCE_VENDOR).values_list("pk", flat=True))
        if any(p.pk not in vendor_ok for p in locked):
            raise ValidationError("This role has permissions that roles for vendor users cannot have.")
    new_set = set(chosen) | set(locked)
    if not new_set:
        raise ValidationError("Select at least one permission.")
    if not _actor_keeps(actor, role, "auth.change_group", new_set):
        raise ValidationError("You would lose the permission to edit roles. Keep “Can edit custom roles” "
                              "in this role, or ask another administrator.")
    old_name, old_set = role.name, set(role.permissions.select_related("content_type"))
    if audience != old_audience:
        RoleProfile.objects.update_or_create(role=role, defaults={"audience": audience})
        log_action(actor=actor, action=AuditAction.UPDATE, obj=role, request=request,
                   changes={"for": [audience_label(old_audience), audience_label(audience)]})
    if name != old_name:
        role.name = name
        role.save(update_fields=["name"])
        log_action(actor=actor, action=AuditAction.UPDATE, obj=role, request=request,
                   changes={"name": [old_name, name]})
    if new_set != old_set:
        role.permissions.set(new_set)
        changes = {"permissions": [_perm_list(old_set), _perm_list(new_set)]}
        if new_set - old_set:
            changes["added"] = [None, _perm_list(new_set - old_set)]
        if old_set - new_set:
            changes["removed"] = [_perm_list(old_set - new_set), None]
        log_action(actor=actor, action=AuditAction.PERMISSION_CHANGE, obj=role, request=request, changes=changes)
    return role


def role_members(actor, role):
    """Members as the actor may see them, with their other roles and their open assigned work (for delete)."""
    from apps.incidents.models import Incident
    from apps.tickets.models import Ticket
    from apps.tickets.services import ACTIVE_STATUSES

    members = list(User.objects.filter(groups=role).order_by("username"))
    # one query each for all members (audit QUERY-012, Dec 2026: three per member before)
    ids = User.objects.filter(groups=role).order_by().values("pk")
    roles = {}
    for user_id, name in (User.groups.through.objects.filter(user__in=ids).exclude(group=role).order_by("group__name")
                          .values_list("user_id", "group__name")):
        roles.setdefault(user_id, []).append(name)
    tickets = dict(Ticket.objects.filter(assignee__in=ids, status__in=ACTIVE_STATUSES).order_by()
                   .values_list("assignee").annotate(n=Count("pk")))
    incidents = dict(Incident.objects.filter(owner__in=ids).exclude(
        status__in=(Incident.Status.RESOLVED, Incident.Status.CLOSED)).order_by().values_list("owner").annotate(n=Count("pk")))
    for m in members:
        m.other_roles, m.open_tickets, m.open_incidents = roles.get(m.pk, []), tickets.get(m.pk, 0), incidents.get(m.pk, 0)
    return members


def replacement_roles(role):
    """Roles the members of a deleted role can be moved to: roles for the same kind of user, never the role itself."""
    return roles_for(role_audience(role)).exclude(pk=role.pk)


def delete_role(*, actor, role, replacement=None, request=None):
    """Delete a custom role. Members lose it (and its permissions) - or get `replacement` instead.

    Every member's role change is audited like a change on the user form; the role deletion is audited with the
    member list. Returns (members, members left without any role).
    """
    from apps.audit_logs.models import AuditAction
    from apps.audit_logs.services import log_action

    if not actor.has_perm("auth.delete_group"):
        raise PermissionDenied
    if not is_custom_role(role):
        raise PermissionDenied("Default roles cannot be deleted.")
    if actor.groups.filter(pk=role.pk).exists() and not actor.is_superuser:
        raise ValidationError("You cannot delete a role you have yourself. Ask another administrator.")
    if replacement is not None:
        if replacement.pk == role.pk or role_audience(replacement) != role_audience(role):
            raise ValidationError("Choose another role for the members.")
        if not actor.has_perm("accounts.assign_user_roles"):
            raise PermissionDenied
        if not assignable_roles(actor).filter(pk=replacement.pk).exists():  # SEC-008
            raise PermissionDenied("You can only give roles whose permissions you have yourself.")
    members = list(User.objects.filter(groups=role).order_by("username"))
    for user in members:
        before = sorted(user.groups.values_list("name", flat=True))
        user.groups.remove(role)
        if replacement is not None:
            user.groups.add(replacement)
        after = sorted(user.groups.values_list("name", flat=True))
        log_action(actor=actor, action=AuditAction.ROLE_CHANGE, obj=user, request=request,
                   changes={"roles": [", ".join(before), ", ".join(after) or "(none)"]})
    left_without = [u for u in members if not u.groups.exists()]
    log_action(actor=actor, action=AuditAction.DELETE, obj=role, request=request,
               changes={"name": [role.name, None], "permissions": [_perm_list(role.permissions.select_related("content_type")), None],
                        "members": [", ".join(u.username for u in members) or "(none)", None],
                        "moved_to": [None, replacement.name if replacement else "(no replacement)"]})
    role.delete()
    return members, left_without
