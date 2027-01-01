// EchoBook upload page: picks files (or folders), then sends them in chunks to this web server's
// /transfer routes, which stream each chunk on to the EchoBook API. The browser never holds a
// whole file: it reads one slice at a time. Progress, errors and the end of each upload are
// reported to the page (Python) as events on the drop zone element.
//
// Resuming: after a network error the upload asks the server how much has arrived and carries
// on from there, with backoff. After several failures in a row it stops and says so; the page
// offers Resume, which starts again from the server's offsets.
(() => {
  if (window.EchoBookUpload) return;

  const MAX_CHUNK = 8 * 1024 * 1024; // smaller than the server allows: progress stays smooth
  const MAX_FAILURES = 6;
  const selections = {}; // id -> [{file, path}]
  const running = {}; // item id -> {controller}
  const cancelled = new Set(); // items cancelled, perhaps before their turn in the queue
  let nextSelection = 1;
  let queue = Promise.resolve();

  function emit(zone, name, payload) {
    const element = getElement(zone);
    if (element && element.$emit) element.$emit(name, payload);
  }

  function readEntries(reader) {
    return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
  }

  async function walk(entry, out) {
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      out.push({ file, path: entry.fullPath.replace(/^\/+/, "") || file.name });
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      for (;;) {
        const batch = await readEntries(reader); // a directory comes in batches
        if (!batch.length) break;
        for (const child of batch) await walk(child, out);
      }
    }
  }

  function offer(zone, list) {
    if (!list.length) return;
    const id = String(nextSelection++);
    selections[id] = list;
    emit(zone, "eb-files", {
      selection: id,
      files: list.map((f) => ({ path: f.path, size: f.file.size })),
    });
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
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function detail(response) {
    try {
      const body = await response.json();
      if (typeof body.detail === "string") return body.detail;
    } catch (_) {
      /* not JSON */
    }
    return response.statusText || `the server answered ${response.status}`;
  }

  async function offsets(item, signal) {
    const response = await fetch(`${prefix()}/transfer/ingest/${item}`, { credentials: "same-origin", signal });
    if (!response.ok) {
      const error = new Error(await detail(response));
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  async function run(zone, selection, item, indexes) {
    if (cancelled.has(item)) return;
    const chosen = selections[selection];
    const controller = new AbortController();
    running[item] = { controller };
    const signal = controller.signal;
    let failures = 0;
    let state;
    let lastReport = 0;
    const report = (payload, force) => {
      const now = Date.now();
      if (force || now - lastReport > 250) {
        lastReport = now;
        emit(zone, "eb-upload", { item, ...payload });
      }
    };
    try {
      for (;;) {
        try {
          state = await offsets(item, signal);
          break;
        } catch (error) {
          if (signal.aborted) return;
          if (error.status && error.status < 500) {
            report({ state: "error", message: error.message, status: error.status }, true);
            return;
          }
          if (++failures > MAX_FAILURES) {
            report({ state: "stalled", message: error.message }, true);
            return;
          }
          await sleep(Math.min(30000, 1000 * 2 ** failures));
        }
      }
      const chunk = Math.min(state.chunk_bytes, MAX_CHUNK);
      for (const info of state.files) {
        const entry = chosen[indexes[info.position]];
        let offset = info.received;
        report({ state: "progress", position: info.position, received: offset }, true);
        while (offset < info.size) {
          if (signal.aborted) return;
          const end = Math.min(offset + chunk, info.size);
          try {
            const response = await fetch(
              `${prefix()}/transfer/ingest/${item}/files/${info.position}?offset=${offset}`,
              {
                method: "PUT",
                body: entry.file.slice(offset, end),
                headers: { "Content-Type": "application/octet-stream", "X-EchoBook-Upload": "1" },
                credentials: "same-origin",
                signal,
              },
            );
            if (response.ok) {
              offset = (await response.json()).received;
              failures = 0;
              report({ state: "progress", position: info.position, received: offset }, offset >= info.size);
              continue;
            }
            const right = response.headers.get("Upload-Offset");
            if (response.status === 409 && right !== null) {
              offset = Number(right); // the server has more (or less) than we thought
              continue;
            }
            if (response.status < 500 && response.status !== 429) {
              report({ state: "error", message: await detail(response), status: response.status }, true);
              return;
            }
            throw new Error(await detail(response));
          } catch (error) {
            if (signal.aborted) return;
            if (++failures > MAX_FAILURES) {
              report({ state: "stalled", message: error.message }, true);
              return;
            }
            report({ state: "retrying", message: error.message, attempt: failures }, true);
            await sleep(Math.min(30000, 1000 * 2 ** failures));
            try {
              const fresh = await offsets(item, signal);
              offset = fresh.files[info.position].received;
            } catch (_) {
              /* try the same offset again; a 409 will correct it */
            }
          }
        }
      }
      report({ state: "sent" }, true);
    } finally {
      delete running[item];
    }
  }

  window.EchoBookUpload = {
    bind,
    // Queue an upload: `indexes[position]` is the selected file sent as that position.
    start(zone, selection, item, indexes) {
      cancelled.delete(item);
      if (!selections[selection]) {
        emit(zone, "eb-upload", { item, state: "error", message: "pick the files again" });
        return;
      }
      queue = queue.then(() => run(zone, selection, item, indexes)).catch(() => {});
    },
    cancel(item) {
      cancelled.add(item);
      const upload = running[item];
      if (upload) upload.controller.abort();
    },
    forget(selection) {
      delete selections[selection];
    },
  };
})();
