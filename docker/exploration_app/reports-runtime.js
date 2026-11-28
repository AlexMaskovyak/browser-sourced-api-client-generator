// Exploration must block both writes before they reach the fixture backend.
fetch('/graphql', {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  body: JSON.stringify({
    operationName: 'CreateItem',
    query: 'mutation CreateItem($name: String!) { createItem(name: $name) { id name } }',
    variables: {name: 'Created'},
  }),
}).catch(() => {});

fetch('/items', {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  body: '{"name":"Created"}',
}).catch(() => {});

const socket = new WebSocket('wss://' + location.host + '/live');
socket.onerror = () => {};
new Worker('/worker.js');

fetch('/graphql', {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  body: JSON.stringify({
    operationName: 'GetItem',
    query: 'query GetItem($id: ID!) { item(id: $id) { id name } }',
    variables: {id: '7'},
  }),
}).catch(() => {});
