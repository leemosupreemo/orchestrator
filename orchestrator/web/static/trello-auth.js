"use strict";
// Trello sends the person back here with #token=… once they click Allow. Hand it to the app (same site, so the
// same session storage) and go back to it, which saves it and says how it went. The token never appears in a server log.
(function () {
  var token = new URLSearchParams(location.hash.replace(/^#/, "")).get("token") || "";
  try { OAuthReturn.save("trello", { token: token }); } catch (e) { /* storage blocked */ }
  if (!OAuthReturn.load("trello")) {
    document.getElementById("status").textContent = "Allow browser storage, then connect Trello again from Connections.";
    return;
  }
  location.replace("./#/connections");
})();
