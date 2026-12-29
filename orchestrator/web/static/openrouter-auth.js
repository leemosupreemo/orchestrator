"use strict";
// OpenRouter sends the person back here, to an address with no query string of its own, so whatever it adds is all there
// is to read: `?code=…&state=…`, or nothing if they said no. Hand it to the app (same site, so the same session
// storage) and go back to it, which finishes the connection and says how it went.
(function () {
  var got = OAuthReturn.read(location.search, "openrouter");
  var begun = OAuthReturn.started("openrouter");
  // OpenRouter returns `state` only on success. The one remembered before leaving still lets a "no" close the right request.
  got.state = got.state || begun.state || "";
  OAuthReturn.save("openrouter", got);
  OAuthReturn.finished("openrouter");
  if (!OAuthReturn.load("openrouter")) {
    document.getElementById("status").textContent = "Allow browser storage, then connect OpenRouter again from Configuration.";
    return;
  }
  location.replace("./#/config/ai");
})();
