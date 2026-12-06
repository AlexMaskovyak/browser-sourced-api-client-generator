function (method, argument) {
  if (method !== "create") return this[method](argument);
  const nativeFetch = globalThis.fetch.bind(globalThis);
  const originalDocument = document;
  const originalOrigin = location.origin;
  const controller = new AbortController();
  let state = { pending: true };
  let started = false;

  async function read(request) {
    let timer;
    let reader;
    try {
      if (document !== originalDocument || location.origin !== originalOrigin) {
        state = { error: "document_changed" };
        return;
      }
      timer = setTimeout(() => controller.abort(), request.timeoutMilliseconds);
      const options = {
        method: request.method,
        headers: request.headers,
        credentials: "include",
        mode: "cors",
        redirect: "error",
        signal: controller.signal,
        keepalive: false,
      };
      if (request.body !== null) {
        const decoded = atob(request.body);
        options.body = Uint8Array.from(decoded, (character) => character.charCodeAt(0));
      }
      const response = await nativeFetch(request.url, options);
      if (response.type === "opaque" || response.type === "opaqueredirect") {
        state = { error: "fetch_failed" };
        return;
      }
      const chunks = [];
      let size = 0;
      if (response.body) {
        reader = response.body.getReader();
        while (true) {
          const chunk = await reader.read();
          if (chunk.done) break;
          size += chunk.value.byteLength;
          if (size > request.maxResponseBytes) {
            controller.abort();
            await reader.cancel();
            state = { error: "response_too_large" };
            return;
          }
          chunks.push(chunk.value);
        }
      }
      let binary = "";
      for (const chunk of chunks) {
        for (let offset = 0; offset < chunk.length; offset += 8192) {
          binary += String.fromCharCode(...chunk.subarray(offset, offset + 8192));
        }
      }
      state = {
        status: response.status,
        headers: Array.from(response.headers.entries()),
        body: btoa(binary),
      };
    } catch (_) {
      state = { error: "fetch_failed" };
    } finally {
      clearTimeout(timer);
      if (reader) reader.releaseLock();
    }
  }

  return {
    context() {
      return { origin: location.origin };
    },
    start(request) {
      if (started) throw new Error("Read already started");
      started = true;
      read(request);
      return true;
    },
    poll() {
      return state;
    },
    cancel() {
      controller.abort();
    },
  };
}
