fetch('/items', {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  body: '{"name":"Created"}',
}).catch(() => {});
