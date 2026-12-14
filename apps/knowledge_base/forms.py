from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q

from apps.common.forms import AttachmentsMixin, BootstrapFormMixin, MultipleFileField

from . import services
from .models import KBArticle, KBCategory

DATE = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


def category_label(category):
    return str(category)


class ArticleForm(AttachmentsMixin, BootstrapFormMixin, forms.ModelForm):
    """Article text plus optional files (same rules as ticket attachments; limits KB_ATTACHMENT_MAX_BYTES / _FILES)."""

    attach_max_bytes_setting = "KB_ATTACHMENT_MAX_BYTES"
    attach_max_files_setting = "KB_ATTACHMENT_MAX_FILES"

    change_note = forms.CharField(required=False, max_length=255, label="What did you change?",
                                  help_text="Optional note kept in the article history.")
    file = MultipleFileField(required=False, label="Attachments")

    class Meta:
        model = KBArticle
        fields = ["title", "article_type", "category", "summary", "body", "tags", "audience", "review_by"]
        widgets = {
            "summary": forms.Textarea(attrs={"rows": 2}),
            "body": forms.Textarea(attrs={"rows": 16}),
            "review_by": DATE,
        }
        help_texts = {"body": "Formatting: ## Heading, - bullet, 1. step, **bold**, `code`, [label](https://link), "
                              "> quote, and ``` on its own line to start/end a code block. HTML is not allowed."}

    field_order = ["title", "article_type", "category", "summary", "body", "tags", "audience", "review_by", "file", "change_note"]

    def __init__(self, *args, creating=True, **kwargs):
        super().__init__(*args, **kwargs)
        categories = KBCategory.objects.filter(Q(is_active=True) | Q(pk=self.instance.category_id)).select_related("parent")
        self.fields["category"].queryset = categories.order_by("parent__name", "name")
        self.fields["category"].label_from_instance = category_label
        self.fields["category"].empty_label = "— Choose a category —"
        if creating:
            del self.fields["change_note"]
        self._setup_attachments()
        if self.fields.get("file") is not None:
            mb, count = self.attach_max_bytes // (1024 * 1024), self.attach_max_files
            self.fields["file"].help_text = (f"Optional. Up to {count} files at a time, max {mb} MB each: PDF, Word, Excel, "
                                             "PowerPoint, PNG/JPG, TXT or CSV. You can also paste a screenshot (Ctrl+V).")

    def clean_title(self):
        return self.cleaned_data["title"].strip()

    def clean_body(self):
        body = self.cleaned_data["body"].strip()
        if not body:
            raise ValidationError("The article needs some content.")
        return body

    def clean_tags(self):
        return services.normalize_tags(self.cleaned_data.get("tags", ""))


class CategoryForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = KBCategory
        fields = ["name", "parent", "description", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        qs = KBCategory.objects.filter(parent__isnull=True)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        self.fields["parent"].queryset = qs.order_by("name")
        self.fields["parent"].empty_label = "— None (top-level category) —"

    def clean_name(self):
        return self.cleaned_data["name"].strip()


class StatusForm(BootstrapFormMixin, forms.Form):
    status = forms.ChoiceField(choices=())
    note = forms.CharField(required=False, max_length=500, label="Note to the author", widget=forms.Textarea(attrs={"rows": 2}),
                           help_text="Required when sending an article back for changes.")

    def __init__(self, *args, user, article, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = services.allowed_transitions(user, article)


class FilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "What are you looking for?"}))
    category = forms.ModelChoiceField(KBCategory.objects.none(), required=False, empty_label="All categories")
    article_type = forms.ChoiceField(required=False, label="Type", choices=[("", "All types")] + list(KBArticle.ArticleType.choices))
    tag = forms.CharField(required=False, widget=forms.TextInput(attrs={"placeholder": "tag"}))
    status = forms.ChoiceField(required=False, choices=[("", "Any status")] + list(KBArticle.Status.choices))

    def __init__(self, *args, show_status=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = KBCategory.objects.filter(is_active=True).select_related("parent").order_by("parent__name", "name")
        self.fields["category"].label_from_instance = category_label
        if not show_status:
            del self.fields["status"]
