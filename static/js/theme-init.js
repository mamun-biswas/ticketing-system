// Runs in <head> before first paint: applies the saved theme and sidebar state (no flash).
(function () {
  var root = document.documentElement;
  try {
    var saved = localStorage.getItem("tv-theme");
    var theme = saved || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    root.setAttribute("data-bs-theme", theme);
    if (localStorage.getItem("tv-sidebar") === "collapsed") { root.classList.add("tv-sidebar-collapsed"); }
  } catch (e) {
    root.setAttribute("data-bs-theme", "light");
  }
})();
