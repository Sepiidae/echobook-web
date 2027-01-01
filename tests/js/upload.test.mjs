// Tests for static/upload.js with Node's built-in runner (no dependencies):
//   node --test tests/js/
// The script runs as in a browser, against a fake fetch that plays the web server's /transfer
// routes. Each test must end: a hang fails it by the runner's timeout.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test, beforeEach } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../../src/echobook_web/static/upload.js", import.meta.url), "utf8");
const ZONE = 7;

let events; // what the script told the page
let server; // the fake /transfer routes
let EchoBookUpload;

function answer(status, body, headers = {}) {
  const text = body === undefined ? "" : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: { get: (name) => headers[name.toLowerCase()] ?? null },
    text: async () => text,
  };
}

// An upload on the fake server. `hooks.put(position, offset, bytes)` may return a replacement
// answer, throw, or return a promise that never settles (to play a broken connection).
function makeServer(sizes, hooks = {}) {
  const files = sizes.map((size, position) => ({ position, size, received: 0, data: new Uint8Array(size) }));
  const s = { status: "uploading", files, puts: 0, completes: 0, hooks };
  s.fetch = async (url, options = {}) => {
    const { pathname, searchParams } = new URL(url, "http://test");
    const method = options.method || "GET";
    if (options.signal && options.signal.aborted) throw new DOMException("aborted", "AbortError");
    if (method === "GET" && /^\/transfer\/ingest\/[^/]+$/.test(pathname)) {
      return answer(200, {
        status: s.status,
        chunk_bytes: 4,
        files: files.map(({ position, size, received }) => ({ position, size, received })),
      });
    }
    let m = pathname.match(/\/files\/(\d+)$/);
    if (method === "PUT" && m) {
      assert.equal(options.headers["X-EchoBook-Upload"], "1");
      s.puts++;
      const file = files[Number(m[1])];
      const offset = Number(searchParams.get("offset"));
      const bytes = new Uint8Array(options.body);
      if (hooks.put) {
        const replaced = await hooks.put(file.position, offset, bytes, options.signal);
        if (replaced) return replaced;
      }
      if (offset !== file.received) return answer(409, { detail: "wrong offset" }, { "upload-offset": String(file.received) });
      if (offset + bytes.length > file.size) return answer(422, { detail: "past the end" });
      file.data.set(bytes, offset);
      file.received = offset + bytes.length;
      if (hooks.afterPut) hooks.afterPut(file.position);
      return answer(200, { position: file.position, received: file.received });
    }
    if (method === "POST" && pathname.endsWith("/complete")) {
      assert.equal(options.headers["X-EchoBook-Upload"], "1");
      s.completes++;
      if (hooks.complete) return hooks.complete();
      const short = files.find((f) => f.received !== f.size);
      if (short) return answer(409, { detail: `${short.position} isn't whole` });
      s.status = "identifying";
      return answer(200, { status: "identifying", job_id: "job-1" });
    }
    return answer(404, { detail: "no such route" });
  };
  return s;
}

function bytesOf(text) {
  return new TextEncoder().encode(text);
}

function blob(text) {
  return new Blob([bytesOf(text)]);
}

function states() {
  return events.map((e) => e.state);
}

beforeEach(() => {
  events = [];
  const context = {
    window: {},
    console,
    setTimeout,
    clearTimeout,
    AbortController,
    DOMException,
    URL,
    Promise,
    getElement: (id) => (id === ZONE ? { $emit: (name, payload) => events.push({ name, ...payload }) } : null),
    getHtmlElement: () => null,
    fetch: (...args) => server.fetch(...args),
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  EchoBookUpload = context.window.EchoBookUpload;
  EchoBookUpload.configure({ backoffMs: 1, maxBackoffMs: 2, stallMs: 100, maxFailures: 3 });
});

function offer(list) {
  return EchoBookUpload.offer(ZONE, list.map(([path, file]) => ({ path, file })));
}

test("sends every file in chunks, then finishes the upload itself", async () => {
  server = makeServer([10, 3]);
  const selection = offer([
    ["Book/a.epub", blob("0123456789")],
    ["Book/cover.jpg", blob("abc")],
  ]);
  assert.deepEqual(JSON.parse(JSON.stringify(events[0].files)), [
    { path: "Book/a.epub", size: 10 },
    { path: "Book/cover.jpg", size: 3 },
  ]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0, 1]);
  assert.equal(new TextDecoder().decode(server.files[0].data), "0123456789");
  assert.equal(new TextDecoder().decode(server.files[1].data), "abc");
  assert.equal(server.completes, 1);
  const last = events.at(-1);
  assert.equal(last.state, "completed");
  assert.equal(last.job_id, "job-1");
});

test("files of the same name in different folders each send their own bytes", async () => {
  server = makeServer([5, 6]);
  const selection = offer([
    [".DS_Store", blob("junk")],
    ["The Martian/Book 1 - The Martian/desc.txt", blob("ebook")],
    ["The Martian/The Martian/desc.txt", blob("audio!")],
  ]);
  // The page leaves .DS_Store out, so the upload's positions map to indexes 1 and 2.
  await EchoBookUpload.start(ZONE, selection, "item-1", [1, 2]);
  assert.equal(new TextDecoder().decode(server.files[0].data), "ebook");
  assert.equal(new TextDecoder().decode(server.files[1].data), "audio!");
  assert.equal(events.at(-1).state, "completed");
});

test("a file that can't be read is an error for that file, and the others still go", async () => {
  server = makeServer([4, 3]);
  const unreadable = {
    size: 4,
    slice: () => ({
      arrayBuffer: () => Promise.reject(new DOMException("resource fork", "NotReadableError")),
    }),
  };
  const selection = offer([
    ["Book/._metadata.json", unreadable],
    ["Book/desc.txt", blob("abc")],
  ]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0, 1]);
  const error = events.find((e) => e.state === "file-error");
  assert.equal(error.position, 0);
  assert.match(error.message, /NotReadableError/);
  assert.equal(server.files[1].received, 3);
  assert.equal(events.at(-1).state, "incomplete");
  assert.equal(server.completes, 0);
});

test("a file that is empty now (or the wrong file) is an error, not an endless loop", async () => {
  // The server expects 1,285 bytes at this position, but the chosen file has none: before the
  // fix, empty slices were sent for ever and the server's count never moved.
  server = makeServer([1285]);
  const selection = offer([["Book/metadata.json", blob("")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  assert.equal(events.find((e) => e.state === "file-error").position, 0);
  assert.equal(states().at(-1), "incomplete");
  assert.equal(server.puts, 0);
});

test("a chunk the server takes without its count moving is retried, then an error", async () => {
  server = makeServer([5], {
    put: async (position) => answer(200, { position, received: 0 }), // a zero-length write
  });
  const selection = offer([["a.epub", blob("hello")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  assert.ok(states().includes("retrying"));
  const error = events.find((e) => e.state === "file-error");
  assert.match(error.message, /gave up/);
  assert.equal(server.completes, 0);
});

test("a lost reply is resumed from what the server has", async () => {
  let lost = false;
  server = makeServer([10], {
    afterPut: () => {
      if (!lost) {
        lost = true;
        throw new TypeError("Failed to fetch"); // the bytes arrived, the answer didn't
      }
    },
  });
  const selection = offer([["a.epub", blob("0123456789")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  assert.ok(lost);
  assert.ok(states().includes("retrying"));
  assert.equal(new TextDecoder().decode(server.files[0].data), "0123456789");
  assert.equal(server.completes, 1);
  assert.equal(states().at(-1), "completed");
});

test("a request that never answers times out and is retried", async () => {
  let hung = 0;
  server = makeServer([3], {
    put: (position, offset, bytes, signal) => {
      if (hung++ === 0) {
        return new Promise((_, reject) => signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
      }
      return null;
    },
  });
  const selection = offer([["a.epub", blob("abc")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  const retrying = events.find((e) => e.state === "retrying");
  assert.match(retrying.message, /nothing for/);
  assert.equal(states().at(-1), "completed");
});

test("a failure to finish is shown, with the stage", async () => {
  server = makeServer([3], { complete: () => answer(413, { detail: "no room left" }) });
  const selection = offer([["a.epub", blob("abc")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  const last = events.at(-1);
  assert.equal(last.state, "error");
  assert.equal(last.stage, "complete");
  assert.equal(last.status, 413);
});

test("an upload already fully sent is just finished", async () => {
  server = makeServer([3]);
  server.files[0].received = 3;
  const selection = offer([["a.epub", blob("abc")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  assert.equal(server.puts, 0);
  assert.equal(server.completes, 1);
  assert.equal(states().at(-1), "completed");
});

test("a refused chunk is an error for the file", async () => {
  server = makeServer([3], { put: async () => answer(413, { detail: "too big" }) });
  const selection = offer([["a.epub", blob("abc")]]);
  await EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  const error = events.find((e) => e.state === "file-error");
  assert.equal(error.status, 413);
  assert.equal(states().at(-1), "incomplete");
});

test("cancelling stops the upload quietly", async () => {
  server = makeServer([3], {
    put: (position, offset, bytes, signal) =>
      new Promise((_, reject) => signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")))),
  });
  EchoBookUpload.configure({ stallMs: 10000 });
  const selection = offer([["a.epub", blob("abc")]]);
  const done = EchoBookUpload.start(ZONE, selection, "item-1", [0]);
  setTimeout(() => EchoBookUpload.cancel("item-1"), 20);
  await done;
  assert.equal(server.completes, 0);
  assert.ok(!states().includes("error") && !states().includes("file-error"));
});
