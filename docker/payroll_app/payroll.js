"use strict";

const content = document.getElementById("content");
const notice = document.getElementById("notice");
const dialog = document.querySelector("dialog");
let pendingExpense = null;

const api = window.payrollApi;

function element(tag, text, attributes = {}) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  for (const [name, value] of Object.entries(attributes)) result.setAttribute(name, value);
  return result;
}

function showError(error) {
  notice.textContent = error.message;
}

function showSection(title) {
  content.replaceChildren(element("h2", title));
  notice.textContent = "";
}

async function expenses(cursor) {
  const page = await api("Expenses", cursor ? {cursor} : {});
  showSection("Submitted expenses");
  const table = element("table");
  const head = element("tr");
  for (const label of ["Merchant", "Amount", "Status", "Details"]) head.append(element("th", label));
  table.append(head);
  for (const expense of page.items) {
    const row = element("tr", undefined, {"data-expense-id": expense.id});
    row.append(element("td", expense.merchant), element("td", `${expense.currency} ${expense.amount}`), element("td", expense.status));
    const details = element("td");
    details.append(element("a", "View expense " + expense.id, {href: "/expenses/" + encodeURIComponent(expense.id)}));
    row.append(details);
    table.append(row);
  }
  content.append(table);
  const next = element("button", "Next page", {type: "button"});
  next.disabled = !page.next_cursor;
  next.addEventListener("click", () => expenses(page.next_cursor).catch(showError));
  content.append(next);
}

async function expenseDetails(id) {
  const expense = await api("Expense", {id});
  showSection("Expense " + expense.id);
  const details = element("dl");
  for (const [label, field] of [
    ["Merchant", "merchant"], ["Amount", "amount"], ["Currency", "currency"],
    ["Status", "status"], ["Description", "description"], ["Receipt reference", "receipt_reference"],
  ]) details.append(element("dt", label), element("dd", expense[field]));
  content.append(details);
}

async function paystubs() {
  const page = await api("Paystubs");
  showSection("Paystubs");
  const table = element("table");
  const header = element("tr");
  for (const label of ["Paystub", "Pay date", "Gross", "Net", "Document"]) header.append(element("th", label));
  table.append(header);
  for (const paystub of page.items) {
    const row = element("tr", undefined, {"data-paystub-id": paystub.id});
    for (const value of [paystub.id, paystub.pay_date, `${paystub.currency} ${paystub.gross}`, `${paystub.currency} ${paystub.net}`]) {
      row.append(element("td", value));
    }
    const download = window.payrollDownloadLink(paystub.id, showError);
    const cell = element("td");
    cell.append(download);
    row.append(cell);
    table.append(row);
  }
  content.append(table);
}

function newExpense() {
  showSection("New expense");
  const form = element("form");
  for (const [label, name] of [["Merchant", "merchant"], ["Amount", "amount"], ["Currency", "currency"], ["Description", "description"]]) {
    const wrapper = element("label", label);
    const input = element(name === "description" ? "textarea" : "input", undefined, {name, required: "", maxlength: "500"});
    if (name === "amount") input.setAttribute("inputmode", "decimal");
    if (name === "currency") input.value = "USD";
    wrapper.append(input);
    form.append(wrapper);
  }
  form.append(element("button", "Review expense", {type: "submit"}));
  form.addEventListener("submit", event => {
    event.preventDefault();
    pendingExpense = Object.fromEntries(new FormData(form));
    const review = document.getElementById("expense-review");
    review.replaceChildren();
    for (const [name, value] of Object.entries(pendingExpense)) review.append(element("dt", name), element("dd", value));
    dialog.showModal();
  });
  content.append(form);
}

document.getElementById("cancel-submission").addEventListener("click", () => {
  pendingExpense = null;
  dialog.close();
});
dialog.addEventListener("cancel", () => { pendingExpense = null; });
document.getElementById("confirm-submission").addEventListener("click", async event => {
  if (!pendingExpense || event.currentTarget.disabled) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const expense = pendingExpense;
    const grant = await api("AuthorizeExpense", {expense, confirmed: true});
    const created = await api("SubmitExpense", {expense, confirmation_token: grant.confirmation_token});
    pendingExpense = null;
    dialog.close();
    await navigate("/expenses/" + encodeURIComponent(created.id));
    notice.textContent = "Expense submitted.";
  } catch (error) {
    dialog.close();
    pendingExpense = null;
    showError(error);
  } finally { button.disabled = false; }
});

async function renderRoute(path) {
  if (path === "/expenses") return expenses();
  if (path === "/paystubs") return paystubs();
  if (path === "/expenses/new") return newExpense();
  if (path.startsWith("/expenses/")) return expenseDetails(decodeURIComponent(path.split("/").pop()));
  showSection("Your payroll workspace");
  content.append(element("p", "Choose a section above to get started."));
}

async function navigate(path) {
  if (location.pathname !== path) history.pushState({}, "", path);
  return renderRoute(path);
}

document.addEventListener("click", event => {
  const link = event.target.closest("a");
  if (!link || !link.getAttribute("href").startsWith("/expenses") && link.getAttribute("href") !== "/paystubs") return;
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(link.getAttribute("href")).catch(showError);
});
window.addEventListener("popstate", () => renderRoute(location.pathname).catch(showError));
renderRoute(location.pathname).catch(showError);
