() => {
  const links = document.querySelectorAll("a[href]:not([download])");
  const resolvedUrls = Array.from(links, link => link.href);
  return [document.URL, resolvedUrls];
}
