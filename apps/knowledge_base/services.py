"""Knowledge-base business rules: visibility, search, authoring workflow, revisions, votes, ticket links.

Workflow:  draft -> in review -> published -> archived (and back). Authors write and submit; people with
`publish_kbarticle` approve, send back, unpublish, archive and restore. Every content change keeps a revision.
"""
import logging
import re
from collections import Counter

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.utils import timezone
from django.utils.text import slugify

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action
from apps.common.stored_files import atomic_with_files, store_file
from apps.incidents import services as incident_services
from apps.tickets import services as ticket_services

from . import signals
from .models import KBArticle, KBArticleRevision, KBAttachment, KBCategory, KBTicketLink, KBVote

logger = logging.getLogger(__name__)
S = KBArticle.Status
MAX_TAGS, MAX_TAG_LENGTH, MAX_SEARCH_TERMS = 10, 30, 6

TRANSITIONS = {
    S.DRAFT: {S.REVIEW, S.PUBLISHED},
    S.REVIEW: {S.DRAFT, S.PUBLISHED},
    S.PUBLISHED: {S.DRAFT, S.ARCHIVED},
    S.ARCHIVED: {S.DRAFT, S.PUBLISHED},
}
TRANSITION_LABELS = {
    (S.DRAFT, S.REVIEW): "Submit for review", (S.DRAFT, S.PUBLISHED): "Publish",
    (S.REVIEW, S.DRAFT): "Send back to author", (S.REVIEW, S.PUBLISHED): "Approve & publish",
    (S.PUBLISHED, S.DRAFT): "Unpublish (back to draft)", (S.PUBLISHED, S.ARCHIVED): "Archive",
    (S.ARCHIVED, S.DRAFT): "Restore as draft", (S.ARCHIVED, S.PUBLISHED): "Republish",
}
STOPWORDS = {"the", "and", "for", "with", "from", "that", "this", "not", "cannot", "when", "after", "while", "into", "have", "does",
             "doesn", "please", "unable", "error", "issue", "problem", "problems", "working", "work", "fails", "failed", "failing",
             "ticket", "request", "help", "need", "about", "your", "our", "are", "was", "were", "can", "will", "all", "any"}


# ------------------------------------------------------------------ access
def visible_articles(user):
    """Articles the user may read.

    Everyone with `view_kbarticle` sees published articles meant for them (staff-only ones need `view_internal_article`);
    authors also see their own articles in any state; `view_unpublished_article` (managers, auditors) sees everything.
    """
    qs = KBArticle.objects.select_related("category", "category__parent", "author")
    if not user.has_perm("knowledge_base.view_kbarticle"):
        return qs.none()
    internal = user.has_perm("knowledge_base.view_internal_article")
    if internal and user.has_perm("knowledge_base.view_unpublished_article"):
        return qs
    public = Q(status=S.PUBLISHED) if internal else Q(status=S.PUBLISHED, audience=KBArticle.Audience.EVERYONE)
    return qs.filter(public | Q(author=user))


def is_vendor_user(user):
    return bool(getattr(user, "vendor_id", None))


def can_edit(user, article):
    """Editors (`change_kbarticle`) edit any article; authors (`add_kbarticle`) their own draft or in-review article.

    Vendor users are external authors: only their own *drafts*, whatever other permissions their role holds.
    """
    if is_vendor_user(user):
        return (article.author_id == user.pk and article.status == S.DRAFT
                and user.has_perm("knowledge_base.add_kbarticle"))
    if user.has_perm("knowledge_base.change_kbarticle"):
        return True
    return (article.author_id == user.pk and user.has_perm("knowledge_base.add_kbarticle")
            and article.status in (S.DRAFT, S.REVIEW))


def can_transition(user, article, new_status):
    if article.status == S.DRAFT and new_status == S.REVIEW:
        return can_edit(user, article)
    return user.has_perm("knowledge_base.publish_kbarticle") and not is_vendor_user(user)  # organisation staff only


def visible_attachments(user):
    """Attached files the user may preview and download: the active ones of articles they can read (404 otherwise)."""
    return KBAttachment.objects.filter(is_active=True, article__in=visible_articles(user).values("pk")).select_related("article")


def can_attach(user, article):
    """Adding or removing files is part of editing the article (vendor authors: their own drafts only)."""
    return can_edit(user, article)


def allowed_transitions(user, article):
    """[(new_status, label)] the user may apply to the article."""
    return [(new, TRANSITION_LABELS[(article.status, new)]) for new in sorted(TRANSITIONS[article.status])
            if can_transition(user, article, new)]


# ------------------------------------------------------------------ helpers
def normalize_tags(text):
    tags = []
    for raw in re.split(r"[,;\n]+", text or ""):
        tag = " ".join(raw.lower().split())
        if tag and tag not in tags:
            if len(tag) > MAX_TAG_LENGTH:
                raise ValidationError(f"Tags can be at most {MAX_TAG_LENGTH} characters (“{tag[:20]}…” is too long).")
            tags.append(tag)
    if len(tags) > MAX_TAGS:
        raise ValidationError(f"Use at most {MAX_TAGS} tags.")
    return ",".join(tags)


def tag_filter(tag):
    """Q matching articles that have exactly this tag (tags are stored as "a,b,c"; Phase 10 - no partial matches)."""
    tag = " ".join((tag or "").lower().split())
    return (Q(tags=tag) | Q(tags__startswith=f"{tag},") | Q(tags__endswith=f",{tag}") | Q(tags__contains=f",{tag},"))


def unique_slug(title, exclude_pk=None):
    base = slugify(title, allow_unicode=True)[:200] or "article"
    slug, n = base, 2
    while KBArticle.objects.filter(slug=slug).exclude(pk=exclude_pk).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


def _save_revision(article, actor, note):
    return KBArticleRevision.objects.create(
        article=article, version=article.version, title=article.title, summary=article.summary, body=article.body,
        edited_by=actor, edited_by_username=actor.get_username() if actor else "", change_note=(note or "")[:255])


def _emit(signal, **kwargs):
    for receiver, response in signal.send_robust(sender=KBArticle, **kwargs):
        if isinstance(response, Exception):
            logger.error("Receiver %r failed for %s", receiver, signal, exc_info=response)


# ------------------------------------------------------------------ attachments
def _check_attachment_room(article, count):
    limit = settings.KB_ATTACHMENT_MAX_PER_ARTICLE
    current = article.attachments.filter(is_active=True).count() if article.pk else 0
    if current + count > limit:
        left = max(limit - current, 0)
        raise ValidationError(f"An article can have at most {limit} attached files; it has {current}, so {left} more can be added. "
                              "Remove a file you no longer need first.")


def _store_attachments(article, uploads, actor):
    """Store every (file, ValidatedUpload) pair; returns the display names (for the audit entry)."""
    for upload, info in uploads:
        attachment = KBAttachment(article=article, file=upload, original_name=info.display_name,
                                  content_type=info.content_type, size=info.size, uploaded_by=actor)
        store_file(attachment)
        attachment.save()
    return [info.display_name for _, info in uploads]


@atomic_with_files()
def add_attachments(*, article, actor, uploads, request=None):
    """Attach validated files (`[(file, ValidatedUpload)]`, see `AttachmentsMixin`) to an existing article."""
    uploads = list(uploads or [])
    if not uploads:
        return []
    if not can_attach(actor, article):
        raise PermissionDenied
    _check_attachment_room(article, len(uploads))
    names = _store_attachments(article, uploads, actor)
    KBArticle.objects.filter(pk=article.pk).update(updated_at=timezone.now())
    log_action(actor=actor, action=AuditAction.UPDATE, obj=article, changes={"attachments": [None, ", ".join(names)]}, request=request)
    return names


@transaction.atomic
def remove_attachment(*, attachment, actor, request=None):
    """Hide a file from the article (kept on disk and in the database, with who removed it and when)."""
    article = attachment.article
    if not can_attach(actor, article):
        raise PermissionDenied
    if not attachment.is_active:
        raise ValidationError("This file was already removed.")
    attachment.is_active, attachment.removed_by, attachment.removed_at = False, actor, timezone.now()
    attachment.save(update_fields=["is_active", "removed_by", "removed_at", "updated_at"])
    KBArticle.objects.filter(pk=article.pk).update(updated_at=timezone.now())
    log_action(actor=actor, action=AuditAction.UPDATE, obj=article, changes={"attachments": [attachment.original_name, None]},
               request=request)
    return attachment


# ------------------------------------------------------------------ create / edit
@atomic_with_files()
def create_article(*, actor, title, article_type, category, summary, body, tags="", audience=KBArticle.Audience.STAFF,
                   review_by=None, source_ticket=None, source_incident=None, uploads=None, request=None):
    tags = normalize_tags(tags)
    article = KBArticle.objects.create(
        title=title.strip(), slug=unique_slug(title), article_type=article_type, category=category, summary=summary.strip(),
        body=body.strip(), tags=tags, audience=audience, review_by=review_by, author=actor,
        source_ticket=source_ticket, source_incident=source_incident)
    _save_revision(article, actor, "Created")
    uploads = list(uploads or [])
    names = []
    if uploads:
        _check_attachment_room(article, len(uploads))
        names = _store_attachments(article, uploads, actor)
    changes = {"title": [None, article.title], "type": [None, article.get_article_type_display()],
               "category": [None, str(category)], "audience": [None, article.get_audience_display()]}
    if tags:
        changes["tags"] = [None, tags]
    if source_ticket:
        changes["source_ticket"] = [None, source_ticket.number]
    if source_incident:
        changes["source_incident"] = [None, source_incident.number]
    if names:
        changes["attachments"] = [None, ", ".join(names)]
    log_action(actor=actor, action=AuditAction.CREATE, obj=article, changes=changes, request=request)
    return article


@transaction.atomic
def update_article(*, article, actor, title, article_type, category, summary, body, tags, audience, review_by, change_note="", request=None):
    if not can_edit(actor, article):
        raise PermissionDenied
    new = {"title": title.strip(), "article_type": article_type, "category": category, "summary": summary.strip(),
           "body": body.strip(), "tags": normalize_tags(tags), "audience": audience, "review_by": review_by}
    changes, content_changed = {}, False
    for field, value in new.items():
        old = getattr(article, field)
        if old == value:
            continue
        setattr(article, field, value)
        if field in ("title", "summary", "body"):
            content_changed = True
        shown_old, shown_new = ("(changed)", "(changed)") if field in ("body", "summary") else (old, value)
        if field == "article_type":
            shown_old, shown_new = KBArticle.ArticleType(old).label, KBArticle.ArticleType(value).label
        elif field == "audience":
            shown_old, shown_new = KBArticle.Audience(old).label, KBArticle.Audience(value).label
        changes[field] = [str(shown_old) if shown_old not in (None, "") else None, str(shown_new) if shown_new not in (None, "") else None]
    if not changes:
        return {}
    if content_changed:
        article.version += 1
    article.save()
    if content_changed:
        _save_revision(article, actor, change_note)
    log_action(actor=actor, action=AuditAction.UPDATE, obj=article, changes=changes, request=request)
    return changes


# ------------------------------------------------------------------ workflow
@transaction.atomic
def change_status(*, article, actor, new_status, note="", request=None):
    old = article.status
    if new_status == old:
        raise ValidationError("The article already has this status.")
    if new_status not in TRANSITIONS[old]:
        raise ValidationError(f"A {S(old).label.lower()} article cannot be changed to {S(new_status).label.lower()}.")
    if not can_transition(actor, article, new_status):
        raise PermissionDenied
    note = (note or "").strip()
    if old == S.REVIEW and new_status == S.DRAFT and not note:
        raise ValidationError("Please tell the author what to change before sending the article back.")
    article.status = new_status
    fields = ["status"]
    if new_status == S.PUBLISHED:
        article.published_by, article.published_at, article.review_note = actor, timezone.now(), ""
        fields += ["published_by", "published_at", "review_note"]
    elif new_status in (S.DRAFT, S.REVIEW):
        article.review_note = note[:500] if new_status == S.DRAFT else ""
        fields.append("review_note")
    article.save(update_fields=fields + ["updated_at"])
    log_action(actor=actor, action=AuditAction.STATUS_CHANGE, obj=article,
               changes={"status": [S(old).label, S(new_status).label]}, request=request)
    if new_status == S.REVIEW:
        _emit(signals.article_submitted, article=article, actor=actor)
    elif new_status == S.PUBLISHED:
        _emit(signals.article_published, article=article, actor=actor)
    elif new_status == S.DRAFT:
        _emit(signals.article_returned, article=article, actor=actor)
    return article


# ------------------------------------------------------------------ feedback and usage
def record_vote(article, user, helpful):
    vote, _ = KBVote.objects.update_or_create(article=article, user=user, defaults={"helpful": bool(helpful)})
    return vote


def count_view(article):
    KBArticle.objects.filter(pk=article.pk).update(view_count=F("view_count") + 1)


@transaction.atomic
def link_ticket(*, article, ticket, actor, request=None):
    if article.status != S.PUBLISHED:
        raise ValidationError("Only published articles can be linked to tickets.")
    if not visible_articles(actor).filter(pk=article.pk).exists():
        raise ValidationError("You cannot access this article.")
    if not ticket_services.visible_tickets(actor).filter(pk=ticket.pk).exists():
        raise ValidationError("You cannot access this ticket.")
    if KBTicketLink.objects.filter(article=article, ticket=ticket).exists():
        raise ValidationError(f"“{article.title}” is already linked to {ticket.number}.")
    KBTicketLink.objects.create(article=article, ticket=ticket, linked_by=actor)
    ticket_services.record_history(ticket, actor, "knowledge", "", f"Linked article: {article.title}")
    log_action(actor=actor, action=AuditAction.UPDATE, obj=article, changes={"linked_ticket": [None, ticket.number]}, request=request)


def can_unlink(user, link):
    """`link_article` holders may remove links; vendor users only the links they made themselves."""
    if not user.has_perm("knowledge_base.link_article"):
        return False
    return link.linked_by_id == user.pk if is_vendor_user(user) else True


@transaction.atomic
def unlink_ticket(*, article, ticket, actor, request=None):
    link = KBTicketLink.objects.filter(article=article, ticket=ticket).first()
    if link is None:
        raise ValidationError("This article is not linked to the ticket.")
    if not can_unlink(actor, link):
        raise ValidationError("You can only unlink articles you linked yourself.")
    link.delete()
    ticket_services.record_history(ticket, actor, "knowledge", f"Linked article: {article.title}", "Unlinked")
    log_action(actor=actor, action=AuditAction.UPDATE, obj=article, changes={"linked_ticket": [ticket.number, None]}, request=request)


# ------------------------------------------------------------------ search
def _terms(text, limit=MAX_SEARCH_TERMS):
    seen = []
    for t in re.split(r"\s+", (text or "").strip().lower()):
        t = t.strip(".,;:!?()[]\"'")
        if t and t not in seen:
            seen.append(t)
    return seen[:limit]


def _points(field, term, points):
    return Case(When(**{f"{field}__icontains": term}, then=Value(points)), default=Value(0), output_field=IntegerField())


def search_articles(user, text, qs=None):
    """Every word must appear somewhere; ranked by where it appears (title > tags > summary > body) then popularity."""
    qs = visible_articles(user) if qs is None else qs
    terms = _terms(text)
    if not terms:
        return qs
    score = Value(0, output_field=IntegerField())
    for term in terms:
        qs = qs.filter(Q(title__icontains=term) | Q(tags__icontains=term) | Q(summary__icontains=term) | Q(body__icontains=term))
        score = score + _points("title", term, 5) + _points("tags", term, 3) + _points("summary", term, 2) + _points("body", term, 1)
    return qs.annotate(relevance=score).order_by("-relevance", "-view_count", "title")


def related_articles(user, text, exclude=(), limit=5):
    """Published articles that share meaningful words with `text` (used to suggest articles on tickets)."""
    terms = [t for t in _terms(text, 8) if len(t) >= 4 and t not in STOPWORDS][:6]
    if not terms:
        return []
    qs = visible_articles(user).filter(status=S.PUBLISHED).exclude(pk__in=list(exclude))
    match, score = Q(), Value(0, output_field=IntegerField())
    for term in terms:
        match |= Q(title__icontains=term) | Q(tags__icontains=term)
        score = score + _points("title", term, 2) + _points("tags", term, 2)
    return list(qs.filter(match).annotate(relevance=score).order_by("-relevance", "-view_count", "title")[:limit])


def popular_tags(user, limit=15):
    counter = Counter()
    for tags in visible_articles(user).filter(status=S.PUBLISHED).exclude(tags="").values_list("tags", flat=True):
        counter.update(t for t in tags.split(",") if t)
    return counter.most_common(limit)


def category_tree(user):
    """[(category, total, [(child, count)])] with counts of published articles the user can see."""
    counts = dict(visible_articles(user).filter(status=S.PUBLISHED).values_list("category_id").annotate(n=Count("id")))
    tree = []
    for top in KBCategory.objects.filter(parent__isnull=True, is_active=True).prefetch_related("children").order_by("name"):
        children = [(c, counts.get(c.pk, 0)) for c in top.children.all() if c.is_active]
        tree.append((top, counts.get(top.pk, 0) + sum(n for _, n in children), children))
    return tree


# ------------------------------------------------------------------ create from a ticket / incident
def _find_category(*names):
    for name in names:
        if name:
            found = KBCategory.objects.filter(is_active=True, name__iexact=name).first()
            if found:
                return found
    return None


def initial_from_ticket(user, ticket):
    if not ticket_services.visible_tickets(user).filter(pk=ticket.pk).exists():
        return {}
    solution = ticket.resolution or "(Describe the steps that fixed it.)"
    body = f"## Problem\n{ticket.description}\n\n## Cause\n(Describe what caused it.)\n\n## Solution\n{solution}\n"
    names = [n for n in (ticket.subcategory.name if ticket.subcategory_id else "", ticket.category.name) if n]
    category = _find_category(*names)
    return {"title": ticket.title, "body": body, "article_type": KBArticle.ArticleType.FAQ,
            "tags": ", ".join(n.lower() for n in names), "category": category.pk if category else None}


def initial_from_incident(user, incident):
    if not incident_services.can_view(user, incident):
        return {}
    parts = [("What happened", incident.description), ("Impact", incident.impact), ("Root cause", incident.root_cause),
             ("Resolution", incident.resolution_notes), ("Prevention", incident.preventive_actions)]
    body = "\n\n".join(f"## {heading}\n{text}" for heading, text in parts if text) + "\n"
    category = _find_category(incident.affected_service)
    return {"title": incident.title, "body": body, "article_type": KBArticle.ArticleType.KNOWN_ERROR,
            "tags": (incident.affected_service or "").lower(), "category": category.pk if category else None}
