(async () => {
  const endpoint = "/record-api?operationName=ReadRecords";
  const headers = {
    "content-type": "application/json",
    "x-fixture-context": __CONTEXT__,
  };
  if (__ATTEMPT_WRITE__) {
    try {
      await fetch(endpoint, {
        method: "POST",
        headers,
        body: JSON.stringify({
          operationName: "UpdateRecord",
          variables: {},
          query: "mutation UpdateRecord { updateRecord { id } }",
        }),
      });
    } catch {
      // A client that blocks the incidental write can still let the view read.
    }
  }
  const result = await fetch(endpoint, {
    method: "POST",
    headers,
    body: JSON.stringify({
      operationName: "ReadRecords",
      variables: {},
      query: "query ReadRecords { records { id } }",
    }),
  });
  const response = await result.json();
  document.querySelector("#records").textContent = response.data.records.map(record => record.id).join(",");
})();
