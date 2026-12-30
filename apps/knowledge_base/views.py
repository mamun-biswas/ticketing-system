from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import form_changes, log_action, log_changes
from apps.common import file_views
from apps.common.stored_files import atomic_with_files
from apps.common.views import PageSizeMixin, PermMixin, filter_chips, querystring_without_page, unique_name_errors
from apps.incidents import services as incident_services
from apps.tickets import services as ticket_services

from . import services
from .forms import ArticleForm, CategoryForm, FilterForm, StatusForm
from .models import KBArticle, KBArticleRevision, KBCategory, KBVote

PAGE_SIZE = 15
SORTS = {"updated": ("-updated_at", "title"), "views": ("-view_count", "title"), "title": ("title",), "newest": ("-created_at", "title")}
SORT_LABELS = {"updated": "Recently updated", "views": "Most viewed", "title": "Title (A-Z)", "newest": "Newest"}
P = "knowledge_base."


def _flash(request, exc):
    for message in exc.messages:
        messages.error(request, message)


def _need(request, perm):
    if not request.user.has_perm(perm):
        raise PermissionDenied


def _get_article(request, pk):
    return get_object_or_404(services.visible_articles(request.user), pk=pk)


def _attach_limits():
    return {"attach_max_mb": settings.KB_ATTACHMENT_MAX_BYTES // (1024 * 1024), "attach_max_files": settings.KB_ATTACHMENT_MAX_FILES,
            "attach_max_per_article": settings.KB_ATTACHMENT_MAX_PER_ARTICLE}


# ------------------------------------------------------------------ list / search
class ArticleListView(PermMixin, PageSizeMixin, ListView):
    permission_required = P + "view_kbarticle"
    template_name = "knowledge_base/article_list.html"
    default_page_size = PAGE_SIZE
    PAGE_SIZES = (15, 30, 60)
    context_object_name = "articles"

    def available_scopes(self):
        user, scopes = self.request.user, {}
        if user.has_perm(P + "add_kbarticle"):
            scopes["mine"] = "My articles"
        if user.has_perm(P + "publish_kbarticle"):
            scopes["review"] = "Needs review"
        if user.has_perm(P + "change_kbarticle") or user.has_perm(P + "view_unpublished_article"):
            scopes["stale"] = "Review due"
        return scopes

    def get_queryset(self):
        user = self.request.user
        scope = self.request.GET.get("scope", "")
        self.scope = scope if scope in self.available_scopes() else ""
        qs = services.visible_articles(user).annotate(
            helpful_yes=Count("votes", filter=Q(votes__helpful=True), distinct=True),
            helpful_no=Count("votes", filter=Q(votes__helpful=False), distinct=True),
            attachment_count=Count("attachments", filter=Q(attachments__is_active=True), distinct=True))
        show_status = user.has_perm(P + "add_kbarticle") or user.has_perm(P + "view_unpublished_article")
        self.filter_form = FilterForm(self.request.GET, show_status=show_status)
        cd = self.filter_form.cleaned_data if self.filter_form.is_valid() else {}
        status = cd.get("status") if show_status else ""
        if self.scope == "mine":
            qs = qs.filter(author=user)
        elif self.scope == "review":
            qs = qs.filter(status=KBArticle.Status.REVIEW)
        elif self.scope == "stale":
            qs = qs.filter(status=KBArticle.Status.PUBLISHED, review_by__lt=timezone.localdate())
        elif status:
            qs = qs.filter(status=status)
        elif not (self.scope or user.has_perm(P + "view_unpublished_article")):
            qs = qs.filter(status=KBArticle.Status.PUBLISHED)  # browsing shows published articles; drafts via "My articles"
        if cd.get("category"):
            cat = cd["category"]
            qs = qs.filter(Q(category=cat) | Q(category__parent=cat))
        if cd.get("article_type"):
            qs = qs.filter(article_type=cd["article_type"])
        if cd.get("tag"):
            qs = qs.filter(services.tag_filter(cd["tag"]))
        self.query = (cd.get("q") or "").strip()
        if self.query:
            qs = services.search_articles(user, self.query, qs)
            self.sort = "relevance"
            return qs
        raw = self.request.GET.get("sort", "updated")
        self.sort = raw if raw in SORTS else "updated"
        return qs.order_by(*SORTS[self.sort])

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        scope_links = []
        for key, label in [("", "All")] + list(self.available_scopes().items()):
            p = self.request.GET.copy()
            p.pop("page", None)
            p.pop("scope", None)
            if key:
                p["scope"] = key
            scope_links.append((key, label, "?" + p.urlencode() if p else "?"))
        ctx.update(filter_form=self.filter_form, scope=self.scope, scope_links=scope_links, sort=self.sort, query=self.query,
                   querystring=querystring_without_page(self.request), sorts=list(SORTS),
                   categories=services.category_tree(user), tags=services.popular_tags(user),
                   today=timezone.localdate(),
                   review_count=(services.visible_articles(user).filter(status=KBArticle.Status.REVIEW).count()
                                 if user.has_perm(P + "publish_kbarticle") else 0))
        chips = filter_chips(self.request, self.filter_form, ("q", "category", "article_type", "tag", "status"))
        sort_links = []
        for key in SORTS:
            p = self.request.GET.copy()
            p.pop("page", None)
            p["sort"] = key
            sort_links.append((key, SORT_LABELS[key], "?" + p.urlencode()))
        active_category = self.filter_form.cleaned_data.get("category") if self.filter_form.is_valid() else None
        ctx.update(filter_chips=chips, has_filters=bool(chips) or bool(self.scope), sort_links=sort_links,
                   active_category_id=getattr(active_category, "pk", None))
        return ctx


# ------------------------------------------------------------------ detail
class ArticleDetailView(PermMixin, DetailView):
    permission_required = P + "view_kbarticle"
    template_name = "knowledge_base/article_detail.html"
    context_object_name = "article"

    def get_queryset(self):
        return services.visible_articles(self.request.user)

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if self.object.is_published:
            services.count_view(self.object)
        return response

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user, article = self.request.user, self.object
        votes = article.votes.aggregate(yes=Count("id", filter=Q(helpful=True)), no=Count("id", filter=Q(helpful=False)))
        mine = KBVote.objects.filter(article=article, user=user).first()
        status_form = StatusForm(user=user, article=article)
        staff = user.has_perm(P + "view_internal_article")
        ctx.update(
            votes=votes, my_vote=mine.helpful if mine else None, can_vote=user.has_perm(P + "add_kbvote") and article.is_published,
            can_edit=services.can_edit(user, article), status_form=status_form if status_form.fields["status"].choices else None,
            related=services.related_articles(user, f"{article.title} {article.tags.replace(',', ' ')}", exclude=[article.pk], limit=4),
            revision_count=article.revisions.count(),
            can_history=services.can_edit(user, article) or user.has_perm(P + "view_unpublished_article"),
            stale=bool(article.is_published and article.review_by and article.review_by < timezone.localdate()),
            usage=article.ticket_links.count() if staff else None,
            attachments=article.attachments.filter(is_active=True),
        )
        if staff:
            ticket = article.source_ticket
            if ticket and ticket_services.visible_tickets(user).filter(pk=ticket.pk).exists():
                ctx["source_ticket"] = ticket
            incident = article.source_incident
            if incident and incident_services.can_view(user, incident):
                ctx["source_incident"] = incident
        return ctx


# ------------------------------------------------------------------ create / edit
@transaction.non_atomic_requests
@login_required
def article_create(request):
    """The files are checked (and scanned for viruses, up to a minute each) before the transaction starts (audit DB-009)."""
    _need(request, P + "add_kbarticle")
    initial, ticket, incident = {}, None, None
    ticket_id, incident_id = request.GET.get("ticket", ""), request.GET.get("incident", "")
    if ticket_id.isdigit():
        ticket = ticket_services.visible_tickets(request.user).filter(pk=int(ticket_id)).first()
    if incident_id.isdigit():
        incident = incident_services.visible_incidents(request.user).filter(pk=int(incident_id)).first()
    if request.method == "GET":
        if ticket:
            initial = services.initial_from_ticket(request.user, ticket)
        elif incident:
            initial = services.initial_from_incident(request.user, incident)
    post = request.method == "POST"
    form = ArticleForm(request.POST if post else None, request.FILES if post else None, initial=initial, creating=True)
    if post and form.is_valid():
        cd = form.cleaned_data
        # the source (if any) travels in the query string of the form action, so it survives the POST
        try:
            article = services.create_article(
                actor=request.user, title=cd["title"], article_type=cd["article_type"], category=cd["category"], summary=cd["summary"],
                body=cd["body"], tags=cd["tags"], audience=cd["audience"], review_by=cd["review_by"],
                source_ticket=ticket, source_incident=incident, uploads=form.uploads, request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Article saved as a draft. Submit it for review when it is ready.")
            return redirect("kb:article_detail", pk=article.pk)
    source = ticket or incident
    return render(request, "knowledge_base/article_form.html", {
        "form": form, "title": "Write article", "back_url": reverse("kb:article_list"), "source": source,
        "action": request.get_full_path(), **_attach_limits()})


@transaction.non_atomic_requests
@login_required
def article_edit(request, pk):
    """Files are checked before the transaction starts (audit DB-009)."""
    article = _get_article(request, pk)
    if not services.can_edit(request.user, article):
        raise PermissionDenied
    back = reverse("kb:article_detail", args=[pk])
    post = request.method == "POST"
    form = ArticleForm(request.POST if post else None, request.FILES if post else None, instance=article, creating=False)
    if post and form.is_valid():
        cd = form.cleaned_data
        try:
            with atomic_with_files():  # text changes and new files are saved together, or not at all
                # the ModelForm already modified `article` in memory; `update_article` checks the right to edit again
                fresh = KBArticle.objects.select_for_update(no_key=True).get(pk=article.pk)
                changes = services.update_article(
                    article=fresh, actor=request.user, title=cd["title"], article_type=cd["article_type"], category=cd["category"],
                    summary=cd["summary"], body=cd["body"], tags=cd["tags"], audience=cd["audience"], review_by=cd["review_by"],
                    change_note=cd.get("change_note", ""), request=request)
                added = services.add_attachments(article=fresh, actor=request.user, uploads=form.uploads, request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            files = f"{len(added)} file{'s' if len(added) != 1 else ''} attached." if added else ""
            text = "Article updated." if changes else ""
            messages.success(request, " ".join(part for part in (text, files) if part) or "No changes were made.")
            return redirect(back)
    return render(request, "knowledge_base/article_form.html", {
        "form": form, "title": f"Edit: {article.title}", "back_url": back, "action": request.get_full_path(), "article": article,
        "attachments": article.attachments.filter(is_active=True), **_attach_limits()})


# ------------------------------------------------------------------ attachments
def _visible_attachment(request, pk):
    return get_object_or_404(services.visible_attachments(request.user), pk=pk)


@login_required
def attachment_preview(request, pk):
    """View a file without downloading it (same access checks and audit as a download; see file_views)."""
    attachment = _visible_attachment(request, pk)
    name = attachment.original_name
    file_views.previewable(name)
    path = file_views.stored_path(attachment.file)
    response = file_views.preview_response(request, path=path, name=name, cache_key=f"kb-attachment-{attachment.pk}",
                                           download_url=reverse("kb:attachment_download", args=[attachment.pk]))
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=attachment.article,
               changes={"file": [None, name], "mode": [None, "preview"]}, request=request)
    return response


@login_required
def attachment_download(request, pk):
    attachment = _visible_attachment(request, pk)
    response = file_views.download_response(attachment.file, attachment.original_name)
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=attachment.article,
               changes={"file": [None, attachment.original_name]}, request=request)
    return response


@login_required
@require_POST
def attachment_remove(request, pk):
    attachment = _visible_attachment(request, pk)
    try:
        services.remove_attachment(attachment=attachment, actor=request.user, request=request)
    except ValidationError as exc:
        _flash(request, exc)
    else:
        messages.success(request, f"“{attachment.original_name}” was removed from the article.")
    target = request.POST.get("next", "")
    allowed = {reverse("kb:article_edit", args=[attachment.article_id]), reverse("kb:article_detail", args=[attachment.article_id])}
    return redirect(target if target in allowed else reverse("kb:article_detail", args=[attachment.article_id]))


# ------------------------------------------------------------------ workflow, feedback, history
@login_required
@require_POST
def article_status(request, pk):
    article = _get_article(request, pk)
    form = StatusForm(request.POST, user=request.user, article=article)
    if not form.fields["status"].choices:
        raise PermissionDenied
    if form.is_valid():
        try:
            services.change_status(article=article, actor=request.user, new_status=form.cleaned_data["status"],
                                   note=form.cleaned_data["note"], request=request)
            messages.success(request, f"Article is now {article.get_status_display().lower()}.")
        except ValidationError as exc:
            _flash(request, exc)
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect("kb:article_detail", pk=pk)


@login_required
@require_POST
def article_vote(request, pk):
    _need(request, P + "add_kbvote")
    article = _get_article(request, pk)
    if not article.is_published:
        raise PermissionDenied
    answer = request.POST.get("helpful")
    if answer not in ("yes", "no"):
        messages.error(request, "Please choose yes or no.")
    else:
        services.record_vote(article, request.user, answer == "yes")
        messages.success(request, "Thank you for your feedback.")
    return redirect("kb:article_detail", pk=pk)


def _history_access(request, article):
    if not (services.can_edit(request.user, article) or request.user.has_perm(P + "view_unpublished_article")):
        raise PermissionDenied


@login_required
def article_history(request, pk):
    article = _get_article(request, pk)
    _history_access(request, article)
    return render(request, "knowledge_base/article_history.html", {"article": article, "revisions": article.revisions.all()})


@login_required
def article_revision(request, pk, version):
    article = _get_article(request, pk)
    _history_access(request, article)
    revision = get_object_or_404(KBArticleRevision, article=article, version=version)
    return render(request, "knowledge_base/article_revision.html", {"article": article, "revision": revision})


# ------------------------------------------------------------------ links with tickets
@login_required
@require_POST
def ticket_link_article(request, ticket_pk):
    _need(request, P + "link_article")
    ticket = get_object_or_404(ticket_services.visible_tickets(request.user), pk=ticket_pk)
    article_id = request.POST.get("article", "")
    article = services.visible_articles(request.user).filter(pk=article_id).first() if article_id.isdigit() else None
    if article is None:
        messages.error(request, "Choose an article to link.")
    else:
        try:
            services.link_ticket(article=article, ticket=ticket, actor=request.user, request=request)
            messages.success(request, f"“{article.title}” linked to {ticket.number}.")
        except ValidationError as exc:
            _flash(request, exc)
    return redirect("tickets:ticket_detail", pk=ticket_pk)


@login_required
@require_POST
def ticket_unlink_article(request, ticket_pk, article_pk):
    _need(request, P + "link_article")
    ticket = get_object_or_404(ticket_services.visible_tickets(request.user), pk=ticket_pk)
    article = _get_article(request, article_pk)
    try:
        services.unlink_ticket(article=article, ticket=ticket, actor=request.user, request=request)
        messages.success(request, "Article unlinked.")
    except ValidationError as exc:
        _flash(request, exc)
    return redirect("tickets:ticket_detail", pk=ticket_pk)


# ------------------------------------------------------------------ categories
class CategoryListView(PermMixin, ListView):
    permission_required = P + "view_kbcategory"
    template_name = "knowledge_base/category_list.html"
    context_object_name = "categories"

    def get_queryset(self):
        return KBCategory.objects.filter(parent__isnull=True).prefetch_related("children").annotate(article_total=Count("articles")).order_by("name")


class CategoryCreateView(PermMixin, CreateView):
    permission_required = P + "add_kbcategory"
    form_class = CategoryForm
    template_name = "knowledge_base/category_form.html"
    success_url = reverse_lazy("kb:category_list")

    def get_initial(self):
        initial = super().get_initial()
        if self.request.GET.get("parent", "").isdigit():
            initial["parent"] = int(self.request.GET["parent"])
        return initial

    @unique_name_errors
    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Category “{self.object}” was created.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New knowledge category", **kwargs)


class CategoryUpdateView(PermMixin, UpdateView):
    permission_required = P + "change_kbcategory"
    model = KBCategory
    form_class = CategoryForm
    template_name = "knowledge_base/category_form.html"
    success_url = reverse_lazy("kb:category_list")

    @unique_name_errors
    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Category “{self.object}” was updated.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object}", **kwargs)


@login_required
@require_POST
def category_toggle(request, pk):
    _need(request, P + "change_kbcategory")
    category = get_object_or_404(KBCategory, pk=pk)
    category.is_active = not category.is_active
    category.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if category.is_active else AuditAction.DEACTIVATE, obj=category,
               changes={"is_active": [not category.is_active, category.is_active]}, request=request)
    messages.success(request, f"Category “{category}” was {'activated' if category.is_active else 'deactivated'}.")
    return redirect("kb:category_list")
