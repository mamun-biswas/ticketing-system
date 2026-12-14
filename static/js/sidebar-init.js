// Runs right after the sidebar markup (layout/base.html), before the page content is drawn.
// Every menu click loads a new page with a new sidebar, which would start scrolled to the top. This script
// (1) applies the folded groups saved by app.js, so the heights are final, (2) restores the sidebar's scroll position
// from the previous page in this tab (sessionStorage), and (3) keeps the current page's entry in view, e.g. on a new
// tab or after jumping to a page through search or the command palette.
(function () {
  "use strict";
  var body = document.querySelector("#tvSidebar .tv-sidebar-body");
  if (!body) { return; }
  var KEY = "tv-sidebar-scroll";

  try {
    var openGroups = JSON.parse(localStorage.getItem("tv-nav-groups") || "{}");
    body.querySelectorAll("[data-nav-group]").forEach(function (g) {
      if (openGroups[g.getAttribute("data-nav-group")] === false && !g.hasAttribute("data-has-active")) {
        g.classList.add("is-collapsed");
        var btn = g.querySelector(".tv-nav-group-toggle");
        if (btn) { btn.setAttribute("aria-expanded", "false"); }
      }
    });
  } catch (e) { /* storage blocked or bad value: groups stay open */ }

  var saved = null;
  try { saved = sessionStorage.getItem(KEY); } catch (e) { saved = null; }
  if (saved !== null && saved !== "" && !isNaN(Number(saved))) { body.scrollTop = Number(saved); }

  var active = body.querySelector(".tv-nav-link.active");
  if (active) {
    var a = active.getBoundingClientRect(), b = body.getBoundingClientRect();
    if (b.height > 0 && (a.top < b.top || a.bottom > b.bottom)) {
      body.scrollTop += (a.top - b.top) - (b.height - a.height) / 2;  // centre it
    }
  }

  function save() {
    try { sessionStorage.setItem(KEY, String(Math.round(body.scrollTop))); } catch (e) { /* not kept */ }
  }
  body.addEventListener("click", function (e) { if (e.target.closest && e.target.closest("a[href]")) { save(); } });
  window.addEventListener("pagehide", save);
})();
