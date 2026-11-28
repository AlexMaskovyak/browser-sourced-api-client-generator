() => {
  // Read both the document URL and its resolved links from the same page snapshot.
  const links = document.querySelectorAll("a[href]:not([download])");
  const resolvedUrls = Array.from(links, link => link.href);
  return [document.URL, resolvedUrls];
}
