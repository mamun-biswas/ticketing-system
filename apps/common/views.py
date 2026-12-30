from functools import wraps

from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction


class PermMixin(LoginRequiredMixin, PermissionRequiredMixin):
    """Anonymous -> redirect to login; authenticated without permission -> 403."""
    raise_exception = False


def unique_name_errors(form_valid):
    """Decorator for `form_valid` of create/edit views of records with a unique name: when somebody else saves the same
    name between the form's check and this save, show the form's normal message instead of an error page (audit DB-010,
    Dec 2026)."""

    @wraps(form_valid)
    def wrapper(self, form):
        try:
            with transaction.atomic():
                return form_valid(self, form)
        except IntegrityError:
            try:
                form.instance.validate_constraints()
            except ValidationError as exc:
                form.add_error(None, exc)
                return self.form_invalid(form)
            raise
    return wrapper


class SortMixin:
    """Whitelisted column sorting for list views (`?sort=key` ascending, `?sort=-key` descending).

    Set `sorts = {key: (order_by fields...)}` and `default_sort`. Call `self.apply_sort(qs)` at the end of
    `get_queryset`; use `self.sort` (current value) and `self.sort_urls()` (key -> "?..." link that keeps the
    other GET parameters, drops the page and toggles the direction for the active column) in the template.
    Descending flips every field, so a secondary "-created_at" becomes ascending - mirrors the whole order.
    """

    sorts: dict = {}
    default_sort = ""

    def apply_sort(self, qs):
        raw = self.request.GET.get("sort", self.default_sort)
        key = raw.lstrip("-")
        if key not in self.sorts or raw.count("-") > 1:
            raw = self.default_sort
            key = raw.lstrip("-")
        self.sort = raw
        fields = self.sorts[key]
        if raw.startswith("-"):
            fields = tuple(f[1:] if f.startswith("-") else f"-{f}" for f in fields)
        return qs.order_by(*fields)

    def sort_urls(self):
        params = self.request.GET.copy()
        params.pop("page", None)
        urls = {}
        for key in self.sorts:
            p = params.copy()
            p["sort"] = f"-{key}" if self.sort == key else key
            urls[key] = "?" + p.urlencode()
        return urls


def querystring_without_page(request):
    params = request.GET.copy()
    params.pop("page", None)
    return params.urlencode()


def filter_chips(request, form, names):
    """Active GET filters as (label, shown value, url without that filter) for removable chips above a list."""
    if not form.is_valid():
        return []
    chips = []
    for name in names:
        if name not in form.fields or not form.cleaned_data.get(name):
            continue
        field, value = form.fields[name], form.cleaned_data[name]
        if hasattr(field, "choices") and not hasattr(value, "pk"):
            shown = dict((str(k), v) for k, v in field.choices).get(str(value), value)
        elif hasattr(value, "strftime"):
            shown = value.strftime("%d %b %Y")
        else:
            shown = str(value)
        params = request.GET.copy()
        params.pop(name, None)
        params.pop("page", None)
        chips.append((field.label or name.title(), shown, "?" + params.urlencode()))
    return chips


class PageSizeMixin:
    """ListView mixin: `?per_page=` chooses the rows per page from PAGE_SIZES (anything else -> default)."""

    PAGE_SIZES = (10, 20, 50, 100)
    default_page_size = 20

    def get_paginate_by(self, queryset):
        try:
            size = int(self.request.GET.get("per_page", self.default_page_size))
        except (TypeError, ValueError):
            size = self.default_page_size
        self.per_page = size if size in self.PAGE_SIZES else self.default_page_size
        return self.per_page

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(page_sizes=self.PAGE_SIZES, per_page=getattr(self, "per_page", self.default_page_size))
        return ctx
