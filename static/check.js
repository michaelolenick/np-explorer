// The browser check (templates/check.html): a browser that runs this gets the cookie and then the page it asked for.
(function () {
  document.cookie = "furp_js=1; path=/; max-age=31536000; SameSite=Lax" + (location.protocol === "https:" ? "; Secure" : "");
  if (/(^|; )furp_js=1/.test(document.cookie)) { location.reload(); return; }
  document.getElementById("check-status").textContent = "Your browser is blocking cookies, so this page cannot open by itself. Please start from the front page: furp.org";
})();
