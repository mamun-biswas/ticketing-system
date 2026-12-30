"""Record types of the audit log in plain words ("Knowledge article" instead of "knowledge_base, kbarticle")."""
from django.utils.text import capfirst

RECORD_TYPES = {
    ("auth", "group"): "Role",
    ("knowledge_base", "kbarticle"): "Knowledge article",
    ("knowledge_base", "kbattachment"): "Article attachment",
    ("knowledge_base", "kbcategory"): "Knowledge category",
    ("knowledge_base", "kbarticlerevision"): "Article version",
    ("knowledge_base", "kbticketlink"): "Article linked to a ticket",
    ("knowledge_base", "kbvote"): "Article vote",
    ("tickets", "category"): "Ticket category",
    ("sla", "slapolicy"): "SLA policy",
    ("sla", "slacalendar"): "Business calendar",
    ("sla", "slaholiday"): "Holiday",
}


def record_type(content_type):
    """Name of a record type for people; "" without a type. A type whose model is gone keeps its technical name."""
    if content_type is None:
        return ""
    known = RECORD_TYPES.get((content_type.app_label, content_type.model))
    if known:
        return known
    model = content_type.model_class()
    return capfirst(str(model._meta.verbose_name)) if model else content_type.model
