// Year tabs on person pages and the person popup on search results.
// Everything works without this file: tabs and names are plain links.
(function () {
  "use strict";

  // Marks a browser that runs JavaScript: the plain-English search only calls an AI model for clients that carry this
  // (crawlers and scripts do not), app/openrouter_gate.py.
  try {
    document.cookie = "furp_js=1; path=/; max-age=31536000; SameSite=Lax" + (location.protocol === "https:" ? "; Secure" : "");
  } catch (e) { /* cookies off: no AI answers, the plain search still works */ }

  // Two cookies the server used to set on every public page are set here instead: a Set-Cookie header keeps Cloudflare from caching a page.
  // ssv = the analytics visitor id; furp_chat = the "viewed ..." context the plain-English chat reads (same format as app/chat.py).
  try {
    var secure = location.protocol === "https:" ? "; Secure" : "";
    if (!/(?:^|; )ssv=/.test(document.cookie) && window.crypto && crypto.getRandomValues) {
      var rnd = new Uint8Array(16); crypto.getRandomValues(rnd);
      var vid = Array.prototype.map.call(rnd, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
      document.cookie = "ssv=" + vid + "; path=/; max-age=31536000; SameSite=Lax" + secure;
    }
    var cm = document.querySelector('meta[name="furp-chat"]');
    if (cm) {
      var add = JSON.parse(cm.getAttribute("content")), turns = [];
      var m = document.cookie.match(/(?:^|; )furp_chat=([^;]*)/);
      if (m) {
        try { turns = JSON.parse(decodeURIComponent(escape(atob(m[1].replace(/^"|"$/g, "").replace(/-/g, "+").replace(/_/g, "/"))))); } catch (e) { turns = []; }
      }
      var last = turns[turns.length - 1];
      if (!(last && last.k === add.k && last.id === add.id && last.t === add.t && last.q === add.q)) {
        turns.push(add);
        var enc = "";
        while (turns.length) {
          enc = btoa(unescape(encodeURIComponent(JSON.stringify(turns)))).replace(/\+/g, "-").replace(/\//g, "_");
          if (enc.length <= 3500) break;
          turns.shift();
        }
        document.cookie = "furp_chat=" + enc + "; path=/; SameSite=Lax" + secure;
      }
    }
  } catch (e) { /* cookies off: the visit simply isn't remembered */ }

  // --- Year tabs --------------------------------------------------------------

  function selectTab(person, key, href, updateUrl) {
    person.querySelectorAll(".tabs a[data-tab]").forEach(function (a) {
      var on = a.getAttribute("data-tab") === key;
      a.classList.toggle("active", on);
      if (on) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    person.querySelectorAll(".tabpanel").forEach(function (p) {
      p.hidden = p.getAttribute("data-panel") !== key;
    });
    if (updateUrl && href) history.replaceState(null, "", href);
  }

  // --- Usage stats ------------------------------------------------------------
  // Tells the server a Copy button was used (counted on production only; see /privacy).
  function beacon(name) {
    try { if (navigator.sendBeacon) navigator.sendBeacon("/e", name); } catch (e) { /* stats never break the page */ }
  }

  // --- Copy table -------------------------------------------------------------
  // Adds a "Copy table" button above each data table. Copies tab-separated text
  // that pastes into a spreadsheet as cells; money and counts become plain numbers.

  function cellText(cell) {
    if (!cell) return "";
    // Action links ("view", "ProPublica") copy as their full URL.
    var hrefs = cell.querySelectorAll("a[data-copy-href]");
    if (hrefs.length) return Array.prototype.map.call(hrefs, function (a) { return a.href; }).join(" ");
    var c = cell.cloneNode(true);
    c.querySelectorAll(".muted, .raw, .tag, .count, button").forEach(function (n) { n.remove(); });
    var text = c.textContent.replace(/\s+/g, " ").trim();
    if (cell.classList.contains("n")) {
      // "$1,234" -> 1234, "-$5" -> -5, "-" -> empty
      if (text === "-") return "";
      var num = text.replace(/[$,]/g, "");
      if (/^-?\d+(\.\d+)?$/.test(num)) return num;
    }
    return text.replace(/\t/g, " ");
  }

  // Named tables: each item is a name row (data-copy-pre / data-copy-post) and a
  // data row. Flatten each into one spreadsheet row: name fields, data cells, links.
  function namedToTSV(table) {
    var lines = [JSON.parse(table.getAttribute("data-copy-header")).join("\t")];
    var pre = [], post = [];
    var abs = function (u) { return u.charAt(0) === "/" ? window.location.origin + u : u; };
    table.querySelectorAll("tbody tr").forEach(function (tr) {
      if (tr.hasAttribute("data-copy-skip")) return;
      if (tr.classList.contains("name-row")) {
        pre = JSON.parse(tr.getAttribute("data-copy-pre") || "[]");
        post = JSON.parse(tr.getAttribute("data-copy-post") || "[]").map(abs);
        return;
      }
      var own = tr.getAttribute("data-copy-pre");
      var cells = (own ? JSON.parse(own) : pre).map(String);
      tr.querySelectorAll("td").forEach(function (td) { cells.push(cellText(td)); });
      lines.push(cells.concat(own ? post.map(function () { return ""; }) : post).join("\t"));
      if (!tr.closest("tbody").querySelector(".name-row")) { pre = []; post = []; }
    });
    return lines.join("\n") + "\n";
  }

  function tableToTSV(table) {
    if (table.classList.contains("named")) return namedToTSV(table);
    var lines = [];
    table.querySelectorAll("tr").forEach(function (tr) {
      var cells = [];
      tr.querySelectorAll("th, td").forEach(function (cell) {
        cells.push(cellText(cell));
        for (var i = 1; i < (cell.colSpan || 1); i++) cells.push("");
      });
      if (cells.some(function (c) { return c !== ""; })) lines.push(cells.join("\t"));
    });
    return lines.join("\n") + "\n";
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      ta.remove();
      ok ? resolve() : reject(new Error("copy failed"));
    });
  }

  function mapUrl(table) {
    var holder = table.hasAttribute("data-map") ? table : table.closest("[data-map]");
    return holder ? holder.getAttribute("data-map") : null;
  }

  function addCopyButtons(root) {
    var targets = [];
    // Small tables (a handful of rows) don't need a copy button.
    root.querySelectorAll(".scroll > table").forEach(function (t) {
      if (t.querySelectorAll("tbody tr").length >= 5 || mapUrl(t)) targets.push(t);
    });
    targets.forEach(function (table) {
      var wrap = table.parentElement;
      if (wrap.previousElementSibling && wrap.previousElementSibling.classList.contains("table-tools")) return;
      var tools = document.createElement("div");
      tools.className = "table-tools";
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-table";
      btn.textContent = "Copy table";
      btn.title = "Copy as tab-separated text, ready to paste into a spreadsheet";
      tools.appendChild(btn);
      // Map-ready downloads (app/geo.py): ZIP or city points with districts, for Datawrapper, My Maps, Mapshaper.
      var m = mapUrl(table);
      if (m) {
        [["csv", "Download map CSV", "CSV with latitude, longitude, ZIP, city and districts"],
         ["geojson", "Download GeoJSON", "Points for Mapshaper, Datawrapper and other mapping tools"]].forEach(function (f) {
          var a = document.createElement("a");
          a.className = "map-download";
          a.href = m + (m.indexOf("?") < 0 ? "?" : "&") + "format=" + f[0];
          a.textContent = f[1];
          a.title = f[2];
          a.setAttribute("download", "");
          tools.appendChild(a);
        });
      }
      wrap.parentNode.insertBefore(tools, wrap);
    });
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest(".copy-table");
    if (!btn) return;
    var table = btn.parentElement.nextElementSibling.querySelector("table");
    copyText(tableToTSV(table) + sourceLine()).then(function () {
      beacon("copy_table");
      btn.textContent = "Copied";
      btn.classList.add("done");
    }, function () {
      btn.textContent = "Copy failed";
    }).then(function () {
      setTimeout(function () { btn.textContent = "Copy table"; btn.classList.remove("done"); }, 1500);
    });
  });

  // "Copy" next to a one-line finding.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest(".copy-text");
    if (!btn) return;
    var src = document.getElementById(btn.getAttribute("data-copy-target"));
    if (!src) return;
    copyText(src.textContent.trim() + " " + window.location.href.split("#")[0]).then(function () {   // keeps the query
      beacon("copy_text");
      btn.textContent = "Copied";
    }, function () {
      btn.textContent = "Copy failed";
    }).then(function () {
      setTimeout(function () { btn.textContent = "Copy"; }, 1500);
    });
  });

  // The search box's hint follows the search-type select.
  var typeSelect = document.getElementById("search-type");
  var searchBox = document.getElementById("q");
  if (typeSelect && searchBox) {
    var hints = { ask: "Type a name, or ask a question", name: "Type a person's name", firm: "Type an organization name", daf: "Type a DAF sponsor name",
                  boards: "Find a name on the leaderboards" };
    typeSelect.addEventListener("change", function () {
      searchBox.placeholder = hints[typeSelect.value] || "Search";
      searchBox.focus();
    });
  }

  addCopyButtons(document);

  // --- Per-year tables loaded on open -----------------------------------------
  // <details class="lazy" data-src="..."> fetches its table (an HTML fragment) the first time it
  // opens, so a page with many years stays light. Without JavaScript, the link inside works.
  function loadLazy(d) {
    if (d.getAttribute("data-loaded")) return;
    d.setAttribute("data-loaded", "1");
    var body = d.querySelector(".lazy-body");
    var fallback = body.innerHTML;
    body.innerHTML = '<p class="muted">Loading\u2026</p>';
    fetch(d.getAttribute("data-src"), { credentials: "same-origin" }).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.text();
    }).then(function (html) {
      body.innerHTML = html;   // our own server-escaped markup
      addCopyButtons(body);
    }, function () {
      body.innerHTML = fallback;
      d.removeAttribute("data-loaded");
    });
  }
  // "toggle" doesn't bubble; a capturing listener on the document still sees it.
  document.addEventListener("toggle", function (e) {
    var d = e.target;
    if (d.matches && d.matches("details.lazy[data-src]") && d.open) loadLazy(d);
  }, true);
  document.querySelectorAll("details.lazy[data-src][open]").forEach(loadLazy);

  // --- Busy bar ---------------------------------------------------------------
  // Pages are built on the server, so a slow search leaves the old page on screen.
  // After a short pause, show a bar that creeps toward the end until the new page arrives.
  var BUSY_DELAY = 400;
  var busy = null;
  var busyTimer = null;

  function looksLikeQuestion(text) {
    return /\?|\b(who|what|which|where|how|top|highest|most|compare|vs|in)\b/i.test(text || "") ||
      (text || "").trim().split(/\s+/).length > 4;
  }

  function showBusy(label) {
    clearTimeout(busyTimer);
    busyTimer = setTimeout(function () {
      if (!busy) {
        busy = document.createElement("div");
        busy.className = "busy";
        busy.setAttribute("role", "status");
        busy.setAttribute("aria-live", "polite");
        busy.innerHTML = '<div class="busy-track"><div class="busy-fill"></div></div><p class="busy-label"></p>';
        document.body.appendChild(busy);
      }
      busy.querySelector(".busy-label").textContent = label;
      busy.hidden = false;
      // Restart the fill animation each time.
      var fill = busy.querySelector(".busy-fill");
      fill.classList.remove("run");
      void fill.offsetWidth;
      fill.classList.add("run");
    }, BUSY_DELAY);
  }

  function hideBusy() {
    clearTimeout(busyTimer);
    if (busy) busy.hidden = true;
  }

  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.matches || !form.matches("form.search, form.nl-fields, form.filters")) return;
    var q = form.querySelector('input[name="q"]');
    var text = q ? q.value : "";
    var question = form.matches(".nl-fields") || form.action.indexOf("/ask") !== -1 || looksLikeQuestion(text);
    showBusy(question ? "Reading your question, then searching the filings\u2026" : "Searching the filings\u2026");
  });

  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest && e.target.closest("a[href]");
    if (!a || a.target === "_blank" || a.hasAttribute("data-popup") || a.hasAttribute("download")) return;
    var href = a.getAttribute("href") || "";
    if (a.hasAttribute("data-busy")) {            // a link that names its own wait, e.g. "Show more suggested searches"
      showBusy(a.getAttribute("data-busy"));
      return;
    }
    if (/^\/(search|ask|boards|org|person)(\/|\?|$)/.test(href) && href.indexOf("#") !== 0) {
      var m = href.match(/[?&]q=([^&]*)/);
      var text = m ? decodeURIComponent(m[1].replace(/\+/g, " ")) : "";
      showBusy(looksLikeQuestion(text) ? "Reading your question, then searching the filings\u2026"
                                       : "Loading\u2026");
    }
  });

  // Coming back with the Back button shows the cached page: no bar.
  window.addEventListener("pageshow", hideBusy);
  window.addEventListener("pagehide", function () { clearTimeout(busyTimer); });

  // --- Popup ------------------------------------------------------------------

  var popup = document.getElementById("popup");
  var body = popup && popup.querySelector(".popup-body");
  var cache = new Map();
  var opener = null;

  function fragmentUrl(href) {
    return href + (href.indexOf("?") === -1 ? "?" : "&") + "fragment=1";
  }

  function load(href) {
    if (!cache.has(href)) {
      cache.set(href, fetch(fragmentUrl(href), { credentials: "same-origin" }).then(function (r) {
        if (!r.ok) throw new Error(r.status);
        return r.text();
      }).catch(function (e) {
        cache.delete(href);
        throw e;
      }));
    }
    return cache.get(href);
  }

  function openPopup(link) {
    opener = link;
    body.innerHTML = '<p class="muted">Loading&hellip;</p>';
    popup.hidden = false;
    document.documentElement.classList.add("popup-open");
    popup.querySelector(".popup-close").focus();
    load(link.href).then(function (html) {
      if (!popup.hidden) {
        body.innerHTML = html;   // our own server-escaped markup
        addCopyButtons(body);
      }
    }, function () {
      window.location.href = link.href;            // fall back to the full page
    });
  }

  function closePopup() {
    if (!popup || popup.hidden) return;
    popup.hidden = true;
    body.innerHTML = "";
    document.documentElement.classList.remove("popup-open");
    if (opener) opener.focus();
  }

  // --- Panel tabs -------------------------------------------------------------
  // <div data-tabset> with .tabs links and .tabpanel panels (Nearby + Similar on org pages): without this file every
  // panel shows, one after another; with it, the first (or the one the address names, #similar) and the others hidden.
  document.querySelectorAll("[data-tabset]").forEach(function (box) {
    var want = location.hash && box.querySelector(".tabs a[data-tab][href=\"" + location.hash + "\"]");
    var first = want || box.querySelector(".tabs a[data-tab]");
    if (first) selectTab(box, first.getAttribute("data-tab"), null, false);
  });

  // --- Events -----------------------------------------------------------------

  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;

    var tab = e.target.closest(".tabs a[data-tab]");
    if (tab) {
      var person = tab.closest(".person, [data-tabset]");
      if (!person) return;
      var key = tab.getAttribute("data-tab");
      // Big records render only the active year: other tabs load as normal links.
      if (!person.querySelector('.tabpanel[data-panel="' + key + '"]')) {
        if (tab.closest(".popup")) { e.preventDefault(); window.location.href = tab.href; }
        return;
      }
      e.preventDefault();
      selectTab(person, key, tab.href, !tab.closest(".popup"));
      return;
    }

    var yearLink = e.target.closest("a[data-tab-link]");
    if (yearLink) {
      var page = document.querySelector(".person");
      if (page && page.querySelector('.tabpanel[data-panel="' + yearLink.getAttribute("data-tab-link") + '"]')) {
        e.preventDefault();
        selectTab(page, yearLink.getAttribute("data-tab-link"), yearLink.href, true);
        page.querySelector(".tabs").scrollIntoView({ block: "start" });
      }
      return;
    }

    if (!popup) return;
    var name = e.target.closest("a[data-popup]");
    if (name) {
      e.preventDefault();
      openPopup(name);
      return;
    }
    if (e.target === popup || e.target.closest(".popup-close")) closePopup();
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closePopup();
  });

  // Start fetching when the pointer rests on a name (or focus reaches it), so the popup
  // opens fast. The short delay skips names the pointer only passes over.
  var PREFETCH_DELAY = 150;
  var pending = null;
  function prefetch(e) {
    var name = e.target.closest && e.target.closest("a[data-popup]");
    if (!name) return;
    clearTimeout(pending);
    pending = setTimeout(function () { load(name.href).catch(function () {}); }, PREFETCH_DELAY);
  }
  if (popup) {
    document.addEventListener("pointerover", prefetch);
    document.addEventListener("pointerout", function () { clearTimeout(pending); });
    document.addEventListener("focusin", prefetch);
  }

  // --- Source credit ------------------------------------------------------------
  // "Copy table" ends with the same source line as the CSV downloads; "Cite this"
  // (templates/_cite.html) has a Copy button for each citation.

  function sourceLine() {
    var d = new Date();
    var pad = function (n) { return (n < 10 ? "0" : "") + n; };
    var today = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    return "\nSource: furp.org, " + window.location.origin + window.location.pathname + window.location.search +
      ", retrieved " + today + "\n";
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest(".copy-cite");
    if (!btn) return;
    var src = document.getElementById(btn.getAttribute("data-copy-target"));
    if (!src) return;
    var label = btn.getAttribute("data-label") || btn.textContent;
    btn.setAttribute("data-label", label);
    copyText(src.textContent.trim()).then(function () {
      beacon("copy_text");   // counted with the other text copies
      btn.textContent = "Copied";
    }, function () {
      btn.textContent = "Copy failed";
    }).then(function () {
      setTimeout(function () { btn.textContent = label; }, 1500);
    });
  });

  // Share buttons (class "share-btn"): the phone's share sheet, else the sentence and the page's link copied.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest(".share-btn");
    if (!btn) return;
    var url = window.location.href.split("#")[0], text = btn.getAttribute("data-share-text") || document.title;
    if (navigator.share) {
      navigator.share({ title: document.title, text: text, url: url }).catch(function () { /* closed the sheet */ });
      return;
    }
    var label = btn.textContent;
    copyText(text + " " + url).then(function () {
      btn.textContent = "Link copied";
    }, function () {
      btn.textContent = "Copy failed";
    }).then(function () {
      setTimeout(function () { btn.textContent = label; }, 1500);
    });
  });
})();

// Find a category as you type (owner, 2026-11-07): the box asks /categories/find after each keystroke (debounced)
// and lists the matches under it; Enter still runs the normal search page. Only in "code or name" mode.
(function () {
  var box = document.querySelector('#cat-search input[data-live]');
  var list = document.getElementById("cat-live");
  if (!box || !list) return;
  var timer = null, last = "";
  function mode() { var r = document.querySelector('#cat-search input[name=mode]:checked'); return r ? r.value : "search"; }
  function show(items) {
    list.innerHTML = "";
    items.forEach(function (it) {
      var li = document.createElement("li"), a = document.createElement("a"), k = document.createElement("span"), n = document.createElement("span");
      a.href = it.url; a.textContent = it.label;
      k.className = "muted"; k.textContent = " " + it.kind;
      n.className = "cat-count"; n.textContent = " " + Number(it.orgs || 0).toLocaleString();
      li.appendChild(a); li.appendChild(k); li.appendChild(n); list.appendChild(li);
    });
    list.hidden = !items.length;
  }
  box.addEventListener("input", function () {
    var q = box.value.trim();
    clearTimeout(timer);
    if (mode() !== "search" || q.length < 2) { show([]); return; }
    timer = setTimeout(function () {
      var view = (document.querySelector('#cat-search input[name=view]') || {}).value || "";
      fetch(box.getAttribute("data-live") + "?q=" + encodeURIComponent(q) + "&view=" + encodeURIComponent(view), {credentials: "same-origin"})
        .then(function (r) { return r.ok ? r.json() : {items: []}; })
        .then(function (d) { if (box.value.trim() === q) show(d.items || []); })
        .catch(function () { show([]); });
    }, 150);
  });
})();

// The categories tree (templates/categories.html, owner 2026-11-06): which branches are open is kept per index
// (browser storage, this browser only), so the Back button from a category's list lands on the tree as it was.
(function () {
  var nodes = document.querySelectorAll(".cat-tree details.cat-node[id]");
  if (!nodes.length) return;
  var key = "cat-open:" + location.pathname + location.search;
  function read() { try { return JSON.parse(localStorage.getItem(key) || "[]"); } catch (e) { return []; } }
  function save() {
    var open = [];
    nodes.forEach(function (d) { if (d.open) open.push(d.id); });
    try { localStorage.setItem(key, JSON.stringify(open)); } catch (e) { /* storage off: nothing to keep */ }
  }
  function restore() {
    var open = read();
    if (!open.length) return;
    nodes.forEach(function (d) { if (open.indexOf(d.id) >= 0) d.open = true; });
  }
  restore();
  nodes.forEach(function (d) { d.addEventListener("toggle", save); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) restore(); });
})();

// Sortable tables (class "sortable"): click a column header to sort by it, again to reverse. Numbers, money and
// years sort as numbers; "Not reported" and blanks go last.
(function () {
  function value(cell) {
    var t = (cell.textContent || "").trim();
    var n = t.replace(/[$,%\s]|yrs|x$/g, "");
    return /^-?\d+(\.\d+)?$/.test(n) ? parseFloat(n) : (t === "" || t === "-" || /^Not reported/.test(t) ? null : t.toLowerCase());
  }
  document.addEventListener("click", function (e) {
    var th = e.target.closest && e.target.closest("table.sortable thead th");
    if (!th || e.target.closest("a")) return;
    var table = th.closest("table"), body = table.tBodies[0], col = Array.prototype.indexOf.call(th.parentNode.children, th);
    var dir = th.getAttribute("data-sort") === "desc" ? "asc" : "desc";
    Array.prototype.forEach.call(th.parentNode.children, function (h) { h.removeAttribute("data-sort"); });
    th.setAttribute("data-sort", dir);
    var rows = Array.prototype.slice.call(body.rows);
    rows.sort(function (a, b) {
      var x = value(a.cells[col] || a), y = value(b.cells[col] || b);
      if (x === null) return y === null ? 0 : 1;
      if (y === null) return -1;
      var c = (typeof x === "number" && typeof y === "number") ? x - y : String(x).localeCompare(String(y));
      return dir === "asc" ? c : -c;
    });
    rows.forEach(function (r) { body.appendChild(r); });
    // Owner, 2026-11-06: the column a reader sorts by moves to the front, right after the name (after the rank and
    // the name when the first column is a rank), so the figure the table is sorted by is the first one shown.
    var first = th.parentNode.children[0], t0 = (first.textContent || "").trim();
    var anchor = (first.classList.contains("n") || t0 === "#" || t0 === "Rank") ? 2 : 1;
    if (col > anchor) {
      Array.prototype.forEach.call(table.rows, function (r) {
        if (r.cells.length > col) r.insertBefore(r.cells[col], r.cells[anchor]);
      });
    }
  });
})();

// The short plain-English answer above a plain-text search (app/answer.py): fetched after the page loads when it
// isn't cached yet. An empty reply removes the placeholder.
(function () {
  var box = document.querySelector(".nl-answer[data-answer-src]");
  if (!box) return;
  fetch(box.getAttribute("data-answer-src"), {credentials: "same-origin"}).then(function (r) {
    return r.ok ? r.text() : "";
  }).then(function (html) {
    if (html && html.trim()) { box.innerHTML = html; box.classList.remove("loading"); }
    else { box.parentNode.removeChild(box); }
  }).catch(function () { box.parentNode.removeChild(box); });
})();

// Entity pages (app/autoexplain.py), tier 1: when the page carries no cached short explanation, a person's browser asks
// for one after a real interaction (pointer move, scroll, key, touch) at least 1.5 s after load. The request carries a
// header with the page path; the server checks the browser, the visitor cookie and the rate limits. Written once.
(function () {
  var box = document.querySelector(".explain-box[data-base]");
  if (!box) return;
  var path = box.getAttribute("data-base"), armed = false, asked = false, t0 = Date.now();
  function ask() {
    if (asked || !armed || Date.now() - t0 < 1500) return;
    asked = true;
    fetch("/explain/auto?u=" + encodeURIComponent(path), {method: "POST", credentials: "same-origin",
          headers: {"X-FURP-Explain": path}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d && d.html) { box.innerHTML = d.html; box.hidden = false; } })
      .catch(function () {});
  }
  function arm() { armed = true; setTimeout(ask, Math.max(0, 1500 - (Date.now() - t0))); }
  ["pointermove", "scroll", "keydown", "touchstart"].forEach(function (ev) {
    window.addEventListener(ev, arm, {once: true, passive: true});
  });
})();

// Tier 2, "Explain more": a POST on click; the deeper explanation opens below and is cached for everyone.
document.addEventListener("click", function (e) {
  var btn = e.target.closest && e.target.closest(".explain-more-link");
  if (!btn) return;
  var box = btn.parentNode.querySelector(".explain-deep");
  if (box.getAttribute("data-html")) {                       // fetched already: just open or close it
    box.hidden = !box.hidden; btn.setAttribute("aria-expanded", box.hidden ? "false" : "true"); return;
  }
  if (btn.disabled) return;
  var path = btn.getAttribute("data-more");
  box.hidden = false; box.textContent = "Reading this page more closely\u2026"; btn.disabled = true;
  btn.setAttribute("aria-expanded", "true");
  fetch("/explain/more?u=" + encodeURIComponent(path), {method: "POST", credentials: "same-origin",
        headers: {"X-FURP-Explain": path}})
    .then(function (r) { return r.status === 429 ? {status: "limit"} : (r.ok ? r.json() : null); })
    .then(function (d) {
      if (d && d.html) { box.innerHTML = d.html; box.setAttribute("data-html", "1"); }
      else box.innerHTML = d && d.status === "limit"
        ? "<p>Too many explanations from your connection right now. Try again in a little while.</p>"
        : "<p>Sorry, there isn't more to explain for this page yet.</p>";
    })
    .catch(function () { box.textContent = "Sorry, that didn't work. Try again."; })
    .then(function () { btn.disabled = false; });
});

// "Explain what I'm seeing" (app/explain.py): on click only, fetch a plain-English explanation of this page's data.
document.addEventListener("click", function (e) {
  var btn = e.target.closest && e.target.closest(".explain-btn");
  if (!btn) return;
  var box = btn.parentNode.querySelector(".explain-box");
  if (!box.hidden && box.getAttribute("data-done")) { box.hidden = true; box.removeAttribute("data-done"); return; }
  box.hidden = false;
  box.textContent = "Reading this page\u2026";
  btn.disabled = true;
  fetch("/explain?u=" + encodeURIComponent(btn.getAttribute("data-explain")), {credentials: "same-origin"})
    .then(function (r) { return r.status === 429 ? "<p>Too many explanations from your connection right now. Try again in a little while.</p>" : (r.ok ? r.text() : ""); })
    .then(function (h) {
      box.innerHTML = h && h.trim() ? h : "<p>Sorry, there isn't a clear explanation for this page yet.</p>";
      box.setAttribute("data-done", "1");
    })
    .catch(function () { box.textContent = "Sorry, that didn't work. Try again."; })
    .then(function () { btn.disabled = false; });
});

// Daily finds email signup (app/reporters.py): send in place and say "check your email", without leaving the page.
document.addEventListener("submit", function (e) {
  var form = e.target.closest && e.target.closest("form[data-signup]");
  if (!form || !window.fetch) return;
  e.preventDefault();
  var status = form.querySelector(".ideas-signup-status");
  var button = form.querySelector("button[type=submit]");
  button.disabled = true;
  fetch(form.getAttribute("action"), {method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/x-www-form-urlencoded", "X-FURP-Signup": "1"},
    body: new URLSearchParams(new FormData(form)).toString()})
    .then(function (r) { return r.json(); })
    .then(function (d) {
      status.textContent = d.message;
      if (d.ok) {
        status.appendChild(document.createTextNode(" "));
        var a = document.createElement("a");
        a.href = "/get-ideas/sample"; a.setAttribute("data-sample-email", ""); a.textContent = "See a sample.";
        status.appendChild(a); form.classList.add("ideas-signup-done"); form.querySelectorAll("input,button").forEach(function (x) { x.disabled = true; }); }
      else { button.disabled = false; if (window.turnstile) { try { window.turnstile.reset(); } catch (x) {} } }
    })
    .catch(function () { status.textContent = "Sorry, that didn't work. Please try again."; button.disabled = false; });
});
document.addEventListener("click", function (e) {
  var a = e.target.closest && e.target.closest("a[data-sample-email]");
  if (!a) return;
  var w = window.open(a.href, "furp-sample-email", "width=720,height=820,scrollbars=yes");
  if (w) { e.preventDefault(); w.focus(); }
});
document.addEventListener("click", function (e) {      // the "which one did you mean" div: Back and Hide
  var t = e.target.closest && e.target.closest("[data-back],[data-dismiss]");
  if (!t) return;
  e.preventDefault();
  if (t.hasAttribute("data-back")) { history.back(); return; }
  var box = t.closest(".choose-box"); if (box) box.style.display = "none";
});

// Front page: "/" goes to the search box; the filter box narrows the category lists.
(function () {
  "use strict";
  var q = document.querySelector(".hx-search input"), filter = document.getElementById("hx-filter");
  if (!q) return;
  document.addEventListener("keydown", function (e) {
    var t = e.target;
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey || (t && /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) && t.value !== "")) return;
    e.preventDefault();
    q.focus();
  });
  if (!filter) return;
  filter.addEventListener("input", function () {
    var want = filter.value.trim().toLowerCase();
    Array.prototype.forEach.call(document.querySelectorAll(".hx .cl-grid .cl-sec"), function (sec) {
      var head = sec.querySelector(".cl-head").textContent.toLowerCase().indexOf(want) >= 0, any = false;
      Array.prototype.forEach.call(sec.querySelectorAll("li"), function (li) {
        li.hidden = !(head || li.textContent.toLowerCase().indexOf(want) >= 0);
        any = any || !li.hidden;
      });
      sec.hidden = !any;
    });
  });
})();
