"use strict";
(() => {
  const params = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);
  try {
    const page = sessionStorage.getItem("orchestrator_email_return");
    if (page !== "alerts" && page !== "email") {
      document.getElementById("status").textContent = "Return to Alerts and start connecting email again.";
      return;
    }
    sessionStorage.removeItem("orchestrator_email_return");
    sessionStorage.setItem("orchestrator_email_result", JSON.stringify({
      state: params.get("state"), code: params.get("code"), canceled: params.has("error"),
    }));
    location.replace(`./#/config/${page}`);
  } catch {
    document.getElementById("status").textContent = "Allow browser storage and reconnect email from Alerts.";
  }
})();
