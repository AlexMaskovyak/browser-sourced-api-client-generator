"use strict";

window.payrollApi = async function(operation, variables = {}) {
  if (operation === "Expenses") {
    const query = variables.cursor ? "?cursor=" + encodeURIComponent(variables.cursor) : "";
    return request("/api/expenses" + query);
  }
  if (operation === "Expense") return request("/api/expenses/" + encodeURIComponent(variables.id));
  if (operation === "Paystubs") return request("/api/paystubs");
  const path = operation === "AuthorizeExpense" ? "/api/expense-authorizations" : "/api/expenses";
  return request(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(variables)});
};


async function request(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed. Sign in and try again.");
  return payload;
}


window.payrollDownloadLink = function(id) {
  const link = document.createElement("a");
  link.textContent = "Download PDF";
  link.href = `/api/paystubs/${encodeURIComponent(id)}/pdf`;
  return link;
};
