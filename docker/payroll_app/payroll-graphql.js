"use strict";

const documents = {
  Expenses: `query Expenses($cursor: String) {
    expenses(cursor: $cursor) { items { id status merchant amount currency } next_cursor }
  }`,
  Expense: `query Expense($id: ID!) {
    expense(id: $id) { id status merchant amount currency description receipt_reference }
  }`,
  Paystubs: `query Paystubs { paystubs { items { id pay_date gross net currency } } }`,
  PaystubDownload: `query PaystubDownload($id: ID!) { paystubDownload(id: $id) { url } }`,
  AuthorizeExpense: `mutation AuthorizeExpense($expense: ExpenseInput!, $confirmed: Boolean!) {
    authorizeExpense(expense: $expense, confirmed: $confirmed) { confirmation_token }
  }`,
  SubmitExpense: `mutation SubmitExpense($expense: ExpenseInput!, $confirmation_token: String) {
    submitExpense(expense: $expense, confirmation_token: $confirmation_token) {
      id status merchant amount currency description receipt_reference
    }
  }`,
};

window.payrollApi = async function(operation, variables = {}) {
    const payload = await request("/graphql", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({operationName: operation, query: documents[operation], variables}),
    });
    if (payload.errors) throw new Error(payload.errors[0].message);
    const fields = {
      Expenses: "expenses", Expense: "expense", Paystubs: "paystubs",
      PaystubDownload: "paystubDownload", AuthorizeExpense: "authorizeExpense", SubmitExpense: "submitExpense",
    };
    return payload.data[fields[operation]];
};

async function request(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed. Sign in and try again.");
  return payload;
}


window.payrollDownloadLink = function(id, onError) {
  const link = document.createElement("a");
  link.textContent = "Download PDF";
  link.href = "#download-" + encodeURIComponent(id);
  link.addEventListener("click", async event => {
    event.preventDefault();
    try {
      const result = await window.payrollApi("PaystubDownload", {id});
      window.location.assign(result.url);
    } catch (error) { onError(error); }
  });
  return link;
};
