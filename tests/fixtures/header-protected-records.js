const read = async () => {
  const output = document.querySelector("output");
  const { apiOrigin, role } = output.dataset;
  const landing = output.id === "landing";
  const operationName = landing ? "Landing" : "ReadRecords";
  const query = landing ? "query Landing { landing }" : "query ReadRecords { records { id } }";
  const response = await fetch(`${apiOrigin}/record-api?operationName=${operationName}`, {
    method: "POST",
    credentials: "include",
    headers: {
      "content-type": "application/json",
      "apollographql-client-name": "fixture-records",
      "x-role-id": role,
      "x-fixture-trace": "browser-only",
    },
    body: JSON.stringify({ operationName, variables: {}, query }),
  });
  const { data } = await response.json();
  output.textContent = landing ? data.landing : data.records.map(record => record.id).join(",");
};

void read();
