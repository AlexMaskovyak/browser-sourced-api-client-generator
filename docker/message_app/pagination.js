let nextCursor = null;
const nextButton = document.querySelector("#next-page");

/** Fetch a real page and enable Next only when the server returns a cursor. */
async function loadMessages(cursor) {
  nextButton.disabled = true;
  const query = cursor === undefined ? "" : `?${new URLSearchParams({ cursor })}`;
  const response = await fetch(`/messages${query}`);
  if (!response.ok) throw new Error("Messages unavailable");
  const page = await response.json();
  document.querySelector("#messages").replaceChildren(...page.items.map(message => {
    const item = document.createElement("li");
    item.textContent = `${message.subject} from ${message.sender.name}`;
    return item;
  }));
  nextCursor = page.next_cursor;
  nextButton.disabled = nextCursor === null;
}

/** Expose whether the page's own handler received a real browser input event. */
function nextPageClicked(event) {
  console.info(`fixture-next-click:${event.isTrusted ? "trusted" : "untrusted"}`);
  loadMessages(nextCursor);
}

nextButton.addEventListener("click", nextPageClicked);
loadMessages();
