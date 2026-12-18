// Human-visitor beacon (app/humans.py). One small POST per page view, sent only after the page has been open 5+ seconds AND the
// visitor has scrolled, clicked, touched or pressed a key. No cookie, no id that outlives the page; the server keeps no raw IP.
(function () {
  "use strict";
  try {
    var t0 = Date.now(), act = "", sent = false, timer = 0;
    var ev = [["scroll", "s"], ["click", "c"], ["keydown", "k"], ["touchstart", "t"]];
    function rnd() {
      var a = new Uint8Array(8);
      (window.crypto || window.msCrypto).getRandomValues(a);
      return Array.prototype.map.call(a, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
    }
    var id = rnd();
    function send() {
      if (sent || !act) return;
      if (document.visibilityState === "hidden") return;                  // retried when the tab comes back
      var wait = 5000 - (Date.now() - t0);
      if (wait > 0) { clearTimeout(timer); timer = setTimeout(send, wait + 20); return; }
      sent = true;
      ev.forEach(function (e) { removeEventListener(e[0], e[2], true); });
      document.removeEventListener("visibilitychange", send);
      var ref = "", first = true;
      try { first = !sessionStorage.getItem("hv"); sessionStorage.setItem("hv", "1"); } catch (x) { /* storage off */ }
      try { ref = first && document.referrer ? new URL(document.referrer).hostname : (first ? "" : "-"); } catch (x) { ref = ""; }
      var body = JSON.stringify({ i: id, p: location.pathname, r: ref, a: act, t: Date.now() - t0 });
      if (navigator.sendBeacon) navigator.sendBeacon("/_hv", body);
      else if (window.fetch) fetch("/_hv", { method: "POST", body: body, keepalive: true, credentials: "omit" });
    }
    ev.forEach(function (e) {
      e[2] = function () { if (!act) act = e[1]; send(); };
      addEventListener(e[0], e[2], { capture: true, passive: true });
    });
    document.addEventListener("visibilitychange", send);
  } catch (x) { /* never breaks the page */ }
})();
