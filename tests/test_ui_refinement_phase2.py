"""Visual refinement phase 2 (Dec 2026): dropdown menus, dialogs, toasts, command palette, searchable select.

Structure checks for the browser behaviour verified with Playwright (see docs/UI_UX_IMPLEMENTATION_REPORT.md):
menus fade out and use Popper's fixed strategy inside scrolling containers; the confirmation dialog shows a tone and an
action label for destructive actions; toasts and dialogs follow the token system; the palette shows group headings while
its listbox keeps options only; long people/vendor/department/category lists get the searchable select, which keeps the
real select (name, value, validation) in the form.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

BASE = Path(settings.BASE_DIR)
CSS = (BASE / "static/css/app.css").read_text(encoding="utf-8")
JS = (BASE / "static/js/app.js").read_text(encoding="utf-8")
SS = (BASE / "static/js/searchable-select.js").read_text(encoding="utf-8")
TEMPLATES = BASE / "templates"


class DropdownTests(SimpleTestCase):
    def test_menu_spec(self):
        menu = CSS[CSS.index(".dropdown-menu { --bs-dropdown-bg"):]
        menu = menu[:menu.index("}")]
        for decl in ("--bs-dropdown-box-shadow: var(--tv-shadow-md)", "--bs-dropdown-item-padding-y: 6px", "--bs-dropdown-header-padding-x: 8px"):
            self.assertIn(decl, menu)
        self.assertIn(".dropdown-item { display: flex; align-items: center; gap: 10px; min-height: 32px;", CSS)
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".dropdown-item { min-height: 40px; }", touch)

    def test_open_and_close_animations_compose_with_popper(self):
        for name in ("tv-pop", "tv-pop-out"):
            frames = re.search(r"@keyframes " + name + r" \{(.*)\}", CSS).group(1)
            self.assertIn("translate:", frames)
            self.assertNotIn("transform", frames)
        self.assertIn(".dropdown-menu.tv-menu-closing { animation: tv-pop-out", CSS)

    def test_js_fixed_strategy_and_fade_out(self):
        self.assertIn('t.setAttribute("data-bs-popper-config", \'{"strategy":"fixed"}\')', JS)
        self.assertIn('".table-responsive [data-bs-toggle=\'dropdown\']', JS)
        self.assertIn('document.addEventListener("hide.bs.dropdown"', JS)
        self.assertIn('menu.classList.contains("tv-user-menu")', JS)  # the account menu keeps its own transition
        self.assertIn('prefers-reduced-motion: reduce', JS)

    def test_account_menu_labels_sentence_case(self):
        rule = CSS[CSS.index(".tv-user-facts dt {"):]  # the labels of the menu since 29 Dec 2026
        self.assertNotIn("uppercase", rule[:rule.index("}")])


class DialogToastTests(SimpleTestCase):
    def test_confirm_dialog_tone(self):
        core = (TEMPLATES / "layout/core.html").read_text(encoding="utf-8")
        self.assertIn('id="tvConfirmIcon"', core)
        self.assertIn('modal.classList.toggle("tv-tone-danger", danger)', JS)
        self.assertIn('ok.className = "btn " + (danger ? "btn-danger" : "btn-primary")', JS)
        self.assertIn('form.getAttribute("data-confirm-ok") || "Confirm"', JS)
        self.assertIn(".tv-tone-danger .tv-dialog-icon", CSS)

    def test_destructive_confirms_are_marked(self):
        marked = 0
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for form in re.findall(r"<form[^>]*data-confirm=[^>]*>", text):
                if "Deactivate" in form or "Unlink" in form or "Remove" in form or "Archive" in form:
                    self.assertIn('data-confirm-tone="danger"', form, path.name)
                    marked += 1
        self.assertGreaterEqual(marked, 14)

    def test_dialog_and_toast_tokens(self):
        self.assertIn("--bs-modal-box-shadow: var(--tv-shadow-lg)", CSS)
        self.assertIn("--bs-modal-width: 480px", CSS)
        self.assertIn(".modal.fade .modal-dialog { transform: translateY(8px) scale(.98);", CSS)
        self.assertIn(".modal-footer { padding: var(--sp-3) var(--sp-5) var(--sp-5); gap: var(--sp-2); }", CSS)
        self.assertIn(".tv-toast.show { animation: tv-toast-in", CSS)
        self.assertIn(".tv-toast-error .tv-toast-icon { background: var(--tv-danger-soft);", CSS)

    def test_toast_behaviour_kept(self):
        core = (TEMPLATES / "layout/core.html").read_text(encoding="utf-8")
        self.assertIn("data-bs-autohide=\"{% if kind == 'error' or kind == 'warning' %}false{% else %}true{% endif %}\"", core)


class PaletteTests(SimpleTestCase):
    def test_group_headings_hidden_from_the_listbox(self):
        self.assertIn('head.className = "tv-palette-group"; head.setAttribute("aria-hidden", "true");', JS)
        self.assertIn('head.setAttribute("role", "presentation")', JS)
        self.assertIn('sec.className = "visually-hidden"; sec.textContent = ", " + r.section;', JS)


class SearchableSelectTests(SimpleTestCase):
    def test_which_selects(self):
        self.assertIn("MIN_OPTIONS = 12", SS)
        self.assertIn("ALWAYS = /^(requester|assignee|owner|vendor|department|category|subcategory)$/", SS)
        for never in ("select.multiple", 'select.hasAttribute("data-native")', 'select.hasAttribute("data-autosubmit")'):
            self.assertIn(never, SS)

    def test_aria_pattern(self):
        for part in ('input.setAttribute("role", "combobox")', 'input.setAttribute("aria-autocomplete", "list")', 'list.setAttribute("role", "listbox")',
                     'el.setAttribute("role", "option")', 'groupBox.setAttribute("role", "group")', "aria-activedescendant", '"No matches"'):
            self.assertIn(part, SS)

    def test_real_select_stays_in_the_form(self):
        self.assertIn('select.classList.add("tv-ss-native")', SS)
        self.assertIn('select.dispatchEvent(new Event("change", {bubbles: true}))', SS)
        self.assertIn('select.addEventListener("focus", function () { input.focus(); })', SS)  # error summary links
        self.assertIn('l.setAttribute("for", input.id)', SS)
        self.assertNotIn("input.name", SS)  # the text box is never submitted
        self.assertIn('sub.dispatchEvent(new Event("tv-select-sync"))', JS)

    def test_list_never_clipped_and_touch_size(self):
        self.assertIn(".tv-ss-list { position: fixed;", CSS)
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-ss-option { min-height: 40px; }", touch)


class PagesLoadScriptTests(TestCase):
    def test_script_on_every_page(self):
        user = get_user_model().objects.create_user("p2.manager", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(user)
        for url in (reverse("tickets:ticket_list"), reverse("tickets:ticket_create")):
            html = self.client.get(url).content.decode()
            self.assertIn("js/searchable-select", html)
            self.assertIn('id="tvConfirmIcon"', html)
