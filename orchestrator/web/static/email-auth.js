"use strict";
(() => {
  const provider = document.currentScript?.dataset.provider === "slack" ? "slack" : "email";
  const params = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);
  try {
    const page = sessionStorage.getItem(`orchestrator_${provider}_return`);
    if (page !== "alerts" && page !== "email") {
      document.getElementById("status").textContent = "Return to Alerts and start connecting again.";
      return;
    }
    sessionStorage.removeItem(`orchestrator_${provider}_return`);
    OAuthReturn.save(provider, { state: params.get("state"), code: params.get("code"), canceled: params.has("error"), page });
    if (!OAuthReturn.load(provider)) throw new Error("storage blocked");
    location.replace(`./#/config/${page}`);
  } catch {
    document.getElementById("status").textContent = "Allow browser storage and reconnect from Alerts.";
  }
})();
