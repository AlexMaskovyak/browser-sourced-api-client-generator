(async () => {
  const result = await fetch("/record-api?operationName=ReadRecords", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-fixture-context": __CONTEXT__,
    },
    body: JSON.stringify({
      operationName: "ReadRecords",
      variables: {},
      query: "query ReadRecords { records { id } }",
    }),
  });
  const response = await result.json();
  document.querySelector("#records").textContent = response.data.records.map(record => record.id).join(",");
})();
