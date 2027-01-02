// EchoBook reader: the parts with no DOM, shared by the reader, the audio player and their tests
// (tests/js/reader-core.test.mjs).
//
// - Timeline: the audio files of a book played as one timeline (global milliseconds), with every
//   file's chapters placed on it.
// - SyncIndex: read-along. The server's sync map (GET /books/{id}/sync) is a list of anchors
//   pairing a point in the audio with a place in the text; this finds the anchor playing at a
//   given time, and the anchor for a place in the text (to seek the audio when text is tapped).
// - Locators: positions in the server's format (see LOCATOR_TYPES), built from and turned back
//   into what a view shows (a page of a chapter, a page of a PDF or comic, a time in a file).
// - ProgressSaver: saves the position to the server, debounced, with the "stale write" (409)
//   answer handed to the page to decide.
// - resolvePath / entryUrl: paths inside an EPUB or CBZ, and the web server's route to them.
(function (root) {
  "use strict";

  const LOCATOR_TYPES = ["epub", "pdf", "comic", "audio"];

  function clamp(value, low, high) {
    return Math.min(high, Math.max(low, value));
  }

  // First index in the sorted array `keys` whose value is > target, minus one: the last entry
  // at or before `target` (or -1).
  function lastAtOrBefore(keys, target) {
    let low = 0;
    let high = keys.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      if (keys[mid] <= target) low = mid + 1;
      else high = mid;
    }
    return low - 1;
  }

  // -- the audio timeline --------------------------------------------------------------------

  // A track is a book file (MP3, M4B...) or, for EPUB 3 Media Overlays, an audio entry inside
  // the EPUB: {file_id, entry}. Its key tells them apart.
  function trackKey(ref) {
    if (ref === null || ref === undefined) return "";
    if (typeof ref === "string") return ref;
    return ref.entry ? `${ref.file_id}|${ref.entry}` : String(ref.file_id);
  }

  // `tracks`: [{file_id, entry?, duration_ms, name, chapters: [{title, start, end}] (seconds,
  // in the file)}], in playing order.
  class Timeline {
    constructor(tracks) {
      this.tracks = [];
      let offset = 0;
      for (const track of tracks || []) {
        const duration = Math.max(0, Number(track.duration_ms) || 0);
        this.tracks.push({ ...track, key: trackKey(track), offset, duration_ms: duration });
        offset += duration;
      }
      this.duration = offset;
      this.offsets = this.tracks.map((t) => t.offset);
      this.chapters = this._chapters();
      this.chapterStarts = this.chapters.map((c) => c.start_ms);
    }

    get length() {
      return this.tracks.length;
    }

    indexOf(ref) {
      const wanted = trackKey(ref);
      return this.tracks.findIndex((t) => t.key === wanted);
    }

    // Global ms -> {index, file_id, ms} (ms within that file). Past the end is the end of the
    // last file; before the start is the start of the first.
    locate(globalMs) {
      if (!this.tracks.length) return null;
      const at = clamp(Number(globalMs) || 0, 0, this.duration);
      // A time exactly on a boundary belongs to the next file (the last with that offset).
      const index = Math.max(0, lastAtOrBefore(this.offsets, at));
      const track = this.tracks[index];
      return { index, track, file_id: track.file_id, ms: clamp(at - track.offset, 0, track.duration_ms) };
    }

    // (track, ms in it) -> global ms, or null for a track that isn't on the timeline. `ref` is
    // a file id, a track key, or {file_id, entry}.
    globalOf(ref, ms) {
      const index = this.indexOf(ref);
      if (index < 0) return null;
      const track = this.tracks[index];
      return track.offset + clamp(Number(ms) || 0, 0, track.duration_ms);
    }

    // Every chapter on the global timeline. A file without chapters is one chapter (named after
    // the file) when there are several files.
    _chapters() {
      const out = [];
      for (const [index, track] of this.tracks.entries()) {
        const own = (track.chapters || []).filter((c) => c && c.start !== undefined);
        if (own.length) {
          for (const chapter of own) {
            const start = track.offset + clamp(Number(chapter.start) * 1000, 0, track.duration_ms);
            out.push({ title: String(chapter.title || "Chapter"), start_ms: start, track: index });
          }
        } else if (this.tracks.length > 1) {
          out.push({ title: String(track.name || `Part ${index + 1}`), start_ms: track.offset, track: index });
        }
      }
      out.sort((a, b) => a.start_ms - b.start_ms);
      for (const [i, chapter] of out.entries()) {
        chapter.index = i;
        chapter.end_ms = i + 1 < out.length ? out[i + 1].start_ms : this.duration;
      }
      return out;
    }

    // The chapter playing at `globalMs` (-1 before the first).
    chapterAt(globalMs) {
      return lastAtOrBefore(this.chapterStarts, globalMs);
    }
  }

  // -- read-along ----------------------------------------------------------------------------

  // `anchors`: [{audio: {file_id, ms}, text: {file_id, href, fragment?, char?} | {file_id, page}}]
  // A map keyed by the text place (see textKey) finds the anchor for tapped text.
  function textKey(text) {
    if (!text) return "";
    if (text.page !== undefined && text.page !== null) return `page:${text.page}`;
    return `${text.href || ""}#${text.fragment || ""}`;
  }

  class SyncIndex {
    constructor(anchors, timeline) {
      const placed = [];
      for (const anchor of anchors || []) {
        if (!anchor || !anchor.audio || !anchor.text) continue;
        const at = timeline.globalOf(anchor.audio, anchor.audio.ms);
        if (at === null) continue;
        placed.push({ ...anchor, at });
      }
      // Stable: anchors at the same time keep the server's order.
      this.anchors = placed.map((a, i) => [a, i]).sort((x, y) => x[0].at - y[0].at || x[1] - y[1]).map((x) => x[0]);
      this.times = this.anchors.map((a) => a.at);
      this.byText = new Map();
      this.byHref = new Map();
      for (const [i, anchor] of this.anchors.entries()) {
        const key = textKey(anchor.text);
        if (!this.byText.has(key)) this.byText.set(key, i);
        if (anchor.text.href !== undefined) {
          const list = this.byHref.get(anchor.text.href) || [];
          list.push(i);
          this.byHref.set(anchor.text.href, list);
        }
      }
    }

    get size() {
      return this.anchors.length;
    }

    // The anchor playing at `globalMs`: {index, anchor, start, end}, or null before the first.
    at(globalMs) {
      const index = lastAtOrBefore(this.times, globalMs);
      if (index < 0) return null;
      const anchor = this.anchors[index];
      const next = this.anchors[index + 1];
      const end = anchor.audio.end_ms !== undefined && anchor.audio.end_ms !== null
        ? anchor.at + (anchor.audio.end_ms - anchor.audio.ms)
        : next ? next.at : Infinity;
      return { index, anchor, start: anchor.at, end };
    }

    // The anchor for a place in the text: exact (href + fragment, or page) first; otherwise,
    // given a character offset, the last anchor of that href at or before it.
    forText(text) {
      const exact = this.byText.get(textKey(text));
      if (exact !== undefined) return this.anchors[exact];
      if (text && text.href !== undefined && text.char !== undefined && text.char !== null) {
        const list = (this.byHref.get(text.href) || []).filter(
          (i) => this.anchors[i].text.char !== undefined && this.anchors[i].text.char !== null,
        );
        let best = null;
        for (const i of list) {
          if (this.anchors[i].text.char <= text.char) best = this.anchors[i];
        }
        if (best) return best;
        if (list.length) return this.anchors[list[0]];
      }
      if (text && text.href !== undefined) {
        const list = this.byHref.get(text.href);
        if (list && list.length) return this.anchors[list[0]];
      }
      return null;
    }
  }

  // -- locators ------------------------------------------------------------------------------

  // A position in a chapter of an EPUB: `page` of `pages` in spine item `spineIndex` of
  // `spineLength`. `char` (characters of text before the first one shown) is what the native
  // clients use; progression is for everyone else.
  function epubLocator({ href, page = 0, pages = 1, spineIndex = 0, spineLength = 1, fragment, char }) {
    const count = Math.max(1, pages);
    const progression = count <= 1 ? 0 : clamp(page / count, 0, 1);
    const total = clamp((spineIndex + progression) / Math.max(1, spineLength), 0, 1);
    const locator = { type: "epub", href, progression: round(progression), total_progression: round(total) };
    if (fragment) locator.fragment = fragment;
    if (char !== undefined && char !== null) locator.char = Math.max(0, Math.floor(char));
    return locator;
  }

  // The page of a chapter (laid out in `pages` pages) that a locator's progression falls on.
  function epubPage(locator, pages) {
    const count = Math.max(1, pages);
    const progression = clamp(Number(locator && locator.progression) || 0, 0, 1);
    return clamp(Math.floor(progression * count + 1e-9), 0, count - 1);
  }

  function pageLocator(type, page, pages) {
    const count = Math.max(1, pages || 1);
    const number = clamp(Math.floor(page) || 1, 1, count);
    return { type, page: number, total_progression: round(count <= 1 ? 0 : (number - 1) / (count - 1)) };
  }

  // `track`: a file id or {file_id, entry}.
  function audioLocator(track, ms, timeline) {
    const ref = typeof track === "string" ? { file_id: track } : track;
    const locator = { type: "audio", file_id: ref.file_id, ms: Math.max(0, Math.round(ms)) };
    if (ref.entry) locator.entry = ref.entry;
    if (timeline && timeline.duration) {
      const at = timeline.globalOf(ref, locator.ms);
      if (at !== null) locator.total_progression = round(at / timeline.duration);
    }
    return locator;
  }

  // Tracks for a book's audio: its audio files, or (with none) the Media Overlay audio inside
  // its EPUB named by the sync map, each as long as its last clip. `nameOf(text)` may name a
  // track after the text its first clip reads (e.g. the chapter's title).
  function tracksOf(files, sync, nameOf) {
    if (files && files.length) return files;
    if (!sync || !Array.isArray(sync.anchors)) return [];
    const order = [];
    const ends = new Map();
    const firstText = new Map();
    for (const ref of sync.tracks || []) {
      const key = trackKey(ref);
      if (!ends.has(key)) order.push({ file_id: ref.file_id, entry: ref.entry || undefined });
      ends.set(key, ends.get(key) || 0);
    }
    for (const anchor of sync.anchors) {
      if (!anchor || !anchor.audio) continue;
      const key = trackKey(anchor.audio);
      if (!ends.has(key)) {
        order.push({ file_id: anchor.audio.file_id, entry: anchor.audio.entry || undefined });
        ends.set(key, 0);
      }
      if (!firstText.has(key)) firstText.set(key, anchor.text);
      const end = Number(anchor.audio.end_ms ?? anchor.audio.ms) || 0;
      if (end > ends.get(key)) ends.set(key, end);
    }
    return order.map((ref, i) => ({
      ...ref,
      duration_ms: ends.get(trackKey(ref)),
      name: (nameOf && nameOf(firstText.get(trackKey(ref)))) || `Part ${i + 1}`,
      chapters: [],
    }));
  }

  function percentOf(locator) {
    if (!locator) return 0;
    if (typeof locator.total_progression === "number") return clamp(locator.total_progression, 0, 1);
    return 0;
  }

  function validLocator(locator) {
    return !!locator && typeof locator === "object" && LOCATOR_TYPES.includes(locator.type);
  }

  function round(value) {
    return Math.round(value * 1e6) / 1e6;
  }

  // -- saving progress -----------------------------------------------------------------------

  // Saves {file_id, locator, percent} with `send(body)`, which resolves to {status, body}.
  //  - update(position): save soon: `delay` ms after the last change, and at least every
  //    `maxWait` ms while changes keep coming (audio playing).
  //  - flush({keepalive}): save now (pause, page hide, close).
  //  - A 409 answer means another device saved since this one last read: `onConflict(current)`
  //    is called with the server's position and saving stops until resolve("theirs" | "mine").
  // The server decides what is stale from `base_updated_at`: the updated_at this device last
  // saw. Only one request is in flight at a time.
  class ProgressSaver {
    constructor(options) {
      this.send = options.send;
      this.delay = options.delay ?? 2000;
      this.maxWait = options.maxWait ?? 15000;
      this.onConflict = options.onConflict || (() => {});
      this.onSaved = options.onSaved || (() => {});
      this.onError = options.onError || (() => {});
      this.now = options.now || (() => Date.now());
      this.setTimer = options.setTimeout || ((fn, ms) => setTimeout(fn, ms));
      this.clearTimer = options.clearTimeout || ((id) => clearTimeout(id));
      this.base = null; // updated_at of the last position this device read or wrote
      this.pending = null; // position waiting to be saved
      this.saved = null; // key of the last position saved
      this.timer = null;
      this.since = null; // when the oldest unsaved change was made
      this.inFlight = null;
      this.conflict = null; // the server's position while a 409 waits for an answer
      this.controller = null; // aborts the save in flight
    }

    // The server's position, read on opening (or chosen after a conflict).
    adopt(progress) {
      this.base = progress && progress.updated_at ? progress.updated_at : this.base;
      if (progress && progress.locator) this.saved = key(progress);
    }

    update(position) {
      if (!position || !validLocator(position.locator)) return;
      if (key(position) === this.saved && !this.pending) return;
      this.pending = position;
      if (this.conflict) return;
      const now = this.now();
      if (this.since === null) this.since = now;
      if (this.timer !== null) this.clearTimer(this.timer);
      this.timer = null;
      if (now - this.since >= this.maxWait) {
        this.flush();
        return;
      }
      const wait = Math.min(this.delay, this.maxWait - (now - this.since));
      this.timer = this.setTimer(() => {
        this.timer = null;
        this.flush();
      }, wait);
    }

    // The page is going away: save `position` (or what is waiting) at once, as keepalive.
    leave(position) {
      if (position && validLocator(position.locator) && (this.pending || key(position) !== this.saved)) {
        this.pending = position;
      }
      return this.flush({ keepalive: true });
    }

    // Save now. Normally after the save in flight (so it builds on that answer); but with
    // `keepalive` (the page is going away and may be frozen at any moment) at once: the save
    // in flight, which holds an older position, is aborted rather than waited for.
    async flush(options = {}) {
      if (this.timer !== null) {
        this.clearTimer(this.timer);
        this.timer = null;
      }
      if (this.conflict || !this.pending) return this.inFlight;
      if (this.inFlight && !options.keepalive) {
        await this.inFlight.catch(() => {});
        return this.flush(options);
      }
      if (this.inFlight && this.controller) this.controller.abort();
      const position = this.pending;
      this.pending = null;
      this.since = null;
      const body = {
        file_id: position.file_id,
        locator: position.locator,
        percent: round(clamp(Number(position.percent ?? percentOf(position.locator)) || 0, 0, 1)),
        base_updated_at: this.base,
        ...(position.extra || {}),
      };
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      this.controller = controller;
      const sendOptions = { ...options };
      if (controller) sendOptions.signal = controller.signal;
      const mine = (async () => {
        let answer;
        try {
          answer = await this.send(body, sendOptions);
        } catch (error) {
          if (controller && controller.signal.aborted) return; // replaced by a newer save
          if (!this.pending) this.pending = position; // try again with the next change
          this.onError(error);
          return;
        }
        if (controller && controller.signal.aborted) return;
        if (answer.status >= 200 && answer.status < 300) {
          this.saved = key(position);
          if (answer.body && answer.body.updated_at) this.base = answer.body.updated_at;
          this.onSaved(answer.body);
        } else if (answer.status === 409) {
          this.conflict = { position, current: conflictBody(answer.body) };
          this.onConflict(this.conflict.current);
        } else {
          if (!this.pending && answer.status >= 500) this.pending = position;
          this.onError(Object.assign(new Error(detailOf(answer.body) || `HTTP ${answer.status}`), { status: answer.status }));
        }
      })();
      this.inFlight = mine;
      try {
        await mine;
      } finally {
        if (this.inFlight === mine) this.inFlight = null;
        if (this.controller === controller) this.controller = null;
      }
    }

    // After a conflict: "theirs" takes the server's position (the caller moves there); "mine"
    // keeps this device's and saves it over the other.
    async resolve(choice) {
      const conflict = this.conflict;
      if (!conflict) return null;
      this.conflict = null;
      if (conflict.current && conflict.current.updated_at) this.base = conflict.current.updated_at;
      if (choice === "theirs") {
        this.pending = null;
        this.saved = conflict.current ? key(conflict.current) : this.saved;
        return conflict.current;
      }
      if (!this.pending) this.pending = conflict.position;
      await this.flush();
      return null;
    }
  }

  function key(position) {
    return JSON.stringify([position.file_id || null, position.locator || null]);
  }

  // The server's current position in a 409 answer: the body itself, or under `current` or
  // `detail`.
  function conflictBody(body) {
    if (!body || typeof body !== "object") return null;
    for (const candidate of [body.current, body.detail && body.detail.current, body.detail, body]) {
      if (candidate && typeof candidate === "object" && candidate.locator) return candidate;
    }
    return null;
  }

  function detailOf(body) {
    if (!body) return "";
    if (typeof body.detail === "string") return body.detail;
    if (body.detail && typeof body.detail.message === "string") return body.detail.message;
    return "";
  }

  // -- paths inside an archive ---------------------------------------------------------------

  // `relative` as seen from the entry `base` (e.g. "OEBPS/text/ch1.xhtml" + "../images/a.jpg"
  // -> "OEBPS/images/a.jpg"). The fragment and query are dropped; null for anything that
  // leaves the archive (a scheme, or ".." above the top).
  function resolvePath(base, relative) {
    if (relative === undefined || relative === null) return null;
    let target = String(relative).trim();
    if (/^[a-z][a-z0-9+.-]*:/i.test(target) || target.startsWith("//")) return null;
    target = target.split("#")[0].split("?")[0];
    try {
      target = decodeURIComponent(target);
    } catch (error) {
      return null;
    }
    const parts = target.startsWith("/") ? [] : String(base || "").split("/").slice(0, -1);
    for (const part of target.split("/")) {
      if (part === "" || part === ".") continue;
      if (part === "..") {
        if (!parts.length) return null;
        parts.pop();
      } else {
        parts.push(part);
      }
    }
    return parts.join("/");
  }

  function fragmentOf(relative) {
    const at = String(relative || "").indexOf("#");
    return at < 0 ? "" : decodeURIComponent(String(relative).slice(at + 1));
  }

  function entryUrl(bookId, fileId, path) {
    const encoded = String(path).split("/").map(encodeURIComponent).join("/");
    return `/media/books/${bookId}/files/${fileId}/entries/${encoded}`;
  }

  function clock(ms) {
    const total = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const two = (n) => String(n).padStart(2, "0");
    return h ? `${h}:${two(m)}:${two(s)}` : `${m}:${two(s)}`;
  }

  root.EchoBookCore = {
    LOCATOR_TYPES,
    trackKey,
    tracksOf,
    Timeline,
    SyncIndex,
    textKey,
    epubLocator,
    epubPage,
    pageLocator,
    audioLocator,
    percentOf,
    validLocator,
    ProgressSaver,
    conflictBody,
    resolvePath,
    fragmentOf,
    entryUrl,
    clock,
    clamp,
  };
})(typeof window !== "undefined" ? window : globalThis);
