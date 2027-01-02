// EchoBook reader page (/read/{book_id}) and the audio bar on the book page: starts the view
// for the book's file (EPUB, PDF or comic) and/or the audio player, resumes from the server's
// position, saves progress, follows the audio (read-along), and handles keys and touch.
//
// The page (Python, pages/reader.py) draws the controls and calls in here; this reports back
// with NiceGUI events (emitEvent):
//   eb-ready {toc}            the book is open; its table of contents
//   eb-position {label, percent, page, pages}
//   eb-conflict {device_name, percent, locator}   another device saved since this one read
//   eb-mark {kind, file_id, locator, end_locator, text, label}   add a bookmark or highlight
//   eb-search [{label, snippet, locator}]
//   eb-error {message}
// Progress goes straight from the browser to this web server's /reading route (so it is saved
// even as the page closes), which uses the session's own token.
(function (root) {
  "use strict";
  if (root.EchoBookReader) return;
  const core = root.EchoBookCore;
  const SETTINGS_KEY = "echobook.reader";
  const DEFAULTS = { theme: "light", size: 100, family: "book", flow: "paginated", fit: "page", spread: false, rtl: false, follow: true };

  function emit(name, payload) {
    if (typeof root.emitEvent === "function") root.emitEvent(name, payload);
  }

  function loadSettings() {
    try {
      return { ...DEFAULTS, ...JSON.parse(root.localStorage.getItem(SETTINGS_KEY) || "{}") };
    } catch (error) {
      return { ...DEFAULTS };
    }
  }

  function saveSettings(settings) {
    try {
      root.localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
    } catch (error) {
      // Private browsing: settings last for this page only.
    }
  }

  function progressUrl(bookId) {
    return `${root.path_prefix || ""}/reading/books/${bookId}/progress`;
  }

  async function sendProgress(bookId, body, options = {}) {
    const response = await fetch(progressUrl(bookId), {
      method: "PUT",
      credentials: "same-origin",
      keepalive: !!options.keepalive,
      signal: options.signal,
      headers: { "Content-Type": "application/json", "X-EchoBook-Reader": "1" },
      body: JSON.stringify(body),
    });
    let parsed = null;
    try {
      parsed = await response.json();
    } catch (error) {
      parsed = null;
    }
    return { status: response.status, body: parsed };
  }

  class Reader {
    constructor(config) {
      this.config = config;
      this.bookId = config.book_id;
      this.settings = loadSettings();
      this.view = null;
      this.player = null;
      this.sync = null;
      this.lastAnchor = null;
      this.activity = config.mode === "listen" ? "listen" : "read"; // what the user did last
      this.viewFile = config.view ? config.view.file_id : null;
      this.area = document.querySelector('[data-eb="content"]');
      this.location = document.querySelector('[data-eb="location"]');
    }

    async start() {
      const config = this.config;
      this.saver = new core.ProgressSaver({
        send: (body, options) => sendProgress(this.bookId, body, options),
        onConflict: (current) => emit("eb-conflict", {
          device_name: (current && (current.device_name || current.device)) || "another device",
          percent: current ? current.percent : null,
          locator: current ? current.locator : null,
        }),
        onError: (error) => {
          if (error && error.status === 401) emit("eb-error", { message: "Signed out: your place isn't being saved. Sign in again." });
        },
      });
      this.fit();
      root.addEventListener("resize", () => this.fit());
      const bar = document.querySelector('[data-eb="bar"]');
      if (bar && typeof ResizeObserver !== "undefined") new ResizeObserver(() => this.fit()).observe(bar);
      if (config.view) {
        try {
          await this.openView(config.view);
        } catch (error) {
          emit("eb-error", { message: `This book can't be shown: ${error.message || error}` });
          this.view = null;
        }
      }
      const audio = document.querySelector('[data-eb="audio"]');
      const tracks = core.tracksOf(config.tracks, config.sync, (text) => this.titleOf(text));
      if (tracks.length && audio) {
        this.player = new root.EchoBookPlayer.Player({
          audio,
          tracks,
          urlOf: (track) => (root.path_prefix || "") + (track.entry
            ? core.entryUrl(this.bookId, track.file_id, track.entry)
            : `/media/books/${this.bookId}/files/${track.file_id}`),
          storage: root.localStorage,
        });
        const bar = document.querySelector('[data-eb="bar"]');
        if (bar) root.EchoBookPlayer.bindControls(this.player, bar, { title: config.title, artist: config.artist, artwork: config.artwork });
        this.player.on((kind) => this.heard(kind));
      }
      if (this.player && config.sync && config.sync.anchors) {
        this.sync = new core.SyncIndex(config.sync.anchors, this.player.timeline);
        if (!this.sync.size) this.sync = null;
      }
      this.fit();
      this.keys();
      this.lifecycle();
      await this.resume(config.progress);
      if (config.mode === "listen" && this.player) this.player.play();
      emit("eb-ready", { toc: this.view ? this.view.toc : [], sync: !!this.sync, settings: this.settings });
    }

    async openView(view) {
      const onRelocate = (position) => this.moved(position);
      if (view.kind === "epub") {
        const frame = document.querySelector('[data-eb="frame"]');
        this.view = new root.EchoBookEpub.EpubView({
          frame,
          bookId: this.bookId,
          fileId: view.file_id,
          onRelocate,
          onTap: (text) => this.tapped(text),
        });
      } else if (view.kind === "pdf") {
        this.view = new root.EchoBookPdf.PdfView({ container: this.area, url: view.url, onRelocate });
      } else if (view.kind === "comic") {
        this.view = new root.EchoBookComic.ComicView({ container: this.area, bookId: this.bookId, fileId: view.file_id, pages: view.pages, onRelocate });
      } else {
        throw new Error(`no viewer for ${view.kind}`);
      }
      this.view.set ? Object.assign(this.view.settings, this.settings) : null;
      await this.view.open();
      this.paint();
    }

    // The table of contents' title for a place in the text (to name narrated chapters).
    titleOf(text) {
      const toc = this.view && this.view.toc;
      if (!toc || !text || !text.href) return null;
      const entry = toc.find((t) => t.href === text.href && (!t.fragment || t.fragment === text.fragment))
        || toc.find((t) => t.href === text.href);
      return entry ? entry.title : null;
    }

    // The reading area fills the window between the toolbar and the audio bar.
    fit() {
      if (!this.area || !this.config.view) return;
      const bar = document.querySelector('[data-eb="bar"]');
      const below = bar ? bar.getBoundingClientRect().height : 0;
      const top = this.area.getBoundingClientRect().top + root.scrollY;
      const parent = this.area.parentElement;
      const pad = parent ? parseFloat(getComputedStyle(parent).paddingBottom) || 0 : 0;
      this.area.style.height = `${Math.max(240, Math.floor(root.innerHeight - top - below - pad))}px`;
    }

    // -- where to start ----------------------------------------------------------------------

    async resume(progress) {
      this.resuming = true;
      try {
        await this._resume(progress);
      } finally {
        this.resuming = false;
      }
    }

    async _resume(progress) {
      const locator = progress && progress.locator;
      if (progress) this.saver.adopt(progress);
      if (this.view) {
        if (locator && this.viewKinds().includes(locator.type)) await this.view.goTo(locator);
        else if (locator && locator.type === "audio" && this.sync && this.player) {
          const at = this.player.timeline.globalOf(locator, locator.ms);
          const found = at === null ? null : this.sync.at(at);
          if (found) await this.goToText(found.anchor.text);
          else await this.view.goToPercent(progress.percent || 0);
        } else if (locator) await this.view.goToPercent(progress.percent || 0);
        else await this.view.goTo(null);
      }
      if (locator && locator.type === "audio") this.activity = "listen";
      if (this.player) {
        if (locator && locator.type === "audio") this.player.seekLocator(locator, false);
        else if (locator && this.sync) {
          const anchor = this.sync.forText(this.textOf(locator));
          this.player.seek(anchor ? anchor.at : 0, false);
        } else if (progress && !this.view) this.player.seek((progress.percent || 0) * this.player.duration, false);
        else this.player.seek(0, false);
      }
    }

    viewKinds() {
      return this.view ? [this.config.view.kind] : [];
    }

    textOf(locator) {
      if (!locator) return null;
      if (locator.type === "epub") return { href: locator.href, fragment: locator.fragment, char: locator.char };
      return { page: locator.page };
    }

    goToText(text) {
      if (!this.view || !text) return null;
      if (text.page !== undefined && text.page !== null) return this.view.goTo({ page: text.page });
      return this.view.goTo({ type: "epub", href: text.href, fragment: text.fragment, char: text.char });
    }

    // -- progress ----------------------------------------------------------------------------

    // What to save: where the user was listening if that's what they did last (or there's
    // nothing to read), else the page. The audio's place goes along whenever there is audio.
    current() {
      const heard = this.player ? this.player.locator : null;
      const extra = heard
        ? { audio_file_id: heard.file_id, audio_seconds: heard.ms / 1000, audio_total_seconds: this.player.position / 1000 }
        : {};
      if (heard && (this.activity === "listen" || this.player.playing || !this.view)) {
        return { file_id: heard.file_id, locator: heard, percent: heard.total_progression, extra };
      }
      if (this.view) {
        if (this.view.item && this.view.item.linear === false) return null; // a footnote: not a place
        const locator = this.view.locator;
        return locator ? { file_id: this.viewFile, locator, percent: locator.total_progression, extra } : null;
      }
      return null;
    }

    moved(position) {
      if (this.location) this.location.textContent = position.label || (position.page ? `Page ${position.page} of ${position.pages}` : `${Math.round((position.percent || 0) * 100)}%`);
      emit("eb-position", { label: position.label || "", percent: position.percent || 0, page: position.page, pages: position.pages });
      // A footnote or other place off the reading order is never saved as where the reader is.
      if (position.transient) return;
      if (!this.resuming && !(this.player && this.player.playing)) {
        this.activity = "read";
        this.saver.update(this.current());
      }
    }

    heard(kind) {
      if (kind === "play") this.activity = "listen";
      if (kind === "time" || kind === "seek") {
        if (this.player.playing) {
          this.activity = "listen";
          this.saver.update(this.current());
        }
        this.follow();
      } else if (kind === "pause" || kind === "slept" || kind === "ended") {
        this.saver.update(this.current());
        this.saver.flush();
      }
    }

    lifecycle() {
      const away = () => {
        this.saver.leave(this.current());
      };
      root.addEventListener("pagehide", away);
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "hidden") away();
      });
    }

    async resolveConflict(choice) {
      const theirs = await this.saver.resolve(choice);
      if (choice === "theirs" && theirs) await this.resume(theirs);
    }

    // -- read-along --------------------------------------------------------------------------

    follow() {
      if (!this.sync || !this.view) return;
      const found = this.sync.at(this.player.position);
      if (!found || found.anchor === this.lastAnchor) return;
      if (found.end <= this.player.position) {
        this.view.clearReadAlong();
        return;
      }
      this.lastAnchor = found.anchor;
      const text = found.anchor.text;
      if (text.file_id && this.viewFile && text.file_id !== this.viewFile) return;
      const follow = this.settings.follow && this.player.playing;
      if (this.config.view.kind === "epub") this.view.readAlong(text, follow);
      else this.view.readAlong(text, follow);
    }

    tapped(text) {
      if (!this.sync || !this.player) return false;
      const anchor = this.sync.forText(text);
      if (!anchor) return false;
      this.lastAnchor = null;
      this.player.seek(anchor.at, true);
      return true;
    }

    // -- keys --------------------------------------------------------------------------------

    keys() {
      root.addEventListener("keydown", (event) => {
        const target = event.target;
        if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
        if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName || ""))) return;
        if (target && target.closest && target.closest('[role="dialog"], .q-menu')) return;
        const rtl = this.view && (this.config.view.kind === "comic" ? this.settings.rtl : !!this.view.rtl);
        const forward = () => this.view && this.view.next();
        const back = () => this.view && this.view.prev();
        const actions = {
          ArrowRight: rtl ? back : forward,
          ArrowLeft: rtl ? forward : back,
          PageDown: forward,
          PageUp: back,
          " ": () => (this.view ? (event.shiftKey ? back() : forward()) : this.player && this.player.toggle()),
          k: () => this.player && this.player.toggle(),
          j: () => this.player && this.player.skip(-30),
          l: () => this.player && this.player.skip(30),
        };
        const action = actions[event.key];
        if (!action) return;
        event.preventDefault();
        action();
      });
    }

    // -- settings, asked for by the page ----------------------------------------------------

    set(changes) {
      Object.assign(this.settings, changes);
      saveSettings(this.settings);
      if (this.view && this.view.set) this.view.set(changes);
      this.paint();
    }

    paint() {
      const themes = { light: ["#ffffff", "#1c1b1f"], sepia: ["#f4ecd8", "#5b4636"], dark: ["#121212", "#e6e1e5"] };
      const [bg, fg] = themes[this.settings.theme] || themes.light;
      if (this.area) {
        this.area.style.background = bg;
        this.area.style.color = fg;
      }
    }

    next() {
      return this.view && this.view.next();
    }

    prev() {
      return this.view && this.view.prev();
    }

    goTo(locator) {
      if (!locator) return null;
      if (locator.type === "audio") return this.player && this.player.seekLocator(locator, true);
      return this.view && this.view.goTo(locator);
    }

    goToPercent(percent) {
      return this.view && this.view.goToPercent(percent);
    }

    async search(query) {
      const results = this.view ? await this.view.search(query) : [];
      emit("eb-search", results);
    }

    // A bookmark (where the reader or player is) or a highlight (the selected text).
    mark(kind) {
      if (kind === "highlight") {
        const chosen = this.view && this.view.selection();
        if (!chosen) {
          emit("eb-error", { message: "Select some text to highlight first." });
          return;
        }
        emit("eb-mark", { kind, file_id: this.viewFile, ...chosen, label: "" });
        return;
      }
      const position = this.current();
      if (!position) return;
      const label = this.player && (this.player.playing || !this.view)
        ? `${this.player.chapter ? this.player.chapter.title + " · " : ""}${core.clock(this.player.position)}`
        : (this.location && this.location.textContent) || "";
      emit("eb-mark", { kind: "bookmark", file_id: position.file_id, locator: position.locator, label });
    }

    setHighlights(list) {
      if (this.view) this.view.setHighlights(list);
    }
  }

  let reader = null;
  root.EchoBookReader = {
    Reader, // for tests
    async start(config) {
      if (reader && reader.bookId === config.book_id) return true; // a reconnect: carry on
      reader = new Reader(config);
      root.EchoBookReader.current = reader;
      await reader.start();
      return true;
    },
    call(method, ...args) {
      if (!reader || typeof reader[method] !== "function") return null;
      return reader[method](...args);
    },
    player(method, ...args) {
      const player = reader && reader.player;
      if (!player || typeof player[method] !== "function") return null;
      return player[method](...args);
    },
  };
})(typeof window !== "undefined" ? window : globalThis);
