from django import template
from django.utils.safestring import mark_safe

from apps.knowledge_base import services
from apps.knowledge_base.formatting import render_body
from apps.knowledge_base.models import KBArticle, KBTicketLink

register = template.Library()

STATUS_KIND = {"draft": "inactive", "review": "warning", "published": "done", "archived": "inactive"}
TYPE_ICON = {"faq": "icon-circle-help", "troubleshooting": "icon-wrench", "howto": "icon-list-ordered", "known_error": "icon-bug"}


@register.filter
def kb_body(text):
    """Render an article body (escaped, with the few supported conventions)."""
    return mark_safe(render_body(text))  # render_body escapes all user text


@register.filter
def kb_status_kind(value):
    return STATUS_KIND.get(value, "inactive")


@register.filter
def kb_type_icon(value):
    return TYPE_ICON.get(value, "icon-book-open-text")


@register.filter
def tag_list(value):
    return [t for t in (value or "").split(",") if t]


@register.inclusion_tag("knowledge_base/_ticket_panel.html", takes_context=True)
def ticket_kb_panel(context, ticket):
    """Articles linked to / suggested for a ticket, plus actions for staff."""
    user = context["request"].user
    if not user.has_perm("knowledge_base.view_kbarticle"):
        return {"allowed": False}
    visible = services.visible_articles(user)
    linked = list(visible.filter(ticket_links__ticket=ticket).distinct())
    linked_ids = [a.pk for a in linked]
    unlinkable = {link.article_id for link in KBTicketLink.objects.filter(ticket=ticket, article_id__in=linked_ids)
                  if services.can_unlink(user, link)}
    for article in linked:
        article.can_unlink = article.pk in unlinkable
    suggestions = services.related_articles(user, ticket.title, exclude=linked_ids, limit=4)
    can_link = user.has_perm("knowledge_base.link_article")
    choices = []
    if can_link:
        pool = {a.pk: a for a in suggestions}
        for article in visible.filter(status=KBArticle.Status.PUBLISHED).exclude(pk__in=linked_ids).order_by("-view_count", "title")[:20]:
            pool.setdefault(article.pk, article)
        choices = list(pool.values())
    return {"allowed": bool(linked or suggestions or can_link or user.has_perm("knowledge_base.add_kbarticle")), "ticket": ticket,
            "linked": linked, "suggestions": suggestions, "choices": choices, "can_link": can_link and bool(choices),
            "can_create": user.has_perm("knowledge_base.add_kbarticle"), "staff": user.has_perm("knowledge_base.view_internal_article")}


@register.inclusion_tag("knowledge_base/_incident_panel.html", takes_context=True)
def incident_kb_panel(context, incident):
    user = context["request"].user
    if not user.has_perm("knowledge_base.view_kbarticle"):
        return {"allowed": False}
    articles = list(services.visible_articles(user).filter(source_incident=incident))
    can_create = user.has_perm("knowledge_base.add_kbarticle")
    return {"allowed": bool(articles or can_create), "incident": incident, "articles": articles, "can_create": can_create}


@register.simple_tag
def helpful_pct(yes, no):
    """Share of 'helpful' votes as a whole percentage, or '' when nobody voted."""
    total = (yes or 0) + (no or 0)
    return round((yes or 0) * 100 / total) if total else ""
