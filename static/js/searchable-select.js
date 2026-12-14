// Searchable select (visual refinement phase 2, Dec 2026) - a small progressive enhancement, no library.
//
// Which selects: the lists that grow with the organisation - people (requester, assignee, owner), vendor, department,
// category, subcategory - always; any other single-choice select.form-select with 12 or more options; and any
// select[data-searchable]. Short fixed lists (status, priority, severity, rows per page) stay native, and
// select[data-native] / [data-autosubmit] / [multiple] are never enhanced.
// How: the real <select> stays in the form (hidden) and keeps its name, value, validation, unsaved-changes snapshot and
// the scripts that listen to it (category -> subcategory, data-show-for). A text input with role="combobox" and a
// listbox (ARIA 1.2 pattern, aria-activedescendant) is shown instead: type to filter, arrows to move, Enter to choose,
// Esc to close, optgroups become labelled groups, hidden/disabled options are left out, "No matches" when nothing fits.
// Without JavaScript the native select is used.
// Search mode (select[data-search-url], audit QUERY-004, Dec 2026): the page holds only a few options; typing 2+
// characters asks the server (GET url?q=..., JSON {results: [{id, text}], more}) and the matches replace the select's
// options (the empty choice and the current choice are kept). The server's matches are not filtered again here.
(function () {
  "use strict";
  var MIN_OPTIONS = 12, uid = 0;
  var ALWAYS = /^(requester|assignee|owner|vendor|department|category|subcategory)$/;

  function norm(text) { return (text || "").toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, ""); }

  function enhance(select) {
    if (select.dataset.tvSs || select.multiple || select.hasAttribute("data-native") || select.hasAttribute("data-autosubmit")) { return; }
    var base = (select.name || "").replace(/^.*-/, "");  // form prefixes ("bulk-assignee") count as the field name
    if (!select.hasAttribute("data-searchable") && !ALWAYS.test(base) && select.options.length < MIN_OPTIONS) { return; }
    select.dataset.tvSs = "1";
    var id = select.id || ("tvss" + (++uid));
    if (!select.id) { select.id = id; }
    var wrap = document.createElement("div");
    wrap.className = "tv-ss";
    select.parentNode.insertBefore(wrap, select);
    wrap.appendChild(select);
    select.classList.add("tv-ss-native");
    select.setAttribute("tabindex", "-1");
    select.setAttribute("aria-hidden", "true");

    var input = document.createElement("input");
    input.type = "text";
    input.id = id + "_ss";
    input.className = select.className.replace("tv-ss-native", "").trim() + " tv-ss-input";
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", id + "_ss_list");
    input.setAttribute("autocomplete", "off");
    input.setAttribute("spellcheck", "false");
    ["aria-describedby", "aria-invalid", "aria-label", "aria-labelledby"].forEach(function (a) {
      if (select.hasAttribute(a)) { input.setAttribute(a, select.getAttribute(a)); }
    });
    if (select.required) { input.setAttribute("aria-required", "true"); }
    wrap.insertBefore(input, select);
    document.querySelectorAll('label[for="' + id + '"]').forEach(function (l) { l.setAttribute("for", input.id); });

    var list = document.createElement("div");
    list.id = id + "_ss_list";
    list.className = "tv-ss-list";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    var labelEl = document.querySelector('label[for="' + input.id + '"]');
    if (labelEl) { list.setAttribute("aria-label", labelEl.textContent.replace("*", "").trim()); }
    wrap.appendChild(list);
    var status = document.createElement("span");
    status.className = "visually-hidden";
    status.setAttribute("aria-live", "polite");
    wrap.appendChild(status);

    var items = [], active = -1, typed = false;
    var searchUrl = select.getAttribute("data-search-url"), note = "", seq = 0, timer = null;
    if (searchUrl) { note = "Type to search"; }

    function replaceOptions(results) {
      var keep = Array.prototype.filter.call(select.options, function (o) { return !o.value || o.selected; });
      var keepValues = keep.map(function (o) { return o.value; });
      select.textContent = "";
      keep.forEach(function (o) { select.appendChild(o); });
      results.forEach(function (r) {
        if (keepValues.indexOf(String(r.id)) !== -1) { return; }
        var o = document.createElement("option");
        o.value = r.id; o.textContent = r.text;
        select.appendChild(o);
      });
    }
    function search() {
      var term = input.value.trim(), mine = ++seq;
      if (term.length < 2) { note = "Type at least 2 characters to search"; build(); return; }
      note = "Searching…"; build();
      fetch(searchUrl + (searchUrl.indexOf("?") === -1 ? "?" : "&") + "q=" + encodeURIComponent(term),
            {credentials: "same-origin", headers: {"Accept": "application/json"}})
        .then(function (res) { if (!res.ok) { throw new Error(res.status); } return res.json(); })
        .then(function (data) {
          if (mine !== seq) { return; }  // an older answer arriving late
          replaceOptions(data.results || []);
          note = data.more ? "More people match - keep typing to narrow the list" : ((data.results || []).length ? "" : "No matches");
          build();
        })
        .catch(function () { if (mine === seq) { note = "Search failed - try again"; build(); } });
    }

    function current() { var o = select.options[select.selectedIndex]; return o ? o.textContent.trim() : ""; }
    function showValue() { input.value = current(); input.disabled = select.disabled; }

    function build() {
      var term = typed && !searchUrl ? norm(input.value.trim()) : "";
      list.textContent = "";
      items = [];
      var groupBox = null, lastGroup = null;
      Array.prototype.forEach.call(select.options, function (opt, index) {
        if (opt.hidden || (opt.disabled && opt.value)) { return; }
        var text = opt.textContent.trim();
        var grp = opt.parentNode.tagName === "OPTGROUP" ? opt.parentNode : null;
        if (term && norm(text).indexOf(term) === -1 && !(grp && norm(grp.label).indexOf(term) !== -1)) { return; }
        var parent = list;
        if (grp) {
          if (grp !== lastGroup) {
            groupBox = document.createElement("div");
            groupBox.setAttribute("role", "group");
            var head = document.createElement("div");
            head.className = "tv-ss-group";
            head.id = list.id + "_g" + items.length;
            head.textContent = grp.label;
            groupBox.setAttribute("aria-labelledby", head.id);
            groupBox.appendChild(head);
            list.appendChild(groupBox);
            lastGroup = grp;
          }
          parent = groupBox;
        } else { lastGroup = null; }
        var el = document.createElement("div");
        el.className = "tv-ss-option" + (index === select.selectedIndex ? " is-selected" : "") + (opt.value ? "" : " is-empty");
        el.id = list.id + "_o" + items.length;
        el.setAttribute("role", "option");
        el.setAttribute("aria-selected", index === select.selectedIndex ? "true" : "false");
        el.textContent = text;
        el.dataset.index = index;
        parent.appendChild(el);
        items.push(el);
      });
      if (searchUrl && note) {
        var hint = document.createElement("div");
        hint.className = "tv-ss-none";
        hint.textContent = note;
        list.appendChild(hint);
      } else if (!items.length) {
        var none = document.createElement("div");
        none.className = "tv-ss-none";
        none.textContent = "No matches";
        list.appendChild(none);
      }
      status.textContent = (searchUrl && note ? note + ". " : "") + items.length + (items.length === 1 ? " option" : " options");
      var sel = items.findIndex(function (el) { return el.classList.contains("is-selected"); });
      setActive(typed ? (items.length ? 0 : -1) : sel);
    }
    function setActive(i) {
      if (active > -1 && items[active]) { items[active].classList.remove("is-active"); }
      active = i;
      if (i > -1 && items[i]) {
        items[i].classList.add("is-active");
        input.setAttribute("aria-activedescendant", items[i].id);
        items[i].scrollIntoView({block: "nearest"});
      } else { input.removeAttribute("aria-activedescendant"); }
    }
    function place() {
      var r = input.getBoundingClientRect(), below = window.innerHeight - r.bottom, max = 280;
      list.style.setProperty("--tv-ss-left", Math.max(8, Math.min(r.left, window.innerWidth - Math.max(r.width, 220) - 8)) + "px");
      list.style.setProperty("--tv-ss-width", Math.max(r.width, 220) + "px");
      var up = below < Math.min(max, 200) && r.top > below;
      list.classList.toggle("is-up", up);
      list.style.setProperty("--tv-ss-top", (up ? r.top - 4 : r.bottom + 4) + "px");
      list.style.setProperty("--tv-ss-max", Math.min(max, (up ? r.top : below) - 16) + "px");
    }
    function open() {
      if (!list.hidden || select.disabled) { return; }
      typed = false;
      if (searchUrl) { note = "Type to search"; }
      build();
      place();
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      wrap.classList.add("is-open");
      window.addEventListener("scroll", place, true);
      window.addEventListener("resize", place);
    }
    function close(restore) {
      if (list.hidden) { return; }
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
      wrap.classList.remove("is-open");
      window.removeEventListener("scroll", place, true);
      window.removeEventListener("resize", place);
      if (restore !== false) { showValue(); }
    }
    function choose(el) {
      var index = +el.dataset.index;
      if (select.selectedIndex !== index) {
        select.selectedIndex = index;
        select.dispatchEvent(new Event("input", {bubbles: true}));
        select.dispatchEvent(new Event("change", {bubbles: true}));
      }
      close();
    }

    input.addEventListener("focus", function () { input.select(); });
    input.addEventListener("click", function () { if (list.hidden) { open(); input.select(); } });
    input.addEventListener("input", function () {
      if (list.hidden) { open(); }
      typed = true;
      if (searchUrl) { clearTimeout(timer); timer = setTimeout(search, 250); return; }
      build();
    });
    input.addEventListener("keydown", function (e) {
      var k = e.key;
      if (k === "ArrowDown" || k === "ArrowUp") {
        e.preventDefault();
        if (list.hidden) { open(); return; }
        if (!items.length) { return; }
        var next = active + (k === "ArrowDown" ? 1 : -1);
        setActive(Math.max(0, Math.min(items.length - 1, next)));
      } else if (k === "PageDown" || k === "PageUp") {
        if (list.hidden || !items.length) { return; }
        e.preventDefault();
        setActive(Math.max(0, Math.min(items.length - 1, active + (k === "PageDown" ? 8 : -8))));
      } else if (k === "Enter") {
        if (!list.hidden) { e.preventDefault(); if (active > -1) { choose(items[active]); } }
      } else if (k === "Escape") {
        if (!list.hidden) { e.preventDefault(); e.stopPropagation(); close(); input.select(); }
      } else if (k === "Tab") {
        close();
      }
    });
    input.addEventListener("blur", function () { close(); });
    list.addEventListener("mousedown", function (e) { e.preventDefault(); });   // keep focus in the input
    list.addEventListener("click", function (e) {
      var el = e.target.closest(".tv-ss-option");
      if (el) { choose(el); }
    });
    // keep in step when scripts or the error summary use the real select
    select.addEventListener("change", showValue);
    select.addEventListener("tv-select-sync", showValue);
    select.addEventListener("focus", function () { input.focus(); });
    if (select.form) { select.form.addEventListener("reset", function () { setTimeout(showValue, 0); }); }
    // (not while someone is typing in the open list: search results replace the options then)
    new MutationObserver(function () { if (list.hidden || !typed) { showValue(); } }).observe(select, {attributes: true, attributeFilter: ["disabled"], childList: true, subtree: true, characterData: true});
    showValue();
  }

  window.tvSearchableSelect = enhance;
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("select.form-select").forEach(enhance);
  });
})();
