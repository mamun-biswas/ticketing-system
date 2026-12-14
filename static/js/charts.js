// Renders Chart.js charts from JSON data blocks (Django's json_script).
// Markup: <canvas data-chart="<id of a json_script block>">.
// JSON: {type, labels, datasets:[{label, data, colors?}], percent?, stacked?}  (colors = one colour per bar/slice)
// Visual refinement phase 4: text, grid and tooltip colours come from the theme tokens (--tv-*), legends use round markers,
// horizontal labels are thinned instead of rotated, and charts are drawn again when the theme changes (tv:themechange).
(function () {
  var PALETTE = ["#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#64748b", "#ec4899"];
  var charts = [];
  function cssVar(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    return (v && v.trim()) || fallback;
  }
  function render(canvas) {
    var source = document.getElementById(canvas.getAttribute("data-chart"));
    if (!source || typeof Chart === "undefined") { return; }
    var spec;
    try { spec = JSON.parse(source.textContent); } catch (e) { return; }
    var text = cssVar("--tv-text-2", "#475569");
    var strong = cssVar("--tv-text", "#111827");
    var grid = cssVar("--tv-border-subtle", "#eef2f6");
    var surface = cssVar("--tv-surface", "#fff");
    var border = cssVar("--tv-border", "#e5e7eb");
    var round = spec.type === "doughnut";
    var line = spec.type === "line";
    var datasets = (spec.datasets || []).map(function (ds, i) {
      var color = ds.colors || (round ? PALETTE : PALETTE[i % PALETTE.length]);
      return {
        label: ds.label, data: ds.data, backgroundColor: color, borderColor: round ? surface : color,
        borderWidth: round ? 2 : (line ? 2 : 0), borderRadius: spec.type === "bar" ? 4 : 0, borderSkipped: false,
        tension: 0.3, pointRadius: line ? 2 : 0, pointHoverRadius: line ? 4 : 0, fill: false, spanGaps: true,
        maxBarThickness: 14, categoryPercentage: .7, barPercentage: .9
      };
    });
    var scales = round ? {} : {
      x: { stacked: !!spec.stacked, border: { display: false }, grid: { display: false },
           ticks: { color: text, maxRotation: 0, autoSkip: true, autoSkipPadding: 16 } },
      y: { stacked: !!spec.stacked, beginAtZero: true, max: spec.percent ? 100 : undefined, border: { display: false },
           grid: { color: grid, drawTicks: false }, ticks: { color: text, precision: 0, padding: 8, maxTicksLimit: 6,
           callback: function (v) { return spec.percent ? v + "%" : v; } } }
    };
    var font = getComputedStyle(document.body).fontFamily;
    var chart = new Chart(canvas, {
      type: spec.type || "bar",
      data: { labels: spec.labels || [], datasets: datasets },
      options: {
        responsive: true, maintainAspectRatio: false, animation: { duration: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 300 },
        font: { family: font, size: 12 },
        interaction: { mode: round ? "nearest" : "index", intersect: round },
        plugins: {
          legend: { display: datasets.length > 1 || round, position: round ? "right" : "top", align: round ? "center" : "end",
                    labels: { color: text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 16, font: { family: font, size: 12 } } },
          tooltip: { backgroundColor: surface, titleColor: strong, bodyColor: text, borderColor: border, borderWidth: 1, padding: 10, cornerRadius: 8,
                     usePointStyle: true, boxPadding: 4, titleFont: { family: font, weight: "600", size: 12 }, bodyFont: { family: font, size: 12 },
                     callbacks: spec.percent ? { label: function (c) { return " " + c.dataset.label + ": " + c.formattedValue + "%"; } } : {} }
        },
        scales: scales
      }
    });
    charts.push(chart);
  }
  function renderAll() {
    charts.forEach(function (c) { c.destroy(); });
    charts = [];
    document.querySelectorAll("canvas[data-chart]").forEach(render);
  }
  document.addEventListener("DOMContentLoaded", renderAll);
  document.addEventListener("tv:themechange", renderAll);
})();
