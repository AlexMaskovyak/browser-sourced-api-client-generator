(async () => {
  const profile = localStorage.getItem("selected-profile") || "admin";
  document.querySelector("#profile").textContent = "Selected profile: " + profile;
  document.querySelector("#employee").addEventListener("click", () => {
    localStorage.setItem("selected-profile", "employee");
    location.reload();
  });
  const context = await (await fetch("/context?profile=" + profile)).json();
  const body = {operationName: "ListRecords", query: "query ListRecords { records { id } }\n", variables: {}};
  const nativeRead = async (endpoint, payload) => (await fetch(endpoint, {
    method: "POST", credentials: "include",
    headers: {"Content-Type": "application/json", "X-Profile-Context": context.token},
    body: JSON.stringify(payload),
  })).json();
  await fetch("/graphql");
  await nativeRead("/other-graphql", body);
  await nativeRead("/graphql", {...body, query: "query ListRecords { records { id __typename } }\n"});
  await nativeRead("/graphql", {...body, variables: {unrequested: true}});
  const result = await nativeRead("/graphql", body);
  document.querySelector("#result").textContent = JSON.stringify(result.data);
})();
