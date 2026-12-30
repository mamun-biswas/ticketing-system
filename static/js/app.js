// Shared UI behaviour (progressive enhancement; every page works without it).
// Theme toggle, sidebar collapse + groups + tooltips, global search shortcut, toasts, confirmation dialog, loading states.
(function () {
  "use strict";
  var root = document.documentElement;
  function store(key, value) { try { if (value === undefined) { return localStorage.getItem(key); } localStorage.setItem(key, value); } catch (e) { return null; } }

  // ---- theme
  function applyThemeIcon() {
    var dark = root.getAttribute("data-bs-theme") === "dark";
    document.querySelectorAll("[data-theme-icon]").forEach(function (el) { el.className = dark ? "icon-sun" : "icon-moon"; });
    document.querySelectorAll("[data-theme-toggle]").forEach(function (b) { b.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme"); });
  }

  // ---- sidebar
  var navTips = [];
  function collapsed() { return root.classList.contains("tv-sidebar-collapsed"); }
  function syncSidebar() {
    var on = collapsed();
    document.querySelectorAll("[data-sidebar-collapse]").forEach(function (b) {
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.setAttribute("aria-label", on ? "Expand sidebar" : "Collapse sidebar");
      b.setAttribute("title", on ? "Expand sidebar" : "Collapse sidebar");
    });
    navTips.forEach(function (t) { if (on && window.innerWidth >= 992) { t.enable(); } else { t.hide(); t.disable(); } });
  }
  function initSidebar() {
    var openGroups = {};
    try { openGroups = JSON.parse(store("tv-nav-groups") || "{}"); } catch (e) { openGroups = {}; }
    document.querySelectorAll("[data-nav-group]").forEach(function (g) {
      var key = g.getAttribute("data-nav-group"), btn = g.querySelector(".tv-nav-group-toggle");
      var closed = openGroups[key] === false && !g.hasAttribute("data-has-active");
      g.classList.toggle("is-collapsed", closed);
      btn.setAttribute("aria-expanded", closed ? "false" : "true");
      btn.addEventListener("click", function () {
        var nowClosed = !g.classList.contains("is-collapsed");
        g.classList.toggle("is-collapsed", nowClosed);
        btn.setAttribute("aria-expanded", nowClosed ? "false" : "true");
        openGroups[key] = !nowClosed;
        store("tv-nav-groups", JSON.stringify(openGroups));
      });
    });
    if (window.bootstrap) {
      document.querySelectorAll("[data-nav-tip]").forEach(function (a) {
        navTips.push(new bootstrap.Tooltip(a, { title: a.getAttribute("data-nav-tip"), placement: "right", trigger: "hover focus", container: "body" }));
      });
    }
    document.querySelectorAll("[data-sidebar-collapse]").forEach(function (b) {
      b.addEventListener("click", function () {
        root.classList.toggle("tv-sidebar-collapsed");
        store("tv-sidebar", collapsed() ? "collapsed" : "expanded");
        syncSidebar();
      });
    });
    // Phone menu: Bootstrap gives the open sidebar role="dialog"; a dialog needs a name, a plain <div> may not have one.
    var side = document.getElementById("tvSidebar");
    if (side) {
      side.addEventListener("show.bs.offcanvas", function () { side.setAttribute("aria-label", "Main navigation"); });
      side.addEventListener("hidden.bs.offcanvas", function () { side.removeAttribute("aria-label"); });
    }
    window.addEventListener("resize", syncSidebar);
    syncSidebar();
  }

  // ---- single-key shortcuts can be turned off (WCAG 2.1.4); stored per browser, default on
  window.tvSingleKeys = function () {
    try { return localStorage.getItem("tv-single-keys") !== "off"; } catch (e) { return true; }
  };

  // ---- "/" focuses the global search (not while typing in a field)
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey || !window.tvSingleKeys()) { return; }
    var t = e.target, tag = t && t.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable)) { return; }
    var box = document.querySelector("[data-global-search]");
    if (box && box.offsetParent !== null) { e.preventDefault(); box.focus(); }
  });

  document.addEventListener("DOMContentLoaded", function () {
    applyThemeIcon();
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var next = root.getAttribute("data-bs-theme") === "dark" ? "light" : "dark";
        root.setAttribute("data-bs-theme", next);
        store("tv-theme", next);
        applyThemeIcon();
        document.dispatchEvent(new CustomEvent("tv:themechange", { detail: { theme: next } }));
      });
    });
    initSidebar();
    if (window.bootstrap) {
      document.querySelectorAll(".toast").forEach(function (el) { bootstrap.Toast.getOrCreateInstance(el).show(); });
      document.querySelectorAll("[data-bs-toggle='tooltip']").forEach(function (el) { bootstrap.Tooltip.getOrCreateInstance(el); });
    }
  });

  // Disabled buttons are left out of the submitted data, so before disabling a form's submit buttons copy the clicked
  // button's name=value (e.g. the knowledge-base vote "helpful=yes") into a hidden field.
  function keepSubmitter(form, submitter) {
    form.querySelectorAll("input[data-submitter-copy]").forEach(function (el) { el.remove(); });
    if (!submitter || !submitter.name || submitter.form !== form) { return; }
    var copy = document.createElement("input");
    copy.type = "hidden";
    copy.name = submitter.name;
    copy.value = submitter.value;
    copy.setAttribute("data-submitter-copy", "");
    form.appendChild(copy);
  }

  // ---- confirmation dialog: <form data-confirm="Message" data-confirm-title="Title">
  var pendingForm = null;
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.hasAttribute || !form.hasAttribute("data-confirm")) { return; }
    e.preventDefault();
    pendingForm = form;
    keepSubmitter(form, e.submitter);  // form.submit() below sends no clicked button
    document.getElementById("tvConfirmTitle").textContent = form.getAttribute("data-confirm-title") || "Please confirm";
    document.getElementById("tvConfirmBody").textContent = form.getAttribute("data-confirm");
    // Tone (visual refinement phase 2): data-confirm-tone="danger" = destructive (red icon tile + red confirm button);
    // data-confirm-ok names the action on the button ("Deactivate", "Remove"); default "Confirm".
    var modal = document.getElementById("tvConfirmModal"), danger = form.getAttribute("data-confirm-tone") === "danger";
    var ok = document.getElementById("tvConfirmOk"), icon = document.getElementById("tvConfirmIcon");
    modal.classList.toggle("tv-tone-danger", danger);
    ok.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    ok.textContent = form.getAttribute("data-confirm-ok") || "Confirm";
    if (icon) { icon.firstElementChild.className = danger ? "icon-triangle-alert" : "icon-circle-help"; }
    bootstrap.Modal.getOrCreateInstance(modal).show();
  });
  document.addEventListener("DOMContentLoaded", function () {
    var ok = document.getElementById("tvConfirmOk");
    if (!ok) { return; }
    ok.addEventListener("click", function () {
      if (pendingForm) { var f = pendingForm; pendingForm = null; f.submit(); }
    });
    // Prevent double submits on normal forms.
    document.querySelectorAll("form[method='post']:not([data-confirm])").forEach(function (f) {
      f.addEventListener("submit", function (e) {
        keepSubmitter(f, e.submitter);
        markLoading(f, e.submitter);
        f.querySelectorAll("button[type='submit']").forEach(function (b) { b.disabled = true; });
      });
    });
  });

  // ---- loading states
  // The clicked submit button shows a spinner over its label (.is-loading, visual refinement phase 1): same width, no jump.
  function markLoading(form, submitter) {
    var b = submitter && submitter.classList && submitter.classList.contains("btn") ? submitter : form.querySelector("button[type=submit].btn");
    if (b) { b.classList.add("is-loading"); b.setAttribute("aria-busy", "true"); }
  }
  // <form data-loading>: shows [data-loading-spinner], disables submit buttons and dims [data-loading-target] (e.g. the results table).
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.hasAttribute || !form.hasAttribute("data-loading") || e.defaultPrevented) { return; }
    form.querySelectorAll("[data-loading-spinner]").forEach(function (el) { el.classList.remove("d-none"); });
    keepSubmitter(form, e.submitter);
    markLoading(form, e.submitter);
    form.querySelectorAll("button[type=submit]").forEach(function (b) { b.setAttribute("disabled", "disabled"); });
    var sel = form.getAttribute("data-loading");
    var target = sel ? document.querySelector(sel) : null;
    if (target) { target.classList.add("tv-loading"); target.setAttribute("aria-busy", "true"); }
  });
  // Links with [data-loading-link] (sorting, paging, quick views) dim their [data-loading-target] while the next page loads.
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a[data-loading-link]");
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) { return; }
    var sel = a.getAttribute("data-loading-link");
    var target = sel ? document.querySelector(sel) : null;
    if (target) { target.classList.add("tv-loading"); target.setAttribute("aria-busy", "true"); }
  });
  // Selects with [data-autosubmit] submit their form on change (page size, quick filters).
  document.addEventListener("change", function (e) {
    var el = e.target;
    if (el.hasAttribute && el.hasAttribute("data-autosubmit") && el.form) {
      if (el.form.requestSubmit) { el.form.requestSubmit(); } else { el.form.submit(); }
    }
  });
  // Restore everything when the page comes back from the back/forward cache.
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-loading] button[type=submit]").forEach(function (b) { b.removeAttribute("disabled"); });
    document.querySelectorAll("form[data-loading] [data-loading-spinner]").forEach(function (el) { el.classList.add("d-none"); });
    document.querySelectorAll(".tv-loading").forEach(function (el) { el.classList.remove("tv-loading"); el.removeAttribute("aria-busy"); });
    document.querySelectorAll(".btn.is-loading").forEach(function (b) { b.classList.remove("is-loading"); b.removeAttribute("aria-busy"); b.disabled = false; });
  });

  // ---- Clear button for search inputs (visual refinement phase 1): inputs inside .tv-filter-search and input[data-clearable]
  // get a small "Clear search" button while they hold text. Clearing does not submit the form (the user presses Apply).
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".tv-filter-search input.form-control, input[data-clearable]").forEach(function (input) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tv-input-clear";
      btn.setAttribute("aria-label", "Clear search");
      btn.innerHTML = '<i class="icon-x" aria-hidden="true"></i>';
      input.classList.add("has-clear");
      input.insertAdjacentElement("afterend", btn);
      function sync() { btn.hidden = !input.value; }
      input.addEventListener("input", sync);
      btn.addEventListener("click", function () {
        input.value = "";
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
        sync();
        input.focus();
      });
      sync();
    });
  });
})();

// Password fields: show/hide button ([data-password-toggle="<input id>"]) and Caps Lock warning ([data-caps-warning="<hint id>"]).
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-password-toggle]");
    if (!btn) { return; }
    var input = document.getElementById(btn.getAttribute("data-password-toggle"));
    if (!input) { return; }
    var show = input.type === "password";
    input.type = show ? "text" : "password";
    btn.setAttribute("aria-pressed", show ? "true" : "false");
    btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
    var icon = btn.querySelector("i");
    if (icon) { icon.className = show ? "icon-eye-off" : "icon-eye"; }
    input.focus();
  });
  function caps(e) {
    var input = e.target;
    if (!input.hasAttribute || !e.getModifierState) { return; }
    var hintId = input.getAttribute("data-caps-warning") || (input.type === "password" && input.id ? input.id + "_caps" : "");
    var hint = hintId ? document.getElementById(hintId) : null;
    if (hint) { hint.textContent = e.getModifierState("CapsLock") ? "Caps Lock is on." : ""; }
  }
  document.addEventListener("keydown", caps);
  document.addEventListener("keyup", caps);
})();

// Record pages (tickets, incidents): activity filter, status-dependent fields, reply box. The pages work without them.
(function () {
  "use strict";
  document.addEventListener("DOMContentLoaded", function () {
    // Activity filter: All / Comments / Changes.
    var bar = document.querySelector("[data-activity-filter]");
    if (bar) {
      bar.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-filter]");
        if (!btn) { return; }
        e.preventDefault();
        var f = btn.getAttribute("data-filter");
        bar.querySelectorAll("[data-filter]").forEach(function (b) {
          var on = b === btn; b.classList.toggle("active", on); b.setAttribute("aria-pressed", on ? "true" : "false");
        });
        document.querySelectorAll("#activity > li[data-kind]").forEach(function (li) {
          li.hidden = f !== "all" && li.getAttribute("data-kind") !== f;
        });
      });
    }
    // Status form: show the resolution box only for resolved/closed, the reason box only for reopened.
    document.querySelectorAll("[data-status-form]").forEach(function (form) {
      var select = form.querySelector("select[name=status]");
      if (!select) { return; }
      function sync() {
        form.querySelectorAll("[data-show-for]").forEach(function (box) {
          var show = box.getAttribute("data-show-for").split(" ").indexOf(select.value) !== -1;
          var hasError = box.querySelector(".tv-field-error");
          box.hidden = !show && !hasError;
        });
      }
      select.addEventListener("change", sync);
      sync();
    });
    // Composer: internal-note styling + button label, chosen file name.
    var composer = document.querySelector("[data-composer]");
    if (composer) {
      var internal = composer.querySelector("input[name=is_internal]");
      var label = composer.querySelector("[data-composer-submit] span");
      function syncInternal() {
        var on = internal && internal.checked;
        composer.classList.toggle("is-note", !!on);
        if (label) { label.textContent = on ? "Add internal note" : "Add comment"; }
      }
      if (internal) { internal.addEventListener("change", syncInternal); syncInternal(); }
      var file = composer.querySelector("input[type=file]");
      var fileLabel = composer.querySelector("[data-file-label]");
      if (file && fileLabel) {
        file.addEventListener("change", function () { fileLabel.textContent = file.files.length ? file.files[0].name : "Attach file"; });
      }
    }
  });
})();

// File drop zone: show the chosen file name and a drag-over state ([data-dropzone] containing an <input type=file>).
(function () {
  "use strict";
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-dropzone]").forEach(function (zone) {
      var input = zone.querySelector("input[type=file]"), label = zone.querySelector("[data-dropzone-label]");
      if (!input) { return; }
      var original = label ? label.textContent : "";
      function show() {
        var f = input.files && input.files[0];
        zone.classList.toggle("has-file", !!f);
        if (label) { label.textContent = f ? f.name + " (" + Math.max(1, Math.round(f.size / 1024)) + " KB)" : original; }
      }
      input.addEventListener("change", show);
      ["dragenter", "dragover"].forEach(function (ev) { zone.addEventListener(ev, function () { zone.classList.add("is-dragover"); }); });
      ["dragleave", "drop"].forEach(function (ev) { zone.addEventListener(ev, function () { zone.classList.remove("is-dragover"); }); });
    });
  });
})();

// Scrolling tables: a table wider (or, with a sticky header, taller) than its box becomes a keyboard-focusable,
// labelled region so keyboard users can scroll it with the arrow keys (WCAG 2.1.1; axe "scrollable-region-focusable").
(function () {
  "use strict";
  function label(box) {
    var section = box.closest("section[aria-labelledby]");
    var heading = section && document.getElementById(section.getAttribute("aria-labelledby"));
    var caption = box.querySelector("caption");
    return (caption && caption.textContent.trim()) || (heading && heading.textContent.trim()) || (box.matches("pre") ? "Code" : "Table");
  }
  function sync() {
    document.querySelectorAll(".table-responsive, .kb-body pre").forEach(function (box) {  // phase 5: also long code lines in articles
      // UI polish phase 3: a list that fits its card scrolls with the page and gets a sticky header (CSS: .tv-fits)
      var fits = box.classList.contains("tv-table-sticky") && box.scrollWidth <= box.clientWidth;
      box.classList.toggle("tv-fits", fits);
      var scrolls = !fits && (box.scrollWidth > box.clientWidth || (getComputedStyle(box).overflowY !== "hidden" && box.scrollHeight > box.clientHeight));
      if (scrolls && !box.hasAttribute("tabindex")) {
        box.setAttribute("tabindex", "0"); box.setAttribute("role", "region"); box.setAttribute("aria-label", label(box) + " (scrollable)");
        box.setAttribute("data-tv-scroll-region", "");
      } else if (!scrolls && box.hasAttribute("data-tv-scroll-region")) {
        ["tabindex", "role", "aria-label", "data-tv-scroll-region"].forEach(function (a) { box.removeAttribute(a); });
      }
    });
  }
  var timer;
  document.addEventListener("DOMContentLoaded", sync);
  window.addEventListener("resize", function () { clearTimeout(timer); timer = setTimeout(sync, 150); });
})();

// Category -> sub-category: a select[data-subcategory-select] lists only the sub-categories of the category chosen in
// the select[data-category-select] of the same form (options carry data-parent). Ticket form: nothing to choose until a
// category is picked. Filters (data-subcategory-filter): all sub-categories ("Category › Sub") while no category is
// chosen, and picking a sub-category first selects its category. The server always validates the pair.
(function () {
  "use strict";
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("select[data-subcategory-select]").forEach(function (sub) {
      var cat = (sub.form || document).querySelector("select[data-category-select]");
      if (!cat) { return; }
      var isFilter = sub.hasAttribute("data-subcategory-filter");
      var empty = sub.querySelector('option[value=""]');
      var emptyText = empty ? empty.textContent : "";
      function sync(clearInvalid) {
        var parent = cat.value, visible = 0;
        Array.prototype.forEach.call(sub.options, function (opt) {
          if (!opt.value) { return; }
          var show = parent ? opt.getAttribute("data-parent") === parent : isFilter;
          opt.hidden = !show;
          opt.disabled = !show;
          // Short label ("Sub") once the category is chosen; the full "Category › Sub" otherwise.
          if (!opt.hasAttribute("data-full")) { opt.setAttribute("data-full", opt.textContent); }
          var full = opt.getAttribute("data-full"), cut = full.indexOf(" › ");
          opt.textContent = parent && cut > -1 ? full.slice(cut + 3) : full;
          if (show) { visible += 1; }
        });
        if (clearInvalid && sub.selectedOptions.length && sub.selectedOptions[0].disabled) { sub.value = ""; }
        sub.dispatchEvent(new Event("tv-select-sync"));  // a searchable select shows the new value (no "change": no loop)
        if (empty && isFilter) {   // say why the list is empty instead of showing a useless drop-down
          empty.textContent = parent && !visible ? "No subcategories" : emptyText;
        }
      }
      cat.addEventListener("change", function () { sync(true); });
      if (isFilter) {
        sub.addEventListener("change", function () {
          var opt = sub.selectedOptions[0];
          var parent = opt && opt.getAttribute("data-parent");
          if (parent && cat.value !== parent) { cat.value = parent; cat.dispatchEvent(new Event("tv-select-sync")); sync(false); }
        });
      }
      sync(false);
    });
  });

  // ---- New role: permissions grouped by module (Dec 2026)
  // <form data-perm-form>: each [data-perm-group] has "Select all" [data-perm-all] / "Clear" [data-perm-none] buttons and a
  // [data-perm-count]; [data-perm-total] shows how many permissions are selected in all groups.
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("form[data-perm-form]").forEach(function (form) {
      var total = form.querySelector("[data-perm-total]");
      function update() {
        var all = 0;
        form.querySelectorAll("[data-perm-group]").forEach(function (group) {
          var n = group.querySelectorAll("input[type=checkbox]:checked").length;
          var count = group.querySelector("[data-perm-count]");
          if (count) { count.textContent = n; }
          all += n;
        });
        if (total) { total.textContent = all; }
      }
      form.querySelectorAll("[data-perm-group]").forEach(function (group) {
        function setAll(on) {  // only the permissions shown for the chosen "Role for"
          group.querySelectorAll("li:not([hidden]) input[type=checkbox]").forEach(function (box) { box.checked = on; });
          update();
        }
        var allBtn = group.querySelector("[data-perm-all]"), noneBtn = group.querySelector("[data-perm-none]");
        if (allBtn) { allBtn.addEventListener("click", function () { setAll(true); }); }
        if (noneBtn) { noneBtn.addEventListener("click", function () { setAll(false); }); }
      });
      // "Role for" (Dec 2026): roles for vendor users only list vendor-safe Tickets/Incidents/Knowledge base permissions;
      // permissions hidden by switching to "Vendor users" are cleared (the server refuses them anyway).
      function applyAudience() {
        var picked = form.querySelector("input[name=audience]:checked");
        var vendor = !!picked && picked.value === "vendor";
        form.querySelectorAll("[data-internal-only]").forEach(function (el) {
          el.hidden = vendor;
          if (vendor) { el.querySelectorAll("input[type=checkbox]").forEach(function (box) { box.checked = false; }); }
        });
        form.querySelectorAll("[data-audience-only]").forEach(function (el) {
          el.hidden = el.getAttribute("data-audience-only") !== (vendor ? "vendor" : "internal");
        });
        form.querySelectorAll("[data-perm-group]").forEach(function (group) {
          var of = group.querySelector("[data-perm-of]");
          if (of) { of.textContent = group.querySelectorAll("li:not([hidden])").length; }
        });
        update();
      }
      form.querySelectorAll("input[name=audience]").forEach(function (radio) { radio.addEventListener("change", applyAudience); });
      form.addEventListener("change", update);
      applyAudience();
    });
  });

  // ---- User form "User type" (Dec 2026): [data-type-only="internal|vendor"] parts (vendor organisation, roles) are shown
  // only for the chosen type; roles of the other type are unticked when hidden (the server refuses them anyway).
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-user-type-form]").forEach(function (section) {
      var select = section.querySelector("select[name=user_type]");
      if (!select) { return; }
      function apply() {
        section.querySelectorAll("[data-type-only]").forEach(function (el) {
          var show = el.getAttribute("data-type-only") === select.value;
          el.hidden = !show;
          if (!show) { el.querySelectorAll("input[type=checkbox]").forEach(function (box) { box.checked = false; }); }
        });
      }
      select.addEventListener("change", apply);
      apply();
    });
  });
})();

// ---- Forms (UI/UX audit Group 3, Dec 2026)
// Error summary [data-error-summary]: focused after a failed save; its links move focus to the field.
// Unsaved changes form[data-unsaved-guard]: the browser asks before leaving when a field changed and the form was not
// submitted. A page shown again after a failed save counts as unsaved (what was typed is not stored yet).
(function () {
  "use strict";
  function fieldFor(link) {
    var form = link.closest("form") || document;
    var id = (link.getAttribute("href") || "").slice(1);
    var el = id ? document.getElementById(id) : null;
    if (!el || el.type === "hidden" || el.offsetParent === null) {
      var name = link.getAttribute("data-error-field");
      var named = name ? form.querySelectorAll("[name='" + name + "']") : [];
      for (var i = 0; i < named.length; i++) { if (named[i].type !== "hidden") { return named[i]; } }
    }
    return el;
  }
  function snapshot(form) {
    var parts = [];
    new FormData(form).forEach(function (value, key) {
      if (key === "csrfmiddlewaretoken") { return; }
      parts.push(key + "=" + (typeof value === "string" ? value : (value.name + ":" + value.size)));
    });
    return parts.join("&");
  }
  document.addEventListener("click", function (e) {
    var link = e.target.closest && e.target.closest("[data-error-summary] a[data-error-field]");
    if (!link) { return; }
    var el = fieldFor(link);
    if (!el) { return; }
    e.preventDefault();
    var details = el.closest("details");
    if (details) { details.open = true; }
    el.scrollIntoView({block: "center"});
    el.focus({preventScroll: true});
  });
  document.addEventListener("DOMContentLoaded", function () {
    var summary = document.querySelector("[data-error-summary]");
    if (summary) { summary.scrollIntoView({block: "start"}); summary.focus({preventScroll: true}); }

    var guarded = [];
    document.querySelectorAll("form[data-unsaved-guard]").forEach(function (form) {
      var state = {form: form, initial: snapshot(form), lastSubmit: null,
                   failedSave: !!form.querySelector("[data-error-summary], .is-invalid, [aria-invalid='true']")};
      guarded.push(state);
      // Keep the event: when the page unloads every submit handler has run, so a cancelled submit is recognised.
      form.addEventListener("submit", function (e) { state.lastSubmit = e; });
      form.addEventListener("reset", function () { setTimeout(function () { state.initial = snapshot(form); state.failedSave = false; }, 0); });
    });
    if (!guarded.length) { return; }
    window.addEventListener("beforeunload", function (e) {
      for (var i = 0; i < guarded.length; i++) {
        var g = guarded[i];
        var submitted = g.lastSubmit && !g.lastSubmit.defaultPrevented;
        if (!submitted && (g.failedSave || snapshot(g.form) !== g.initial)) {
          e.preventDefault();
          e.returnValue = "";  // the browser shows its own "Leave site?" message
          return "";
        }
      }
    });
    window.addEventListener("pageshow", function (e) {
      if (e.persisted) { guarded.forEach(function (g) { g.lastSubmit = null; }); }
    });
  });
})();


// ---- Command palette (Ctrl/Cmd+K) and keyboard shortcuts (UI/UX audit M6, Dec 2026)
// Data: templates/layout/_palette.html (json_script "tv-palette-data", permission-filtered on the server).
(function () {
  "use strict";
  var NUMBER = /^(tkt-?)?(\d{4})-?(\d{1,6})$/i;

  function typing(t) {
    var tag = t && t.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable);
  }
  function anyModalOpen() { return !!document.querySelector(".modal.show"); }

  document.addEventListener("DOMContentLoaded", function () {
    var dataEl = document.getElementById("tv-palette-data");
    var modalEl = document.getElementById("tvPalette");
    if (!dataEl || !modalEl || !window.bootstrap) { return; }
    var data = JSON.parse(dataEl.textContent);
    var input = document.getElementById("tvPaletteInput");
    var list = document.getElementById("tvPaletteList");
    var empty = document.getElementById("tvPaletteEmpty");
    var status = document.getElementById("tvPaletteStatus");
    var modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    var shortcutsEl = document.getElementById("tvShortcuts");
    var results = [], active = 0, opener = null;

    function qs(url, params) {
      var u = new URL(url, window.location.origin);
      Object.keys(params).forEach(function (k) { u.searchParams.set(k, params[k]); });
      return u.pathname + u.search;
    }
    function build(q) {
      var term = q.trim(), low = term.toLowerCase(), out = [];
      if (term) {
        var m = term.match(NUMBER);
        if (m && data.search.tickets) {
          var num = "TKT-" + m[2] + "-" + ("000000" + m[3]).slice(-6);
          out.push({label: "Open ticket " + num, url: qs(data.search.tickets, {q: num, go: "1"}), icon: "icon-ticket", section: "Ticket"});
        }
      }
      data.items.forEach(function (it) {
        if (!low || it.label.toLowerCase().indexOf(low) !== -1 || it.section.toLowerCase().indexOf(low) !== -1) { out.push(it); }
      });
      if (!low) {
        out.push({label: "Keyboard shortcuts", action: "shortcuts", icon: "icon-keyboard", section: "Help"});
      } else if ("keyboard shortcuts".indexOf(low) !== -1) {
        out.push({label: "Keyboard shortcuts", action: "shortcuts", icon: "icon-keyboard", section: "Help"});
      }
      if (term) {
        if (data.search.tickets) { out.push({label: "Search tickets for “" + term + "”", url: qs(data.search.tickets, {q: term}), icon: "icon-search", section: "Search"}); }
        if (data.search.incidents) { out.push({label: "Search incidents for “" + term + "”", url: qs(data.search.incidents, {q: term}), icon: "icon-search", section: "Search"}); }
        if (data.search.kb) { out.push({label: "Search the knowledge base for “" + term + "”", url: qs(data.search.kb, {q: term}), icon: "icon-search", section: "Search"}); }
      }
      return out;
    }
    // Label with the typed letters in bold (UI polish phase 2); built from text nodes, never from HTML.
    function mark(el, text, term) {
      var at = term ? text.toLowerCase().indexOf(term.toLowerCase()) : -1;
      if (at === -1) { el.textContent = text; return; }
      var m = document.createElement("mark"); m.textContent = text.slice(at, at + term.length);
      el.append(text.slice(0, at), m, text.slice(at + term.length));
    }
    function render() {
      results = build(input.value);
      active = Math.min(active, Math.max(results.length - 1, 0));
      list.textContent = "";
      var lastSection = null;
      results.forEach(function (r, i) {
        var li = document.createElement("li");
        li.id = "tvPaletteOpt" + i;
        li.setAttribute("role", "option");
        li.className = "tv-palette-item" + (i === active ? " active" : "");
        li.setAttribute("aria-selected", i === active ? "true" : "false");
        li.dataset.index = i;
        var icon = document.createElement("i"); icon.className = r.icon; icon.setAttribute("aria-hidden", "true");
        var label = document.createElement("span"); label.className = "tv-palette-label"; mark(label, r.label, r.section === "Search" ? "" : input.value.trim());
        li.appendChild(icon); li.appendChild(label);
        // Group heading above each section (visual refinement phase 2). Hidden from screen readers; the section name is
        // part of each option's name instead ("Tickets, Tickets"), so listbox children stay options only.
        if (r.section !== lastSection) {
          var head = document.createElement("li"); head.className = "tv-palette-group"; head.setAttribute("aria-hidden", "true");
          head.setAttribute("role", "presentation"); head.textContent = r.section; list.appendChild(head); lastSection = r.section;
        }
        var sec = document.createElement("span"); sec.className = "visually-hidden"; sec.textContent = ", " + r.section;
        li.appendChild(sec);
        list.appendChild(li);
      });
      empty.hidden = results.length > 0;
      if (results.length) { input.setAttribute("aria-activedescendant", "tvPaletteOpt" + active); }
      else { input.removeAttribute("aria-activedescendant"); }
      status.textContent = results.length + (results.length === 1 ? " result" : " results");
    }
    function move(delta) {
      if (!results.length) { return; }
      active = (active + delta + results.length) % results.length;
      list.querySelectorAll("[role=option]").forEach(function (li, i) {
        li.classList.toggle("active", i === active);
        li.setAttribute("aria-selected", i === active ? "true" : "false");
      });
      input.setAttribute("aria-activedescendant", "tvPaletteOpt" + active);
      var el = document.getElementById("tvPaletteOpt" + active);
      if (el && el.scrollIntoView) { el.scrollIntoView({block: "nearest"}); }
    }
    function choose(i, newTab) {
      var r = results[i];
      if (!r) { return; }
      if (r.action === "shortcuts") {
        modalEl.addEventListener("hidden.bs.modal", function once() {
          modalEl.removeEventListener("hidden.bs.modal", once); openShortcuts();
        });
        modal.hide();
        return;
      }
      if (newTab) { window.open(r.url, "_blank", "noopener"); modal.hide(); return; }
      window.location.href = r.url;
    }
    function open() {
      if (modalEl.classList.contains("show")) { input.select(); return; }
      if (anyModalOpen()) { return; }
      var side = document.getElementById("tvSidebar");  // phone menu: close it first, its focus trap would fight the dialog
      if (side && side.classList.contains("show") && bootstrap.Offcanvas) { bootstrap.Offcanvas.getOrCreateInstance(side).hide(); }
      opener = document.activeElement;
      input.value = ""; active = 0; render();
      modal.show();
    }
    function openShortcuts() {
      if (!shortcutsEl || anyModalOpen()) { return; }
      bootstrap.Modal.getOrCreateInstance(shortcutsEl).show();
    }
    window.tvOpenPalette = open;

    modalEl.addEventListener("shown.bs.modal", function () { input.focus(); });
    modalEl.addEventListener("hidden.bs.modal", function () { if (opener && opener.focus) { opener.focus(); } opener = null; });
    input.addEventListener("input", function () { active = 0; render(); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "Home" && e.ctrlKey) { e.preventDefault(); move(-active); }
      else if (e.key === "Enter") { e.preventDefault(); choose(active, e.ctrlKey || e.metaKey); }
    });
    list.addEventListener("mousedown", function (e) { e.preventDefault(); });  // keep focus in the input
    list.addEventListener("click", function (e) {
      var li = e.target.closest("[role=option]");
      if (li) { choose(parseInt(li.dataset.index, 10), e.ctrlKey || e.metaKey); }
    });
    document.querySelectorAll("[data-palette-open]").forEach(function (b) { b.addEventListener("click", open); });
    if (/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent)) {  // show the key Mac users press
      document.querySelectorAll("[data-kbd-mod]").forEach(function (k) { k.textContent = "\u2318K"; });
      document.querySelectorAll("[data-kbd-ctrl], [data-kbd-ctrl-text]").forEach(function (k) { k.textContent = "\u2318"; });
    }
    document.querySelectorAll("[data-shortcuts-open]").forEach(function (b) { b.addEventListener("click", openShortcuts); });

    // Shortcut switch (WCAG 2.1.4: single-key shortcuts can be turned off)
    var sw = document.getElementById("tvSingleKeys");
    function syncSwitch() {
      var on = window.tvSingleKeys();
      if (sw) { sw.checked = on; }
      document.querySelectorAll("#tvShortcuts [data-single-key]").forEach(function (r) { r.classList.toggle("tv-shortcut-off", !on); });
    }
    if (sw) {
      sw.addEventListener("change", function () {
        try { localStorage.setItem("tv-single-keys", sw.checked ? "on" : "off"); } catch (e) { /* storage blocked: stays on */ }
        syncSwitch();
      });
    }
    syncSwitch();

    var pendingG = 0;
    var GO = {d: "/", t: data.search.tickets, i: data.search.incidents, k: data.search.kb, n: null};
    data.items.forEach(function (it) { if (it.label === "Notifications") { GO.n = it.url; } if (it.label === "Dashboard") { GO.d = it.url; } });
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && (e.key === "k" || e.key === "K")) {
        e.preventDefault(); open(); return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey || typing(e.target) || anyModalOpen() || !window.tvSingleKeys()) { return; }
      if (e.key === "?") { e.preventDefault(); openShortcuts(); return; }
      if (pendingG && Date.now() - pendingG < 1500) {
        pendingG = 0;
        var url = GO[e.key.toLowerCase()];
        if (url) { e.preventDefault(); window.location.href = url; }
        return;
      }
      pendingG = (e.key === "g" || e.key === "G") ? Date.now() : 0;
    });
  });
})();

// ---- Bulk actions on the ticket list (UI/UX audit M7, Dec 2026). Markup: templates/tickets/_bulk_bar.html
(function () {
  "use strict";
  document.addEventListener("DOMContentLoaded", function () {
    var form = document.querySelector("[data-bulk-form]");
    if (!form) { return; }
    var items = Array.prototype.slice.call(document.querySelectorAll("[data-bulk-item]"));
    var all = document.querySelector("[data-bulk-all]");
    var count = form.querySelector("[data-bulk-count]");
    var action = form.querySelector("[data-bulk-action]");
    var statusSel = form.querySelector("[data-bulk-status]");
    // Visual refinement phase 3: with the script running, the action fields show only while rows are selected
    // (CSS: .tv-bulk-ready:not(.tv-bulk-active)); without it they stay visible and the server checks the request as before.
    form.classList.add("tv-bulk-ready");

    function selected() { return items.filter(function (c) { return c.checked; }); }
    function sync() {
      var n = selected().length;
      count.textContent = n;
      var problem = form.querySelector(".tv-bulk-problem"); if (problem && n) { problem.remove(); }
      form.classList.toggle("tv-bulk-active", n > 0);
      if (all) {
        all.checked = n > 0 && n === items.length;
        all.indeterminate = n > 0 && n < items.length;
      }
      items.forEach(function (c) { var tr = c.closest("tr"); if (tr) { tr.classList.toggle("tv-row-selected", c.checked); } });
    }
    function syncFields() {
      var a = action.value;
      form.querySelectorAll("[data-bulk-for]").forEach(function (w) {
        var k = w.getAttribute("data-bulk-for");
        var show = k === a || (k === "resolution" && a === "status" && statusSel && (statusSel.value === "resolved" || statusSel.value === "closed"));
        w.hidden = !show;
        w.querySelectorAll("select, input").forEach(function (f) { f.disabled = !show; });
      });
    }
    items.forEach(function (c) { c.addEventListener("change", sync); });
    if (all) { all.addEventListener("change", function () { items.forEach(function (c) { c.checked = all.checked; }); sync(); }); }
    action.addEventListener("change", syncFields);
    if (statusSel) { statusSel.addEventListener("change", syncFields); }
    form.querySelector("[data-bulk-clear]").addEventListener("click", function () {
      items.forEach(function (c) { c.checked = false; }); sync(); if (all) { all.focus(); }
    });
    // Runs before the shared confirmation dialog (capture phase): nothing selected / no action -> say so, no dialog.
    form.addEventListener("submit", function (e) {
      var n = selected().length, problem = "";
      if (!n) { problem = "Select at least one ticket first."; }
      else if (!action.value) { problem = "Choose an action first."; }
      if (problem) {
        e.preventDefault(); e.stopImmediatePropagation();
        var msg = form.querySelector(".tv-bulk-problem") || document.createElement("p");
        msg.className = "tv-bulk-problem text-danger small mb-0"; msg.setAttribute("role", "alert"); msg.textContent = problem;
        form.appendChild(msg);
        (n ? action : (all || items[0])).focus();
        return;
      }
      var old = form.querySelector(".tv-bulk-problem"); if (old) { old.remove(); }
      var what = action.options[action.selectedIndex].text.toLowerCase();
      var target = form.querySelector("[data-bulk-for='" + action.value + "'] select");
      var to = target ? " to “" + target.options[target.selectedIndex].text.trim() + "”" : "";
      form.setAttribute("data-confirm", what.charAt(0).toUpperCase() + what.slice(1) + to + " for " + n + " ticket" + (n === 1 ? "" : "s") +
        "? Each ticket is checked on its own; any that cannot be changed are skipped and listed.");
    }, true);
    syncFields(); sync();
  });
})();


// ---- Copy reference / link on record pages (UI/UX audit L8, Dec 2026). Markup: templates/components/copy_ref.html
(function () {
  "use strict";
  function fallbackCopy(text) {  // plain-http intranet addresses have no navigator.clipboard
    var ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
    return ok ? Promise.resolve() : Promise.reject(new Error("copy failed"));
  }
  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
    }
    return fallbackCopy(text);
  }
  document.addEventListener("click", function (e) {
    var item = e.target.closest && e.target.closest("[data-copy-text], [data-copy-link]");
    if (!item) { return; }
    var box = item.closest(".tv-copy-ref");
    var isLink = item.hasAttribute("data-copy-link");
    var text = isLink ? window.location.origin + window.location.pathname : item.getAttribute("data-copy-text");
    var what = isLink ? "Link to " + item.getAttribute("data-copy-label") : text;
    var status = box && box.querySelector("[data-copy-status]");
    var icon = box && box.querySelector("[data-copy-icon]");
    copy(text).then(function () {
      if (status) { status.textContent = what + " copied."; }
      if (icon) { icon.className = "icon-check"; }
      setTimeout(function () { if (icon) { icon.className = "icon-copy"; } if (status) { status.textContent = ""; } }, 2000);
    }, function () {
      if (status) { status.textContent = "Could not copy. Select the text and press Ctrl+C."; }
    });
    var btn = box && box.querySelector(".tv-copy-btn");
    if (btn) { btn.focus(); }
  });
})();

// ---- Dropdown menus (visual refinement phase 2, Dec 2026)
// 1. Menus inside scrolling containers (tables, sticky tables, dialog bodies) use Popper's "fixed" strategy, so a row menu
//    near the bottom of a table is never clipped or hidden behind the container's scrollbar.
// 2. Every Popper menu fades out (120 ms) instead of vanishing: the hide is held back once, the menu plays .tv-menu-closing,
//    then Bootstrap finishes the hide (keyboard focus, aria-expanded and outside-click handling stay Bootstrap's).
//    The account menu has its own CSS transition; reduced motion skips the fade.
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".table-responsive [data-bs-toggle='dropdown'], .tv-table-sticky [data-bs-toggle='dropdown'], .modal-body [data-bs-toggle='dropdown'], [data-menu-fixed] [data-bs-toggle='dropdown']").forEach(function (t) {
      if (!t.hasAttribute("data-bs-popper-config") && t.getAttribute("data-bs-display") !== "static") {
        t.setAttribute("data-bs-popper-config", '{"strategy":"fixed"}');
      }
    });
  });
  function menuOf(toggle) {
    var box = toggle.closest(".dropdown, .btn-group, .dropup, .dropstart, .dropend, .dropup-center, .dropdown-center");
    return box ? box.querySelector(".dropdown-menu") : null;
  }
  document.addEventListener("hide.bs.dropdown", function (e) {
    if (reduce || !window.bootstrap) { return; }
    var toggle = e.target, menu = menuOf(toggle);
    if (!menu || menu.classList.contains("tv-user-menu") || !menu.classList.contains("show")) { return; }
    if (menu.getAttribute("data-tv-closing") === "done") { menu.removeAttribute("data-tv-closing"); return; }
    e.preventDefault();
    if (menu.getAttribute("data-tv-closing") === "run") { return; }
    menu.setAttribute("data-tv-closing", "run");
    menu.classList.add("tv-menu-closing");
    window.setTimeout(function () {
      menu.classList.remove("tv-menu-closing");
      menu.setAttribute("data-tv-closing", "done");
      var inst = bootstrap.Dropdown.getInstance(toggle);
      if (inst) { inst.hide(); }
      menu.removeAttribute("data-tv-closing");
    }, 120);
  });
})();

