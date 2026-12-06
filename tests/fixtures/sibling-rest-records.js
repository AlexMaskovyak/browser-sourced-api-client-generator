const read = async () => {
  const output = document.querySelector("#records");
  const url = new URL("/api/v1/collections/7/records?record_kind=initial", output.dataset.apiOrigin);
  const response = await fetch(url, { credentials: "include" });
  const { records } = await response.json();
  output.textContent = records.map(record => record.id).join(",");
};

void read();
