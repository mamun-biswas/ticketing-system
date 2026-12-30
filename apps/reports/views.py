from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action

from . import exporters, services
from .forms import ReportFilterForm

PAGE_SIZE = 25
EXPORTS = {
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", exporters.to_xlsx),
    "pdf": ("application/pdf", exporters.to_pdf),
}


@login_required
@require_GET
def report_index(request):
    reports = services.available_reports(request.user)
    if not reports:
        raise PermissionDenied
    return render(request, "reports/index.html", {"reports": reports})


def _bound_data(request, form_defaults):
    data = request.GET.copy()
    for name, value in form_defaults.items():
        if not data.get(name):
            data[name] = value.isoformat() if hasattr(value, "isoformat") else str(value)
    return data


@login_required
@require_GET
def report_detail(request, key):
    report_def = services.REPORTS.get(key)
    if report_def is None:
        raise Http404
    if not services.can_use(request.user, report_def):
        raise PermissionDenied
    fmt = request.GET.get("export", "")
    if fmt and fmt not in EXPORTS:
        raise Http404
    if fmt and not request.user.has_perm("reports.export_reports"):
        raise PermissionDenied

    probe = ReportFilterForm(user=request.user, fields=report_def.filters)
    form = ReportFilterForm(_bound_data(request, {k: v for k, v in probe.defaults.items() if k in probe.fields}),
                            user=request.user, fields=report_def.filters)
    context = {"report_def": report_def, "form": form, "result": None,
                "can_export": request.user.has_perm("reports.export_reports"),
                "reports": services.available_reports(request.user)}
    if not form.is_valid():
        if fmt:
            raise Http404  # never export with invalid filters
        return render(request, "reports/report.html", context)

    filters = services.ReportFilters.from_cleaned(form.cleaned_data)
    result = report_def.builder(request.user, filters)

    if fmt:
        result.generated_by = request.user.display_name
        content_type, build = EXPORTS[fmt]
        body = build(result)
        log_action(actor=request.user, action=AuditAction.EXPORT, object_repr=f"{result.title} ({fmt.upper()})",
                   changes={"report": [None, result.title], "format": [None, fmt.upper()],
                            "filters": [None, "; ".join(result.filters)]}, request=request)
        response = HttpResponse(body, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{exporters.filename(result, fmt)}"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "no-store"
        return response

    params = request.GET.copy()
    params.pop("page", None)
    params.pop("export", None)
    query = params.urlencode()
    sections = []
    for section in result.sections:
        page_obj = None
        rows = section.rows
        if section.paginate:
            page_obj = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
            rows = page_obj.object_list
        sections.append({"section": section, "rows": rows, "page_obj": page_obj})
    context.update(result=result, sections=sections, querystring=query,
                   export_base=f"?{query}&export=" if query else "?export=")
    return render(request, "reports/report.html", context)
