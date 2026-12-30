// Category -> sub-category filtering of the ticket form lives in static/js/app.js (shared with list and report filters).

// Assignment panel: choosing a vendor user selects that user's vendor (the server does the same and refuses a
// different vendor). Choosing organisation staff leaves the vendor as it is.
(function () {
  document.addEventListener("DOMContentLoaded", function () {
    var who = document.querySelector("[data-assignee-select]");
    var vendor = document.querySelector("[data-vendor-select]");
    if (!who || !vendor) { return; }
    who.addEventListener("change", function () {
      var opt = who.selectedOptions[0];
      var id = opt && opt.getAttribute("data-vendor");
      if (id) { vendor.value = id; vendor.dispatchEvent(new Event("tv-select-sync")); }  // show it in the select menu
    });
  });
})();

// Attachment picking (paste/drop/list) and the preview dialog are shared with the knowledge base: static/js/attachments.js.
