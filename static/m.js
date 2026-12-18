(function () {
  try {
    var t0 = Date.now(), n = 0, go = 0, busy = 0, last = 0, armed = 0;
    var a = new Uint8Array(8);
    crypto.getRandomValues(a);
    var id = Array.prototype.map.call(a, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
    var ref = "";
    try {
      var first = !sessionStorage.getItem("m");
      sessionStorage.setItem("m", "1");
      ref = first ? (document.referrer ? new URL(document.referrer).hostname : "") : "-";
    } catch (x) { ref = ""; }
    function post(k) {
      if (go || busy || n >= 6) return;
      n++; busy = 1; last = Date.now();
      fetch("/_m", { method: "POST", keepalive: true, credentials: "same-origin",
        body: JSON.stringify({ i: id, p: location.pathname, r: ref, R: (document.referrer || "").slice(0, 300), a: k,
                               t: Date.now() - t0, T: (document.title || "").slice(0, 120) }) })
        .then(function (r) { busy = 0; if (r.status === 200) { go = 1; off(); } })
        .catch(function () { busy = 0; });
    }
    var ev = ["scroll", "click", "keydown", "touchstart"], code = { scroll: "s", click: "c", keydown: "k", touchstart: "t" };
    function h(e) {
      var k = code[e.type];
      if (!armed) { armed = 1; [3000, 6000, 10000].forEach(function (d) { setTimeout(function () { post(k); }, d); }); }
      if (Date.now() - last > 2000) post(k);
    }
    function off() { ev.forEach(function (e) { removeEventListener(e, h, true); }); }
    ev.forEach(function (e) { addEventListener(e, h, { capture: true, passive: true }); });
  } catch (x) { }
})();
