// The waiting room page (templates/waitroom.html): asks the host (/_wr/status, scripts/waitroom.py) for our place in line every 10 seconds and reloads
// the page the visitor asked for as soon as the table is ready. No inline script: the CSP allows only 'self'.
(function () {
  "use strict";
  var box = document.getElementById("wr-status");
  var quip = document.getElementById("wr-quip");
  if (!box) return;
  var QUIPS = [
    "Party of one? Right this way, eventually.",
    "The kitchen is fetching your filings. They were in the back, in a box marked 990.",
    "Your server is Dave. Dave is serving 4,000 other people's public records.",
    "We are out of the 2019 Schedule B. We have a 2020, and it is just as transparent.",
    "A busboy is clearing a table. It was a cache. It will be back.",
    "The sommelier suggests a nice 1099, vintage 2022.",
    "Please enjoy the complimentary waiting. It is on the house.",
    "Chef says: nobody is hiding anything; it is simply a very long menu.",
    "The host is checking the reservation book. It is also a public record.",
    "Fun fact: every table here is publicly searchable, including this one."
  ];
  var fails = 0, polls = 0, qi = 0;

  function say(text) { box.textContent = text; }
  function minutes(s) {
    var m = Math.round(s / 60);
    if (s < 45) return "less than a minute";
    return "about " + Math.max(m, 1) + " minute" + (Math.max(m, 1) === 1 ? "" : "s");
  }
  function reloadOnce() {
    // A browser that refuses the pass cookie would reload forever: after 3 reloads in a minute, say so instead.
    var key = "furp_wr_reloads", now = Date.now(), seen = [];
    try { seen = JSON.parse(sessionStorage.getItem(key) || "[]").filter(function (t) { return now - t < 60000; }); } catch (e) { seen = []; }
    seen.push(now);
    try { sessionStorage.setItem(key, JSON.stringify(seen)); } catch (e) { /* storage off */ }
    if (seen.length > 3) {
      say("Your table is ready, but your browser is not keeping the cookie that lets you in. Please allow cookies for furp.org and reload.");
      return;
    }
    location.reload();
  }
  function show(d) {
    var pos = d.pos, ahead = d.ahead;
    document.title = "#" + pos + " in line | furp.org";
    say("You are number " + pos + " in line. " + (ahead === 0 ? "You are next!" : ahead + " " + (ahead === 1 ? "party is" : "parties are") + " ahead of you.") +
        " Estimated wait: " + minutes(d.eta) + ".");
  }
  function poll() {
    polls += 1;
    fetch("/_wr/status", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("status " + r.status); return r.json(); })
      .then(function (d) {
        fails = 0;
        if (d.s === "go") { say("Your table is ready! Seating you now…"); setTimeout(reloadOnce, 400); return; }
        show(d);
        if (polls > 1 && quip) { qi = (qi + 1) % QUIPS.length; quip.textContent = QUIPS[qi]; }
        later();
      })
      .catch(function () {
        fails += 1;
        say("The host stepped away for a moment. Still trying…");
        if (fails >= 3) { setTimeout(function () { location.reload(); }, 3000); return; }   // the room may have just closed: the page loads normally then
        later();
      });
  }
  function later() { setTimeout(poll, 10000 + Math.random() * 1500); }
  poll();
})();
