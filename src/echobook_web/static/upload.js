// EchoBook upload page: picks files (or folders), then sends them in chunks to this web server's
// /transfer routes, which stream each chunk on to the EchoBook API. The browser never holds a
// whole file: it reads one slice at a time. Progress, errors and the end of each upload are
// reported to the page (Python) as events on the drop zone element.
//
// Nothing here may hang quietly. Every request has a time limit; a chunk that the server takes
// without its count moving, a file that can't be read or has changed, and a failure that keeps
// coming back all end as a `file-error` for that file, which the page shows with Retry and
// Remove. Passing failures (the network, a 5xx, a time-out) are retried with backoff, resuming
// from what the server has. Once every file is whole the browser finishes the upload itself
// (POST .../complete), so it finishes even if the page's own connection has dropped.
(() => {
  if (window.EchoBookUpload) return;

  const settings = {
    maxChunk: 8 * 1024 * 1024, // smaller than the server allows: progress stays smooth
    minChunk: 256 * 1024, // a chunk that times out is halved, down to this
    maxFailures: 6, // in a row, for one file, before it is an error
    backoffMs: 1000, // doubled each time, up to maxBackoffMs
    maxBackoffMs: 30000,
    stallMs: 120000, // no answer (or no bytes read) for this long: a failure, retried
  };
  const selections = {}; // id -> [{file, path}]
  const running = {}; // item id -> {controller}
  const cancelled = new Set(); // items cancelled, perhaps before their turn in the queue
  const HEADERS = { "X-EchoBook-Upload": "1" };
  let nextSelection = 1;
  let queue = Promise.resolve();

  // A failure that retrying won't fix: stop and say so.
  class Refused extends Error {
    constructor(message, status) {
      super(message);
      this.status = status || 0;
    }
  }

  // No answer within settings.stallMs.
  class Stalled extends Error {}

  function emit(zone, name, payload) {
    const element = typeof getElement === "function" ? getElement(zone) : null;
    if (element && element.$emit) element.$emit(name, payload);
  }

  function readEntries(reader) {
    return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
  }

  async function walk(entry, out) {
    if (entry.isFile) {
      try {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        out.push({ file, path: entry.fullPath.replace(/^\/+/, "") || file.name });
      } catch (error) {
        // Unreadable (often a system file): offer it with size 0, so the page leaves it out.
        out.push({ file: null, path: entry.fullPath.replace(/^\/+/, "") || entry.name });
      }
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      for (;;) {
        const batch = await readEntries(reader); // a directory comes in batches
        if (!batch.length) break;
        for (const child of batch) await walk(child, out);
      }
    }
  }

  // Offer picked files to the page. Their indexes here are the ones `start` is given back.
  function offer(zone, list) {
    if (!list.length) return null;
    const id = String(nextSelection++);
    selections[id] = list;
    emit(zone, "eb-files", {
      selection: id,
      files: list.map((f) => ({ path: f.path, size: f.file ? f.file.size : 0 })),
    });
    return id;
  }

  function bind(zone, fileInput, folderInput) {
    const area = getHtmlElement(zone);
    const files = getHtmlElement(fileInput);
    const folder = getHtmlElement(folderInput);
    if (!area || area.dataset.ebBound) return;
    area.dataset.ebBound = "1";
    area.addEventListener("dragover", (event) => {
      event.preventDefault();
      area.classList.add("eb-dragging");
    });
    area.addEventListener("dragleave", () => area.classList.remove("eb-dragging"));
    area.addEventListener("drop", async (event) => {
      event.preventDefault();
      area.classList.remove("eb-dragging");
      const items = [...(event.dataTransfer.items || [])];
      const entries = items.map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
      const list = [];
      if (entries.length) {
        for (const entry of entries) await walk(entry, list);
      } else {
        for (const file of event.dataTransfer.files) list.push({ file, path: file.name });
      }
      offer(zone, list);
    });
    files.addEventListener("change", () => {
      offer(zone, [...files.files].map((file) => ({ file, path: file.name })));
      files.value = "";
    });
    folder.addEventListener("change", () => {
      offer(zone, [...folder.files].map((file) => ({ file, path: file.webkitRelativePath || file.name })));
      folder.value = "";
    });
  }

  const prefix = () => window.path_prefix || "";
  const backoff = (n) => Math.min(settings.maxBackoffMs, settings.backoffMs * 2 ** (n - 1));

  function sleep(ms, signal) {
    return new Promise((resolve) => {
      const timer = setTimeout(done, ms);
      function done() {
        clearTimeout(timer);
        signal.removeEventListener("abort", done);
        resolve();
      }
      signal.addEventListener("abort", done);
    });
  }

  // Run `work(signal)` with a time limit: past settings.stallMs it is aborted and Stalled is
  // thrown. The outer `signal` (Cancel) aborts it too.
  async function limited(work, signal, what) {
    const controller = new AbortController();
    const stop = () => controller.abort();
    signal.addEventListener("abort", stop);
    let timedOut = false;
    let timer;
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
        reject(new Stalled(`${what}: nothing for ${Math.round(settings.stallMs / 1000)} s`));
      }, settings.stallMs);
    });
    try {
      return await Promise.race([work(controller.signal), deadline]);
    } catch (error) {
      if (timedOut && !signal.aborted) {
        throw new Stalled(`${what}: nothing for ${Math.round(settings.stallMs / 1000)} s`);
      }
      throw error;
    } finally {
      clearTimeout(timer);
      signal.removeEventListener("abort", stop);
    }
  }

  // One request to this server, answer and body both within the time limit.
  function call(url, options, signal) {
    return limited(
      async (inner) => {
        const response = await fetch(url, { credentials: "same-origin", ...options, signal: inner });
        const text = await response.text();
        let body = null;
        try {
          body = text ? JSON.parse(text) : null;
        } catch (_) {
          /* not JSON */
        }
        const detail =
          body && typeof body.detail === "string"
            ? body.detail
            : response.statusText || `the server answered ${response.status}`;
        return {
          ok: response.ok,
          status: response.status,
          offset: response.headers.get("Upload-Offset"),
          body,
          detail,
        };
      },
      signal,
      "the server didn't answer",
    );
  }

  const passing = (status) => status >= 500 || status === 408 || status === 429;

  // A request that is retried (with backoff) while its failures are passing ones.
  async function persist(item, position, signal, attempt, report) {
    let failures = 0;
    for (;;) {
      let message;
      try {
        const answer = await attempt();
        if (answer.ok) return answer;
        if (!passing(answer.status)) throw new Refused(answer.detail, answer.status);
        message = answer.detail;
      } catch (error) {
        if (signal.aborted || error instanceof Refused) throw error;
        message = error.message;
      }
      if (++failures > settings.maxFailures) throw new Refused(`gave up after ${failures} tries: ${message}`);
      report({ state: "retrying", message, attempt: failures, ...(position === null ? {} : { position }) }, true);
      await sleep(backoff(failures), signal);
      if (signal.aborted) throw new Refused("cancelled");
    }
  }

  async function offsets(item, signal, report) {
    const answer = await persist(item, null, signal, () => call(`${prefix()}/transfer/ingest/${item}`, {}, signal), report);
    return answer.body;
  }

  // Read one slice of a file, within the time limit. An unreadable file (moved, changed, or a
  // macOS resource fork the browser can't open) throws here, not somewhere silent.
  async function read(file, start, end, signal) {
    try {
      return await limited(() => file.slice(start, end).arrayBuffer(), signal, "reading the file");
    } catch (error) {
      if (signal.aborted) throw error;
      if (error instanceof Stalled) throw error;
      throw new Refused(
        `can't read the file (${error.name || "error"}${error.message ? `: ${error.message}` : ""}). ` +
          "It may have moved, changed or be a system file: remove it, or choose it again",
      );
    }
  }

  // Send one file from where the server is. Resolves when the server has every byte; throws
  // Refused (with a message for the user) when it can't get there.
  async function sendFile(item, info, entry, signal, report, state) {
    if (!entry || !entry.file) throw new Refused("this file is no longer in the chosen files: choose it again");
    if (entry.file.size !== info.size) {
      throw new Refused(`the file has changed since it was chosen (${entry.file.size} bytes, not ${info.size})`);
    }
    const url = (offset) => `${prefix()}/transfer/ingest/${item}/files/${info.position}?offset=${offset}`;
    let offset = info.received;
    let failures = 0;
    const retry = async (message) => {
      if (++failures > settings.maxFailures) throw new Refused(`gave up after ${failures} tries: ${message}`);
      report({ state: "retrying", position: info.position, message, attempt: failures }, true);
      await sleep(backoff(failures), signal);
      if (signal.aborted) throw new Refused("cancelled");
      try {
        const fresh = await call(`${prefix()}/transfer/ingest/${item}`, {}, signal);
        const row = fresh.ok && fresh.body && (fresh.body.files || []).find((f) => f.position === info.position);
        if (row) offset = row.received; // carry on from what the server has
      } catch (_) {
        /* try the same offset again; a 409 will correct it */
      }
    };
    while (offset < info.size) {
      if (signal.aborted) throw new Refused("cancelled");
      const end = Math.min(offset + state.chunk, info.size);
      let bytes;
      try {
        bytes = await read(entry.file, offset, end, signal);
      } catch (error) {
        if (error instanceof Stalled) {
          await retry(error.message);
          continue;
        }
        throw error;
      }
      if (bytes.byteLength !== end - offset) {
        throw new Refused(`read ${bytes.byteLength} of ${end - offset} bytes: the file may have changed`);
      }
      let answer;
      try {
        answer = await call(url(offset), {
          method: "PUT",
          body: bytes,
          headers: { ...HEADERS, "Content-Type": "application/octet-stream" },
        }, signal);
      } catch (error) {
        if (signal.aborted) throw error;
        if (error instanceof Stalled) state.chunk = Math.max(settings.minChunk, Math.floor(state.chunk / 2));
        await retry(error.message); // the reply may be lost even though the bytes arrived
        continue;
      }
      if (answer.ok) {
        const received = Number(answer.body && answer.body.received);
        if (!(received > offset) || received > info.size) {
          await retry(`the server took the chunk but has ${answer.body && answer.body.received} bytes`);
          continue;
        }
        offset = received;
        failures = 0;
        report({ state: "progress", position: info.position, received: offset }, offset >= info.size);
        continue;
      }
      if (answer.status === 409 && answer.offset !== null && /^\d+$/.test(answer.offset)) {
        const right = Number(answer.offset); // the server has more (or less) than we thought
        if (right === offset || right > info.size) await retry(answer.detail);
        else offset = right;
        continue;
      }
      if (!passing(answer.status)) throw new Refused(answer.detail, answer.status);
      await retry(answer.detail);
    }
  }

  async function run(zone, selection, item, indexes) {
    if (cancelled.has(item)) return;
    const chosen = selections[selection] || [];
    const controller = new AbortController();
    running[item] = { controller };
    const signal = controller.signal;
    let lastReport = 0;
    const report = (payload, force) => {
      if (signal.aborted) return;
      const now = Date.now();
      if (force || now - lastReport > 250) {
        lastReport = now;
        emit(zone, "eb-upload", { item, ...payload });
      }
    };
    try {
      let upload;
      try {
        upload = await offsets(item, signal, report);
      } catch (error) {
        if (signal.aborted) return;
        if (error.status) report({ state: "error", message: error.message, status: error.status }, true);
        else report({ state: "stalled", message: error.message }, true);
        return;
      }
      const state = { chunk: Math.max(1, Math.min(upload.chunk_bytes || settings.maxChunk, settings.maxChunk)) };
      if (upload.status === "uploading") {
        let failed = 0;
        for (const info of upload.files) {
          if (signal.aborted) return;
          report({ state: "progress", position: info.position, received: info.received }, true);
          if (info.received >= info.size) continue;
          try {
            await sendFile(item, info, chosen[indexes[info.position]], signal, report, state);
          } catch (error) {
            if (signal.aborted) return;
            if ([401, 403, 404].includes(error.status)) {
              report({ state: "error", message: error.message, status: error.status }, true);
              return; // the whole upload is gone or forbidden, not this one file
            }
            failed++;
            report({ state: "file-error", position: info.position, message: error.message, status: error.status || 0 }, true);
          }
        }
        if (failed) {
          report({ state: "incomplete", failed }, true);
          return;
        }
      }
      // Every byte is in (or it was finished before): finish it from here.
      let done;
      try {
        done = await persist(item, null, signal, () => call(`${prefix()}/transfer/ingest/${item}/complete`, { method: "POST", headers: HEADERS }, signal), report);
      } catch (error) {
        if (signal.aborted) return;
        report({ state: "error", stage: "complete", message: error.message, status: error.status || 0 }, true);
        return;
      }
      report({ state: "completed", status: done.body && done.body.status, job_id: done.body && done.body.job_id }, true);
    } catch (error) {
      // Nothing may end silently: anything unexpected is an error the page shows.
      if (!signal.aborted) report({ state: "error", message: error.message || String(error), status: error.status || 0 }, true);
    } finally {
      delete running[item];
    }
  }

  window.EchoBookUpload = {
    bind,
    offer,
    // Queue an upload: `indexes[position]` is the selected file sent as that position.
    // Returns a promise for when this upload has ended (for tests).
    start(zone, selection, item, indexes) {
      cancelled.delete(item);
      if (!selections[selection]) {
        emit(zone, "eb-upload", { item, state: "error", message: "pick the files again" });
        return Promise.resolve();
      }
      queue = queue.then(() => run(zone, selection, item, indexes)).catch(() => {});
      return queue;
    },
    cancel(item) {
      cancelled.add(item);
      const upload = running[item];
      if (upload) upload.controller.abort();
    },
    forget(selection) {
      delete selections[selection];
    },
    // Change timings (tests use short ones).
    configure(changes) {
      Object.assign(settings, changes);
    },
  };
})();
