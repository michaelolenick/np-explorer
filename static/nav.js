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
