document.querySelector("#read").addEventListener("click", async () => {
  try {
    const response = await fetch(__API_URL__, {
      method: "POST",
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": __CSRF_TOKEN__,
        "apollographql-client-name": __APOLLO_CLIENT_NAME__,
      },
      body: JSON.stringify({ operationName: "ReadStatus", query: "query ReadStatus { status }\n", variables: {} }),
    });
    if (!response.ok) throw new Error("Read rejected");
    await response.json();
    document.querySelector("#result").textContent = "Read complete";
  } catch (_) {
    document.querySelector("#result").textContent = "Blocked by browser";
  }
});
