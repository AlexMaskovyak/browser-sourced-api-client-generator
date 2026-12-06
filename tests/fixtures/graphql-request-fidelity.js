const statusQuery = `query  ReadStatus {
  status
}
`;

const recordQuery = `query  FindRecord($id: ID!, $limit: Int!) {
  result(id: $id, limit: $limit) { ...ZRecord }
}

fragment ZRecord on Record { id   ...AName }
fragment AName on Record { name }
`;

async function read(operationName, variables, query) {
  const response = await fetch("/graphql", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ operationName, variables, query }),
  });
  document.querySelector("#result").textContent = JSON.stringify(await response.json());
}

document.querySelector("#read-status").addEventListener("click", () => read("ReadStatus", {}, statusQuery));
document.querySelector("#read-record").addEventListener("click", () => read("FindRecord", { id: "captured-variable-marker", limit: 2 }, recordQuery));
