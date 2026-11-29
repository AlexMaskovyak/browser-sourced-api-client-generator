(async () => {
  // Run in a separate browser execution world so page overrides cannot replace
  // the native registration checks or DOM methods used for this safety policy.
  if (!document.head) return false;
  const workers = navigator.serviceWorker;
  if (workers && (workers.controller || (await workers.getRegistrations()).length)) {
    return false;
  }
  const policy = document.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "worker-src 'none'";
  document.head.appendChild(policy);
  // Recheck after installing the policy. Existing registrations must never be
  // treated as fenced merely because later worker creation is prohibited.
  return !workers || (!workers.controller && !(await workers.getRegistrations()).length);
})()
