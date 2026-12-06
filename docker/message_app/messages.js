/** Fetch the protected message so the dashboard displays data from the backend. */
async function loadMessage() {
  const subject = document.querySelector("#subject");
  try {
    const parameters = new URLSearchParams({ [subject.dataset.queryParameter]: "m1" });
    const response = await fetch(`${subject.dataset.messagePath}?${parameters}`);
    if (!response.ok) throw new Error("Message unavailable");
    const message = await response.json();
    subject.textContent = message.subject;
  } catch {
    subject.textContent = "Message unavailable";
  }
}

loadMessage();
