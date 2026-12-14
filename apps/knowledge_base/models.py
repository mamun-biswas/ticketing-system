import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from apps.audit_logs.models import AppendOnlyModel
from apps.common.models import TimeStampedModel
from apps.incidents.models import Incident
from apps.tickets.models import Ticket


class KBCategory(TimeStampedModel):
    """Two-level category for knowledge articles."""

    name = models.CharField(max_length=100)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    description = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "knowledge categories"
        constraints = [
            models.UniqueConstraint(Lower("name"), condition=Q(parent__isnull=True), name="uniq_kbcat_top_ci",
                                    violation_error_message="A category with this name already exists."),
            models.UniqueConstraint(Lower("name"), "parent", condition=Q(parent__isnull=False), name="uniq_kbcat_child_ci",
                                    violation_error_message="This category already has a subcategory with this name."),
        ]

    def __str__(self):
        return f"{self.parent.name} › {self.name}" if self.parent_id else self.name

    def clean(self):
        super().clean()
        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "A category cannot be its own parent."})
            if self.parent.parent_id:
                raise ValidationError({"parent": "Only two levels are supported: choose a top-level category as parent."})
            if self.pk and self.children.exists():
                raise ValidationError({"parent": "This category has subcategories, so it cannot become a subcategory."})


class KBArticle(TimeStampedModel):
    class ArticleType(models.TextChoices):
        FAQ = "faq", "Frequently encountered problem"
        TROUBLESHOOTING = "troubleshooting", "Troubleshooting guide"
        HOWTO = "howto", "How-to / procedure"
        KNOWN_ERROR = "known_error", "Known error & workaround"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        REVIEW = "review", "In review"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    class Audience(models.TextChoices):
        STAFF = "staff", "Staff only"
        EVERYONE = "everyone", "All signed-in users"

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, allow_unicode=True, editable=False)
    article_type = models.CharField("Type", max_length=16, choices=ArticleType.choices, default=ArticleType.HOWTO)
    category = models.ForeignKey(KBCategory, on_delete=models.PROTECT, related_name="articles")
    summary = models.CharField(max_length=300, help_text="One or two sentences shown in lists and search results.")
    body = models.TextField()
    tags = models.CharField(max_length=200, blank=True, help_text="Comma-separated keywords, e.g. login, password, erp.")
    audience = models.CharField(max_length=10, choices=Audience.choices, default=Audience.STAFF)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    published_at = models.DateTimeField(null=True, blank=True)
    review_by = models.DateField("Review again by", null=True, blank=True, help_text="Optional date after which the article should be checked for accuracy.")
    review_note = models.CharField(max_length=500, blank=True)  # last feedback when an article was sent back
    version = models.PositiveIntegerField(default=1)
    view_count = models.PositiveIntegerField(default=0)
    source_ticket = models.ForeignKey(Ticket, null=True, blank=True, on_delete=models.SET_NULL, related_name="kb_articles")
    source_incident = models.ForeignKey(Incident, null=True, blank=True, on_delete=models.SET_NULL, related_name="kb_articles")

    class Meta:
        ordering = ["title"]
        permissions = [
            ("publish_kbarticle", "Can publish, send back, unpublish and archive articles"),
            ("view_internal_article", "Can view staff-only articles"),
            ("view_unpublished_article", "Can view drafts, articles in review and archived articles"),
            ("link_article", "Can link articles to tickets"),
        ]
        indexes = [
            models.Index(fields=["status", "category"], name="kbart_status_cat_idx"),
            models.Index(fields=["status", "audience"], name="kbart_status_aud_idx"),
            models.Index(fields=["article_type"], name="kbart_type_idx"),
            models.Index(fields=["published_at"], name="kbart_published_idx"),
        ]

    def __str__(self):
        return self.title

    @property
    def tag_list(self):
        return [t for t in (self.tags or "").split(",") if t]

    @property
    def is_published(self):
        return self.status == self.Status.PUBLISHED


class KBArticleRevision(AppendOnlyModel):
    """A saved version of an article's content (insert-only)."""

    article = models.ForeignKey(KBArticle, on_delete=models.PROTECT, related_name="revisions")
    version = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    summary = models.CharField(max_length=300)
    body = models.TextField()
    edited_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    edited_by_username = models.CharField(max_length=150, blank=True)
    change_note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version"]
        default_permissions = ("view",)
        constraints = [models.UniqueConstraint(fields=["article", "version"], name="uniq_kbrev_version")]

    def __str__(self):
        return f"{self.article_id} v{self.version}"


class KBVote(TimeStampedModel):
    """'Was this article helpful?' - one vote per user and article (can be changed)."""

    article = models.ForeignKey(KBArticle, on_delete=models.CASCADE, related_name="votes")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    helpful = models.BooleanField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["article", "user"], name="uniq_kbvote_user")]


class KBTicketLink(models.Model):
    """An article used to solve (or relevant to) a ticket. Counts show which problems keep coming back."""

    article = models.ForeignKey(KBArticle, on_delete=models.PROTECT, related_name="ticket_links")
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name="kb_links")
    linked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["article", "ticket"], name="uniq_kb_ticket_link")]


def kb_attachment_path(instance, filename):
    return f"kb_attachments/{instance.article_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}"


class KBAttachment(TimeStampedModel):
    """A document or picture attached to an article (same file rules as ticket attachments).

    Readers of the article can preview and download it; whoever may edit the article can add more or remove one.
    Removing only hides it (`is_active`, who/when kept) - the file and the record stay, like every child record here.
    """

    article = models.ForeignKey(KBArticle, on_delete=models.PROTECT, related_name="attachments")
    file = models.FileField(upload_to=kb_attachment_path, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    is_active = models.BooleanField(default=True)
    removed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        default_permissions = ("view",)  # access follows the article (see services); view-only admin for superusers
        indexes = [models.Index(fields=["article", "is_active"], name="kbatt_article_active_idx")]

    def __str__(self):
        return f"{self.article_id}: {self.original_name}"

