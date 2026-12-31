// Every page: mark a browser that runs JavaScript (the same cookie static/site.js sets). nginx refuses clicks from our own pages
// without it, so a page that does not load site.js must still set it (2026-12-23: the connector sign-in answered 404).
try {
  document.cookie = "furp_js=1; path=/; max-age=31536000; SameSite=Lax" + (location.protocol === "https:" ? "; Secure" : "");
} catch (e) { /* cookies off */ }

// Site menu: the Schools dropdown is a <details> element, so it opens and closes without this file.
// This only closes it when you click elsewhere or press Escape.
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.nav-drop[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details.nav-drop[open]").forEach(function (d) {
      d.removeAttribute("open");
      var s = d.querySelector("summary");
      if (s) s.focus();
    });
  });
})();

// Sponsor links in the footer: a Google Analytics event (sponsor_click, which sponsor) and a count for the daily
// usage report (/e beacon). The link opens normally either way.
document.addEventListener("click", function (e) {
  var a = e.target.closest && e.target.closest("a[data-sponsor]");
  if (!a) return;
  try { if (window.gtag) window.gtag("event", "sponsor_click", {sponsor: a.getAttribute("data-sponsor"), transport_type: "beacon"}); } catch (err) {}
  try { if (navigator.sendBeacon) navigator.sendBeacon("/e", "sponsor_click"); } catch (err) {}
});

// After an answer, and after a refresh, the cursor goes back into the question box (owner, 2026-11-28). It leaves
// the page where it is (no scroll), keeps the text, and stands aside when something else already has the focus.
// In nav.js because every page loads it (site.js is only on some).
(function () {
  function focusQuestionBox() {
    var box = document.querySelector("form.search #q");
    if (!box || location.hash) return;
    var a = document.activeElement;
    if (a && a !== document.body && a !== box && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return;
    try {
      box.focus({ preventScroll: true });
      var n = box.value.length;
      box.setSelectionRange(n, n);
    } catch (e) {}
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", focusQuestionBox);
  else focusQuestionBox();
  window.addEventListener("pageshow", function (e) { if (e.persisted) focusQuestionBox(); });   // back/forward cache
})();

// The signup boxes' bot check (Cloudflare Turnstile, app/turnstile.py) loads when somebody first touches a signup form, not on every page: it was
// a third of each page's weight on a phone and pushed /today down as it drew itself (2026-12-31). A form sent before the check has answered waits for it.
(function () {
  var SRC = "https://challenges.cloudflare.com/turnstile/v0/api.js", asked = false;
  function box(e) { var f = e.target.closest && e.target.closest("form"); return f && f.querySelector(".cf-turnstile") ? f : null; }
  function load() {
    if (asked) return;
    asked = true;
    var s = document.createElement("script");
    s.src = SRC; s.async = true;
    document.head.appendChild(s);
  }
  ["focusin", "pointerdown", "input"].forEach(function (n) { document.addEventListener(n, function (e) { if (box(e)) load(); }, {passive: true}); });
  document.addEventListener("submit", function (e) {
    var f = box(e);
    if (!f || f.dataset.checked) return;
    var token = function () { var t = f.querySelector('[name="cf-turnstile-response"]'); return t && t.value; };
    if (token()) return;
    e.preventDefault(); e.stopImmediatePropagation();
    load();
    if (f.dataset.waiting) return;
    f.dataset.waiting = "1";
    var tries = 0, timer = setInterval(function () {
      if (!token() && ++tries < 40) return;
      clearInterval(timer);
      delete f.dataset.waiting;
      f.dataset.checked = "1";
      if (f.requestSubmit) f.requestSubmit(); else f.submit();
      setTimeout(function () { delete f.dataset.checked; }, 0);
    }, 200);
  }, true);
})();
