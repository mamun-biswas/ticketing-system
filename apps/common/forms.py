from django import forms
from django.conf import settings

from apps.common.uploads import ALLOWED_TYPES, validate_upload


# Labels Django derives from model field names or uses in its own password forms, in plain words (UI polish phase 4).
# Only the wording on forms: models, stored data and the audit log keep their names.
PLAIN_LABELS = {
    "Is active": "Active", "Is confidential": "Confidential", "Is primary": "Primary contact", "Employee id": "Employee ID",
    "Contract no": "Contract number", "Old password": "Current password", "New password confirmation": "Confirm new password",
}


class BootstrapFormMixin:
    """Applies Bootstrap 5 classes to widgets and flags invalid fields (`is-invalid`); plain labels and empty choices."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")  # design system: labels without a trailing colon
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            self._plain_words(field)
            widget = field.widget
            if isinstance(widget, forms.CheckboxSelectMultiple):
                css = "form-check-input"
            elif isinstance(widget, forms.CheckboxInput):
                css = "form-check-input"
            elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
                css = "form-select"
            else:
                css = "form-control"
            widget.attrs["class"] = f'{widget.attrs.get("class", "")} {css}'.strip()
        self._describe()

    @staticmethod
    def _plain_words(field):
        """Readable labels; "---------" becomes "— Choose —" (required) or "— None —"."""
        if field.label is not None:
            field.label = PLAIN_LABELS.get(str(field.label), field.label)
        empty = "— Choose —" if field.required else "— None —"
        if isinstance(field, forms.ModelChoiceField):
            if field.empty_label == "---------":
                field.empty_label = empty
        elif isinstance(field, forms.ChoiceField):
            choices = list(field.choices)
            if choices and choices[0][0] in ("", None) and choices[0][1] == "---------":
                field.choices = [("", empty)] + choices[1:]

    def _describe(self):
        """Link help text and errors to their inputs for screen readers (ids match components/form_field.html)."""
        if not self.auto_id:
            return
        for name, field in self.fields.items():
            ids = []
            auto = self.auto_id % self.add_prefix(name) if "%s" in str(self.auto_id) else self.add_prefix(name)
            if field.help_text:
                ids.append(f"{auto}_help")
            if self.is_bound and self._errors is not None and name in self._errors:
                ids.append(f"{auto}_error")
                field.widget.attrs["aria-invalid"] = "true"
            if ids:
                field.widget.attrs["aria-describedby"] = " ".join(ids)

    def full_clean(self):
        super().full_clean()
        if self.is_bound:
            for name in self.errors:
                if name in self.fields:
                    widget = self.fields[name].widget
                    widget.attrs["class"] = f'{widget.attrs.get("class", "")} is-invalid'.strip()
            self._describe()


# ------------------------------------------------------------------ several attachments in one field
# (moved here from apps/tickets/forms.py so tickets and knowledge articles share them; still importable from there)
class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """File field that accepts several files (one or none is fine too); cleans to a list."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput(attrs={"multiple": True}))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        files = data if isinstance(data, (list, tuple)) else ([data] if data else [])
        return [super(MultipleFileField, self).clean(f, initial) for f in files]


class AttachmentsMixin:
    """`file` field with several attachments: each validated (type, content, size), at most a number of files.
    Result in `self.uploads` = [(file, ValidatedUpload), ...].

    The limits come from the settings named in `attach_max_bytes_setting` / `attach_max_files_setting`: tickets use
    TICKET_ATTACHMENT_MAX_BYTES / _FILES, knowledge articles KB_ATTACHMENT_MAX_BYTES / _FILES."""

    attach_max_bytes_setting = "TICKET_ATTACHMENT_MAX_BYTES"
    attach_max_files_setting = "TICKET_ATTACHMENT_MAX_FILES"

    @property
    def attach_max_bytes(self):
        return getattr(settings, self.attach_max_bytes_setting)

    @property
    def attach_max_files(self):
        return getattr(settings, self.attach_max_files_setting)

    def _setup_attachments(self):
        self.uploads = []
        field = self.fields.get("file")
        if field is not None:
            mb, count = self.attach_max_bytes // (1024 * 1024), self.attach_max_files
            field.help_text = (f"Optional. Up to {count} files, max {mb} MB each: PDF, Word, Excel, PowerPoint, "
                               "PNG/JPG, TXT or CSV. You can also paste a screenshot (Ctrl+V).")
            field.widget.attrs.update({"data-attach": "", "data-max-bytes": self.attach_max_bytes,
                                       "data-max-files": count, "accept": ",".join(sorted(ALLOWED_TYPES))})

    def clean_file(self):
        files = [f for f in (self.cleaned_data.get("file") or []) if f]
        if len(files) > self.attach_max_files:
            raise forms.ValidationError(f"Attach at most {self.attach_max_files} files at a time.")
        errors, uploads = [], []
        for f in files:
            try:
                uploads.append((f, validate_upload(f, max_size=self.attach_max_bytes)))
            except forms.ValidationError as exc:
                errors.extend(f"{f.name}: {m}" for m in exc.messages)
        if errors:
            raise forms.ValidationError(errors)
        self.uploads = uploads
        return files

    @property
    def upload_info(self):  # backwards compatible: the first attachment's info
        return self.uploads[0][1] if getattr(self, "uploads", None) else None
