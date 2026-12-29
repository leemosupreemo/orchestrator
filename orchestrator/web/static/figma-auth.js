"use strict";
// Figma sends the person back here with ?code=… once they click Allow (or ?error=… if they don't).
// Hand the result to the app (same origin, via sessionStorage) and go back to it, which exchanges the code and says how it went.
(function () {
  var params = new URLSearchParams(location.search);
  var result = {
    code: params.get("code") || "",
    state: params.get("state") || "",
    error: params.get("error_description") || params.get("error") || "",
    redirectUri: new URL("figma-auth.html", location.href).href
  };
  try { OAuthReturn.save("figma", result); } catch (e) { /* storage blocked */ }
  if (!OAuthReturn.load("figma")) {
    document.getElementById("status").textContent = "Allow browser storage, then connect Figma again from Connections.";
    return;
  }
  location.replace("./#/connections");
})();
