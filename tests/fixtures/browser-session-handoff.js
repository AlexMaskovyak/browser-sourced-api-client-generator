(async () => {
  const response = await fetch(__ENDPOINT__, {
    method: "POST",
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      "X-Profile-Context": __CONTEXT__,
      "apollographql-client-name": __APOLLO__,
    },
    body: JSON.stringify(__BODY__),
  });
  document.querySelector("#result").textContent = JSON.stringify(await response.json());
})();
