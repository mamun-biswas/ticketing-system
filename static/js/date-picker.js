// Calendar for date fields (UI polish phase 1, Dec 2026) - a small progressive enhancement, no library.
//
// The native <input type="date"> / "datetime-local" stays: it keeps its typing, validation, min/max and screen-reader
// support. Only the browser's own calendar button is replaced by ours, which opens a calendar in the application's design
// (light and dark). Used with a mouse or trackpad in browsers whose own button can be hidden (Chrome, Edge, Safari);
// phones, tablets and Firefox keep the system's picker. Opt out: input[data-native].
// Keyboard (ARIA date-picker dialog pattern): arrows move by day/week, PageUp/PageDown by month (with Shift by year),
// Home/End to the start/end of the week, Enter or Space chooses, Esc closes and returns to the button.
(function () {
  "use strict";
  var MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  var DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];  // the week starts on Sunday (Bangladesh)
  var uid = 0;

  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function iso(d) { return String(d.getFullYear()).padStart(4, "0") + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function parse(text) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(text || "");
    return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null;
  }
  function addMonths(d, n) {  // 31 January + 1 month = 28/29 February
    var last = new Date(d.getFullYear(), d.getMonth() + n + 1, 0).getDate();
    return new Date(d.getFullYear(), d.getMonth() + n, Math.min(d.getDate(), last));
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined) { e.textContent = text; }
    return e;
  }
  function button(cls, label, icon) {
    var b = el("button", cls);
    b.type = "button";
    b.setAttribute("aria-label", label);
    var i = el("i", icon);
    i.setAttribute("aria-hidden", "true");
    b.appendChild(i);
    return b;
  }

  function enhance(input) {
    if (input.dataset.tvDate || input.hasAttribute("data-native") || input.readOnly) { return; }
    input.dataset.tvDate = "1";
    var withTime = input.type === "datetime-local", id = "tvdate" + (++uid);
    var labelEl = input.id ? document.querySelector('label[for="' + input.id + '"]') : null;
    var name = labelEl ? labelEl.textContent.replace("*", "").replace("(required)", "").trim() : (input.getAttribute("aria-label") || "date");
    var wrap = el("div", "tv-date");
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    var btn = button("tv-date-btn", "Open calendar: " + name, "icon-calendar");
    btn.setAttribute("aria-haspopup", "dialog");
    btn.setAttribute("aria-expanded", "false");
    wrap.appendChild(btn);

    var pop = null, title, grid, cursor;

    function min() { return parse(input.min); }
    function max() { return parse(input.max); }
    function allowed(d) { return !(min() && d < min()) && !(max() && d > max()); }

    function setValue(d) {
      var value = "";
      if (d) {
        var now = new Date();
        value = iso(d) + (withTime ? "T" + (input.value.slice(11, 16) || pad(now.getHours()) + ":" + pad(now.getMinutes())) : "");
      }
      if (input.value !== value) {
        input.value = value;
        input.dispatchEvent(new Event("input", {bubbles: true}));
        input.dispatchEvent(new Event("change", {bubbles: true}));
      }
      close(true);
    }

    function draw(focus) {
      title.textContent = MONTHS[cursor.getMonth()] + " " + cursor.getFullYear();
      grid.textContent = "";
      var head = el("div", "tv-date-row");
      head.setAttribute("role", "row");
      DAYS.forEach(function (day) {
        var h = el("span", "tv-date-dow", day.slice(0, 2));
        h.setAttribute("role", "columnheader");
        h.setAttribute("aria-label", day);
        head.appendChild(h);
      });
      grid.appendChild(head);
      var selected = iso(parse(input.value) || new Date(NaN)), today = iso(new Date());
      var day = new Date(cursor.getFullYear(), cursor.getMonth(), 1);
      day.setDate(1 - day.getDay());
      var active = null;
      for (var w = 0; w < 6; w++) {
        var row = el("div", "tv-date-row");
        row.setAttribute("role", "row");
        for (var c = 0; c < 7; c++) {
          var key = iso(day), cell = el("button", "tv-date-day", day.getDate());
          cell.type = "button";
          cell.dataset.date = key;
          cell.setAttribute("role", "gridcell");
          cell.setAttribute("aria-label", DAYS[c] + " " + day.getDate() + " " + MONTHS[day.getMonth()] + " " + day.getFullYear());
          cell.setAttribute("aria-selected", key === selected ? "true" : "false");
          if (day.getMonth() !== cursor.getMonth()) { cell.classList.add("is-outside"); }
          if (key === today) { cell.classList.add("is-today"); cell.setAttribute("aria-current", "date"); }
          if (!allowed(day)) { cell.setAttribute("aria-disabled", "true"); }
          cell.tabIndex = -1;
          if (key === iso(cursor)) { cell.tabIndex = 0; active = cell; }
          row.appendChild(cell);
          day.setDate(day.getDate() + 1);
        }
        grid.appendChild(row);
      }
      if (focus && active) { active.focus(); }
    }

    function move(d) {
      if (min() && d < min()) { d = min(); }
      if (max() && d > max()) { d = max(); }
      cursor = d;
      draw(true);
    }

    function build() {
      pop = el("div", "tv-date-pop");
      pop.id = id;
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-modal", "true");
      pop.setAttribute("aria-label", "Choose date: " + name);
      var bar = el("div", "tv-date-head");
      title = el("div", "tv-date-title");
      title.id = id + "_title";
      title.setAttribute("aria-live", "polite");
      var prev = button("tv-date-nav", "Previous month", "icon-chevron-left"), next = button("tv-date-nav", "Next month", "icon-chevron-right");
      prev.addEventListener("click", function () { cursor = addMonths(cursor, -1); draw(false); });
      next.addEventListener("click", function () { cursor = addMonths(cursor, 1); draw(false); });
      bar.appendChild(title); bar.appendChild(prev); bar.appendChild(next);
      grid = el("div", "tv-date-grid");
      grid.setAttribute("role", "grid");
      grid.setAttribute("aria-labelledby", title.id);
      var foot = el("div", "tv-date-foot");
      var clear = el("button", "btn btn-sm btn-ghost", "Clear"), now = el("button", "btn btn-sm btn-ghost", "Today");
      clear.type = now.type = "button";
      clear.addEventListener("click", function () { setValue(null); });
      now.addEventListener("click", function () { var d = new Date(); setValue(new Date(d.getFullYear(), d.getMonth(), d.getDate())); });
      if (!input.required) { foot.appendChild(clear); }
      if (allowed(parse(iso(new Date())))) { now.classList.add("ms-auto"); foot.appendChild(now); }
      pop.appendChild(bar); pop.appendChild(grid); pop.appendChild(foot);
      grid.addEventListener("click", function (e) {
        var cell = e.target.closest(".tv-date-day");
        if (cell && cell.getAttribute("aria-disabled") !== "true") { setValue(parse(cell.dataset.date)); }
      });
      grid.addEventListener("keydown", function (e) {
        var d = new Date(cursor), k = e.key;
        if (k === "ArrowLeft") { d.setDate(d.getDate() - 1); }
        else if (k === "ArrowRight") { d.setDate(d.getDate() + 1); }
        else if (k === "ArrowUp") { d.setDate(d.getDate() - 7); }
        else if (k === "ArrowDown") { d.setDate(d.getDate() + 7); }
        else if (k === "Home") { d.setDate(d.getDate() - d.getDay()); }
        else if (k === "End") { d.setDate(d.getDate() + 6 - d.getDay()); }
        else if (k === "PageUp") { d = addMonths(d, e.shiftKey ? -12 : -1); }
        else if (k === "PageDown") { d = addMonths(d, e.shiftKey ? 12 : 1); }
        else { return; }
        e.preventDefault();
        move(d);
      });
      pop.addEventListener("keydown", function (e) {
        e.stopPropagation();  // Bootstrap would move the focus of a surrounding filter panel or close it
        if (e.key === "Escape") { e.preventDefault(); close(true); return; }
        if (e.key !== "Tab") { return; }
        var stops = Array.prototype.filter.call(pop.querySelectorAll("button"), function (b) { return b.tabIndex === 0; });
        var first = stops[0], last = stops[stops.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      });
      // inside a dialog or filter panel the calendar must be part of it (focus trap, "click outside" closes the panel)
      (input.closest(".modal, .dropdown-menu") || document.body).appendChild(pop);
    }

    function place() {
      var r = wrap.getBoundingClientRect(), h = pop.offsetHeight, w = pop.offsetWidth;
      var up = window.innerHeight - r.bottom < h + 12 && r.top > h + 12;
      var top = Math.max(8, up ? r.top - h - 6 : Math.min(r.bottom + 6, window.innerHeight - h - 8));
      var left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
      // a panel moved with a CSS transform is the origin of its fixed children: measure where (0, 0) is
      pop.style.setProperty("--tv-date-top", "0px");
      pop.style.setProperty("--tv-date-left", "0px");
      var zero = pop.getBoundingClientRect();
      pop.style.setProperty("--tv-date-top", (top - zero.top) + "px");
      pop.style.setProperty("--tv-date-left", (left - zero.left) + "px");
    }
    function outside(e) { if (!pop.contains(e.target) && !btn.contains(e.target)) { close(false); } }
    function open() {
      var d = parse(input.value) || new Date();
      cursor = new Date(d.getFullYear(), d.getMonth(), d.getDate());
      if (min() && cursor < min()) { cursor = min(); }
      if (max() && cursor > max()) { cursor = max(); }
      build();
      draw(false);
      place();
      draw(true);
      btn.setAttribute("aria-expanded", "true");
      document.addEventListener("mousedown", outside);
      window.addEventListener("scroll", place, true);
      window.addEventListener("resize", place);
    }
    function close(back) {
      if (!pop) { return; }
      pop.remove();
      pop = null;
      btn.setAttribute("aria-expanded", "false");
      document.removeEventListener("mousedown", outside);
      window.removeEventListener("scroll", place, true);
      window.removeEventListener("resize", place);
      if (back) { btn.focus(); }
    }

    btn.addEventListener("click", function () { if (pop) { close(true); } else if (!input.disabled) { open(); } });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var canHide = window.CSS && CSS.supports && CSS.supports("selector(::-webkit-calendar-picker-indicator)");
    if (!canHide || window.matchMedia("(pointer: coarse)").matches) { return; }
    document.querySelectorAll('input.form-control[type="date"], input.form-control[type="datetime-local"]').forEach(enhance);
  });
})();
