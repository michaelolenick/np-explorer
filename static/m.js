(function () {
  try {
    var a = new Uint8Array(8), shown = 0, since = 0, n = 0, go = 0, busy = 0, timer = 0, wait = 3000, act = "";
    crypto.getRandomValues(a);
    var id = Array.prototype.map.call(a, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
    var ref = "";
    try {
      var first = !sessionStorage.getItem("m");
      sessionStorage.setItem("m", "1");
      ref = first ? (document.referrer ? new URL(document.referrer).hostname : "") : "-";
    } catch (x) { ref = ""; }
    function total() { return shown + (since ? Date.now() - since : 0); }
    function next() {
      clearTimeout(timer);
      if (go || !act || !since || n >= 4) return;
      timer = setTimeout(post, Math.max(0, wait - total()));
    }
    function post() {
      if (go || busy || !since) return;
      n++; busy = 1;
      fetch("/_m", { method: "POST", keepalive: true, credentials: "same-origin",
        body: JSON.stringify({ i: id, p: location.pathname, r: ref, R: (document.referrer || "").slice(0, 300), a: act,
                               t: total(), T: (document.title || "").slice(0, 120) }) })
        .then(function (r) { busy = 0; if (r.status === 200) go = 1; else { wait = total() + 4000; next(); } })
        .catch(function () { busy = 0; wait = total() + 4000; next(); });
    }
    function change() {
      if (document.visibilityState === "visible") { if (!since) since = Date.now(); }
      else if (since) { shown += Date.now() - since; since = 0; }
      next();
    }
    var kinds = { mousemove: "m", wheel: "w", touchstart: "t", pointerdown: "c", keydown: "k" };
    function did(e) {
      if (act || !e.isTrusted) return;
      if (e.type === "mousemove" && !e.movementX && !e.movementY) return;
      act = kinds[e.type];
      Object.keys(kinds).forEach(function (k) { removeEventListener(k, did, true); });
      next();
    }
    Object.keys(kinds).forEach(function (k) { addEventListener(k, did, { capture: true, passive: true }); });
    document.addEventListener("visibilitychange", change);
    change();
  } catch (x) { }
})();
