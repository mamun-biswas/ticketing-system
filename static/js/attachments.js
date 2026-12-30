// Shared by ticket, knowledge-article and vendor-document pages (moved from static/js/tickets.js, Dec 2026).

// Attachments ([data-attach] file inputs on the new-ticket form, the comment box and the article form): files can be picked, dropped
// or PASTED (Ctrl+V of a screenshot). Each pick adds to the list instead of replacing it; every file can be removed
// again. Pasted images get a name like "screenshot-20261201-101530.png". The browser checks size and count for quick
// feedback; the server validates every file again (type, content, size).
// Single-file mode (an input without `multiple`, e.g. the vendor-document form): a new pick, drop or paste REPLACES
// the chosen file instead of adding to the list.
(function () {
  "use strict";
  var IMAGE = /^image\/(png|jpeg)$/;
  function stamp() {
    var d = new Date(), p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) + "-" + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds());
  }
  function size(bytes) {
    return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }
  function canSet() { try { return typeof DataTransfer !== "undefined" && !!new DataTransfer().items; } catch (e) { return false; } }

  function setup(input) {
    var form = input.form, scope = input.closest("[data-composer]") || form;
    var list = scope.querySelector("[data-attach-list]"), err = scope.querySelector("[data-attach-error]");
    var zone = input.closest("[data-dropzone]");
    var maxBytes = +input.getAttribute("data-max-bytes") || 0, maxFiles = +input.getAttribute("data-max-files") || 0;
    var files = [], urls = [], single = !input.multiple;
    if (!list || !canSet()) { return; }   // old browser: the plain file input keeps working

    function sync() {
      var dt = new DataTransfer();
      files.forEach(function (f) { dt.items.add(f); });
      input.files = dt.files;
      if (zone) { zone.classList.toggle("has-file", files.length > 0); }
      render();
    }
    function render() {
      urls.forEach(function (u) { URL.revokeObjectURL(u); }); urls = [];
      list.textContent = "";
      var problems = [];
      files.forEach(function (f, i) {
        var li = document.createElement("li"), tooBig = maxBytes && f.size > maxBytes;
        li.className = "tv-attach-item" + (tooBig ? " is-invalid" : "");
        if (IMAGE.test(f.type)) {
          var img = document.createElement("img"), u = URL.createObjectURL(f); urls.push(u);
          img.src = u; img.alt = ""; img.className = "tv-attach-thumb"; li.appendChild(img);
        } else {
          var ic = document.createElement("span"); ic.className = "tv-attach-icon"; ic.setAttribute("aria-hidden", "true");
          ic.innerHTML = '<i class="icon-file-text"></i>'; li.appendChild(ic);
        }
        var meta = document.createElement("span"); meta.className = "tv-attach-meta";
        var name = document.createElement("b"); name.textContent = f.name; name.title = f.name;
        var info = document.createElement("span"); info.textContent = size(f.size) + (tooBig ? " - too large" : "");
        meta.appendChild(name); meta.appendChild(info); li.appendChild(meta);
        var rm = document.createElement("button"); rm.type = "button"; rm.className = "tv-attach-remove";
        rm.setAttribute("aria-label", "Remove " + f.name); rm.innerHTML = '<i class="icon-x" aria-hidden="true"></i>';
        rm.addEventListener("click", function () { files.splice(i, 1); sync(); input.focus(); });
        li.appendChild(rm); list.appendChild(li);
        if (tooBig) { problems.push(f.name + " is larger than " + size(maxBytes) + "."); }
      });
      if (maxFiles && files.length > maxFiles) { problems.push("Attach at most " + maxFiles + " files at a time."); }
      list.hidden = files.length === 0;
      if (err) { err.textContent = problems.join(" "); err.hidden = problems.length === 0; }
      input.setCustomValidity(problems.length ? problems.join(" ") : "");
    }
    function add(newFiles) {
      if (single) {
        if (newFiles.length) { files = [newFiles[newFiles.length - 1]]; }
        sync();
        return;
      }
      Array.prototype.forEach.call(newFiles, function (f) {
        var dup = files.some(function (g) { return g.name === f.name && g.size === f.size && g.lastModified === f.lastModified; });
        if (!dup) { files.push(f); }
      });
      sync();
    }
    input.addEventListener("change", function () {
      // the browser replaced input.files with the new pick/drop: add those to the list we already have
      var picked = Array.prototype.slice.call(input.files);
      var known = files.length && picked.length === files.length && picked.every(function (f, i) { return f === files[i]; });
      if (!known) { add(picked); }
    });
    // Paste: only image files from the clipboard; text pasted into a text box stays a normal text paste.
    document.addEventListener("paste", function (e) {
      if (!document.body.contains(input) || input.disabled) { return; }
      var t = e.target, inForm = scope.contains(t) || t === document.body || !t.closest || !t.closest("form");
      if (!inForm) { return; }
      var cd = e.clipboardData; if (!cd) { return; }
      var isText = t && (t.tagName === "TEXTAREA" || (t.tagName === "INPUT" && t.type !== "file") || t.isContentEditable);
      if (isText && cd.types && Array.prototype.indexOf.call(cd.types, "text/plain") !== -1) { return; }
      var images = [];
      Array.prototype.forEach.call(cd.items || [], function (item) {
        if (item.kind === "file" && IMAGE.test(item.type)) {
          var blob = item.getAsFile(); if (!blob) { return; }
          var ext = item.type === "image/png" ? "png" : "jpg";
          var n = images.length ? "-" + (images.length + 1) : "";
          images.push(new File([blob], "screenshot-" + stamp() + n + "." + ext, { type: item.type, lastModified: Date.now() }));
        }
      });
      if (!images.length) { return; }
      e.preventDefault();
      add(images);
      (zone || scope).classList.add("is-pasting");
      setTimeout(function () { (zone || scope).classList.remove("is-pasting"); }, 600);
    });
    if (form) { form.addEventListener("reset", function () { files = []; sync(); }); }
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("input[type=file][data-attach]").forEach(setup);
  });
})();

// Attachment preview ([data-preview] links on every ticket/comment/article attachment): opens a dialog with a Download button.
//   image          -> <img>
//   pdf / document -> fetched once; a PDF answer (PDF files, Office files converted by LibreOffice) is drawn page by
//                     page with pdf.js, an HTML answer (built-in Office/CSV preview) or text is shown in a sandboxed
//                     frame (no scripts). The server decides; the page follows the Content-Type it gets back.
// Without JavaScript the same link opens the preview in a new tab.
(function () {
  "use strict";
  var MAX_PAGES = 50;
  document.addEventListener("DOMContentLoaded", function () {
    var el = document.querySelector("[data-preview-modal]");
    if (!el || !window.bootstrap) { return; }
    var modal = bootstrap.Modal.getOrCreateInstance(el);
    var opener = null;
    var body = el.querySelector("[data-preview-body]"), title = el.querySelector("[data-preview-title]");
    var dl = el.querySelector("[data-preview-dl]");
    var run = 0, pdfjsPromise = null, blobUrl = null, currentDoc = null, shown = null, markShown = null;
    // Bootstrap displays the dialog only after its backdrop animation: measure page width once it is really shown.
    el.addEventListener("shown.bs.modal", function () { if (markShown) { markShown(); } });

    function status(text, isError) {
      body.textContent = "";
      var p = document.createElement("p");
      p.className = "tv-preview-status" + (isError ? " is-error" : "");
      p.setAttribute("role", isError ? "alert" : "status");
      p.textContent = text;
      body.appendChild(p);
    }
    function cleanup() {
      run += 1;
      if (blobUrl) { URL.revokeObjectURL(blobUrl); blobUrl = null; }
      if (currentDoc) { try { currentDoc.destroy(); } catch (e) { /* already closed */ } currentDoc = null; }
      body.textContent = "";
      body.classList.remove("is-pdf");
    }
    function pdfjs() {
      if (!pdfjsPromise) {
        pdfjsPromise = import(el.getAttribute("data-pdfjs")).then(function (lib) {
          lib.GlobalWorkerOptions.workerSrc = el.getAttribute("data-pdfjs-worker");
          return lib;
        });
      }
      return pdfjsPromise;
    }
    function showFrame(blob, name) {
      blobUrl = URL.createObjectURL(blob);
      var frame = document.createElement("iframe");
      frame.title = "Preview of " + name;
      frame.setAttribute("sandbox", "");          // no scripts, forms, pop-ups or navigation of this page
      frame.setAttribute("referrerpolicy", "no-referrer");
      frame.src = blobUrl;
      body.textContent = "";
      body.appendChild(frame);
    }
    function showPdf(data, name, mine) {
      var base = el.getAttribute("data-pdfjs-base");
      return Promise.all([pdfjs(), shown]).then(function (both) {
        var lib = both[0];
        return lib.getDocument({
          data: data, isEvalSupported: false, enableXfa: false,
          cMapUrl: base + "cmaps/", cMapPacked: true, standardFontDataUrl: base + "standard_fonts/",
          wasmUrl: base + "wasm/", iccUrl: base + "iccs/"
        }).promise;
      }).then(function (doc) {
        if (mine !== run) { doc.destroy(); return; }
        currentDoc = doc;
        body.textContent = "";
        body.classList.add("is-pdf");
        var count = Math.min(doc.numPages, MAX_PAGES);
        var width = Math.max(280, Math.min(900, body.clientWidth - 32)), ratio = window.devicePixelRatio || 1;
        var chain = Promise.resolve();
        for (var n = 1; n <= count; n += 1) {
          (function (n) {
            chain = chain.then(function () {
              if (mine !== run) { return null; }
              return doc.getPage(n).then(function (page) {
                var base = page.getViewport({ scale: 1 });
                var viewport = page.getViewport({ scale: Math.min(2, width / base.width) * ratio });
                var figure = document.createElement("figure");
                figure.className = "tv-preview-page";
                var canvas = document.createElement("canvas");
                canvas.width = Math.floor(viewport.width); canvas.height = Math.floor(viewport.height);
                canvas.style.width = Math.floor(viewport.width / ratio) + "px";
                canvas.setAttribute("role", "img");
                canvas.setAttribute("aria-label", "Page " + n + " of " + doc.numPages + " of " + name);
                var caption = document.createElement("figcaption");
                caption.textContent = "Page " + n + " of " + doc.numPages;
                figure.appendChild(canvas); figure.appendChild(caption); body.appendChild(figure);
                return page.render({ canvas: canvas, canvasContext: canvas.getContext("2d"), viewport: viewport }).promise;
              });
            });
          })(n);
        }
        return chain.then(function () {
          if (mine === run && doc.numPages > MAX_PAGES) {
            var more = document.createElement("p");
            more.className = "tv-preview-status";
            more.textContent = "The first " + MAX_PAGES + " of " + doc.numPages + " pages are shown. Download the file to see all pages.";
            body.appendChild(more);
          }
        });
      });
    }

    document.addEventListener("click", function (e) {
      var link = e.target.closest && e.target.closest("[data-preview]");
      if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) { return; }   // keep "open in new tab"
      e.preventDefault();
      cleanup();
      opener = link;
      var mine = run;
      var kind = link.getAttribute("data-preview"), name = link.getAttribute("data-preview-name") || "Attachment";
      var url = link.getAttribute("href");
      title.textContent = name;
      dl.href = link.getAttribute("data-preview-download");
      dl.setAttribute("aria-label", "Download " + name);
      shown = el.classList.contains("show") ? Promise.resolve() : new Promise(function (resolve) { markShown = resolve; });
      modal.show();
      if (kind === "image") {
        var img = document.createElement("img");
        img.alt = name;
        img.onerror = function () { if (mine === run) { status("The image could not be shown. Download it instead.", true); } };
        img.src = url;
        body.appendChild(img);
        return;
      }
      status(kind === "document" ? "Preparing the preview… (large Office files can take a few seconds)" : "Loading preview…");
      fetch(url, { credentials: "same-origin" }).then(function (res) {
        if (!res.ok) { throw new Error(res.status === 404 ? "The file is not available." : "The preview could not be loaded."); }
        var type = (res.headers.get("Content-Type") || "").toLowerCase();
        if (type.indexOf("application/pdf") === 0) {
          return res.arrayBuffer().then(function (buf) { if (mine === run) { return showPdf(new Uint8Array(buf), name, mine); } });
        }
        return res.blob().then(function (blob) {
          if (mine !== run) { return; }
          // keep the server's type (text/plain; charset=utf-8 or text/html) for the sandboxed frame
          showFrame(new Blob([blob], { type: type || "text/plain;charset=utf-8" }), name);
        });
      }).catch(function (err) {
        if (mine === run) { status((err && err.message && err.message.indexOf("The ") === 0 ? err.message : "The preview could not be shown.") + " Use Download to open the file.", true); }
      });
    });
    el.addEventListener("hidden.bs.modal", function () {
      cleanup();   // stop loading/rendering and free memory
      // give focus back to the link that opened the preview (Bootstrap only does this for data-bs-toggle triggers)
      if (opener && document.contains(opener)) { opener.focus(); }
      opener = null;
    });
  });
})();
