// EchoBook audio player: a book's audio files played as one timeline through a single <audio>
// element (Range requests through /media, so seeking works in long files). Chapters, speed,
// 30-second skips, a sleep timer, and Media Session metadata and actions (lock screen,
// headphones and keyboard media keys).
//
// `Player` only needs an audio-like object (src, currentTime, playbackRate, paused, play(),
// pause(), events), so tests run it against a fake (tests/js/reader-player.test.mjs).
// `bindControls` wires it to the bar the page draws (elements marked data-eb="...").
(function (root) {
  "use strict";
  const core = root.EchoBookCore;
  const SPEED_KEY = "echobook.speed";

  class Player {
    // options: {audio, tracks, urlOf(track) -> url, storage?, setTimeout?, clearTimeout?, now?}
    constructor(options) {
      this.audio = options.audio;
      this.timeline = new core.Timeline(options.tracks);
      this.urlOf = options.urlOf;
      this.storage = options.storage || null;
      this.setTimer = options.setTimeout || ((fn, ms) => setTimeout(fn, ms));
      this.clearTimer = options.clearTimeout || ((id) => clearTimeout(id));
      this.now = options.now || (() => Date.now());
      this.index = -1;
      this.pendingMs = null; // where to go once the file's metadata is in
      this.wantPlay = false;
      this.rate = 1;
      this.sleepTimer = null;
      this.sleepAt = null; // wall-clock ms, for "in N minutes"
      this.sleepEnd = null; // global ms, for "at the end of this chapter"
      this.listeners = new Set();
      const saved = this.storage && Number(this.storage.getItem(SPEED_KEY));
      if (saved && saved >= 0.5 && saved <= 3) this.rate = saved;
      this.audio.addEventListener("loadedmetadata", () => this._loaded());
      this.audio.addEventListener("timeupdate", () => this._tick());
      this.audio.addEventListener("ended", () => this._ended());
      this.audio.addEventListener("play", () => this._emit("play"));
      this.audio.addEventListener("pause", () => this._emit("pause"));
      this.audio.addEventListener("ratechange", () => this._emit("rate"));
    }

    on(listener) {
      this.listeners.add(listener);
      return () => this.listeners.delete(listener);
    }

    _emit(kind) {
      for (const listener of this.listeners) listener(kind, this);
    }

    get duration() {
      return this.timeline.duration;
    }

    get playing() {
      return !this.audio.paused;
    }

    // Global ms now playing (or waiting to be, while a file loads).
    get position() {
      if (this.index < 0) return this.pendingMs === null ? 0 : this.pendingMs;
      const track = this.timeline.tracks[this.index];
      if (this.pendingMs !== null) return track.offset + this.pendingMs;
      return track.offset + Math.round((Number(this.audio.currentTime) || 0) * 1000);
    }

    get fileId() {
      const at = this.index >= 0 ? this.index : 0;
      return this.timeline.tracks[at] ? this.timeline.tracks[at].file_id : null;
    }

    // Where the player is, as the server's locator.
    get locator() {
      const spot = this.timeline.locate(this.position);
      return spot ? core.audioLocator(spot.track, spot.ms, this.timeline) : null;
    }

    get chapter() {
      const i = this.timeline.chapterAt(this.position);
      return i >= 0 ? this.timeline.chapters[i] : null;
    }

    // Go to a global time; play if `play` (or keep the current state when undefined).
    seek(globalMs, play) {
      const spot = this.timeline.locate(globalMs);
      if (!spot) return;
      if (play !== undefined) this.wantPlay = play;
      else this.wantPlay = this.playing || this.wantPlay;
      if (spot.index !== this.index) {
        this.index = spot.index;
        this.pendingMs = spot.ms;
        this.audio.src = this.urlOf(spot.track);
        if (this.audio.load) this.audio.load();
      } else if (this.pendingMs !== null) {
        this.pendingMs = spot.ms; // still loading: go there when it's in
      } else {
        this.audio.currentTime = spot.ms / 1000;
        if (this.wantPlay && this.audio.paused) this._play();
      }
      this._emit("seek");
    }

    seekLocator(locator, play) {
      if (!locator || locator.type !== "audio") return false;
      const at = this.timeline.globalOf(locator, locator.ms);
      if (at === null) return false;
      this.seek(at, play);
      return true;
    }

    skip(seconds) {
      this.seek(core.clamp(this.position + seconds * 1000, 0, Math.max(0, this.duration - 100)));
    }

    play() {
      this.wantPlay = true;
      if (this.index < 0) {
        this.seek(this.pendingMs || 0, true);
        return;
      }
      if (this.pendingMs === null) this._play();
    }

    pause() {
      this.wantPlay = false;
      this.audio.pause();
    }

    toggle() {
      if (this.playing || (this.wantPlay && this.pendingMs !== null)) this.pause();
      else this.play();
    }

    setRate(rate) {
      const value = core.clamp(Number(rate) || 1, 0.5, 3);
      this.rate = value;
      this.audio.playbackRate = value;
      this.audio.defaultPlaybackRate = value;
      if (this.storage) this.storage.setItem(SPEED_KEY, String(value));
      this._emit("rate");
    }

    goToChapter(index) {
      const chapter = this.timeline.chapters[index];
      if (chapter) this.seek(chapter.start_ms);
    }

    nextChapter() {
      const i = this.timeline.chapterAt(this.position);
      this.goToChapter(i + 1 < this.timeline.chapters.length ? i + 1 : i);
    }

    // To the start of this chapter, or the one before if this one only just started.
    previousChapter() {
      const i = this.timeline.chapterAt(this.position);
      if (i < 0) return this.seek(0);
      const into = this.position - this.timeline.chapters[i].start_ms;
      this.goToChapter(into > 3000 || i === 0 ? i : i - 1);
    }

    // Stop after `minutes`, at the end of the chapter ("chapter"), or never (0 / null).
    sleep(choice) {
      if (this.sleepTimer !== null) this.clearTimer(this.sleepTimer);
      this.sleepTimer = null;
      this.sleepAt = null;
      this.sleepEnd = null;
      if (choice === "chapter") {
        const chapter = this.chapter;
        this.sleepEnd = chapter ? chapter.end_ms : this.duration;
      } else if (Number(choice) > 0) {
        const ms = Number(choice) * 60000;
        this.sleepAt = this.now() + ms;
        this.sleepTimer = this.setTimer(() => this._sleepNow(), ms);
      }
      this._emit("sleep");
    }

    get sleepRemaining() {
      if (this.sleepAt !== null) return Math.max(0, this.sleepAt - this.now());
      if (this.sleepEnd !== null) return Math.max(0, this.sleepEnd - this.position);
      return null;
    }

    _sleepNow() {
      this.sleepTimer = null;
      this.sleepAt = null;
      this.sleepEnd = null;
      this.pause();
      this._emit("slept");
    }

    _play() {
      this.audio.playbackRate = this.rate;
      const started = this.audio.play();
      if (started && started.catch) started.catch(() => this._emit("blocked"));
    }

    _loaded() {
      this.audio.playbackRate = this.rate;
      this.audio.defaultPlaybackRate = this.rate;
      if (this.pendingMs !== null) {
        this.audio.currentTime = this.pendingMs / 1000;
        this.pendingMs = null;
      }
      if (this.wantPlay) this._play();
      this._emit("loaded");
    }

    _tick() {
      if (this.pendingMs !== null) return;
      if (this.sleepEnd !== null && this.position >= this.sleepEnd - 250) this._sleepNow();
      this._emit("time");
    }

    _ended() {
      if (this.index + 1 < this.timeline.length) {
        this.seek(this.timeline.tracks[this.index + 1].offset, true);
      } else {
        this.wantPlay = false;
        if (this.sleepEnd !== null) this._sleepNow();
        this._emit("ended");
      }
    }
  }

  // -- the bar on the page -------------------------------------------------------------------

  // Wires `player` to the controls under `bar` (data-eb="play" | "pause" | "back" | "forward"
  // | "prev-chapter" | "next-chapter" | "seek" | "elapsed" | "total" | "chapter" | "speed-label"
  // | "sleep-label") and to the Media Session.
  function bindControls(player, bar, meta) {
    const find = (name) => bar.querySelector(`[data-eb="${name}"]`);
    const click = (name, action) => {
      const element = find(name);
      if (element) element.addEventListener("click", (event) => {
        event.preventDefault();
        action();
      });
    };
    click("play", () => player.play());
    click("pause", () => player.pause());
    click("back", () => player.skip(-30));
    click("forward", () => player.skip(30));
    click("prev-chapter", () => player.previousChapter());
    click("next-chapter", () => player.nextChapter());
    const seek = find("seek");
    let dragging = false;
    if (seek) {
      seek.max = String(Math.max(1, Math.round(player.duration / 1000)));
      seek.addEventListener("input", () => {
        dragging = true;
        const elapsed = find("elapsed");
        if (elapsed) elapsed.textContent = core.clock(Number(seek.value) * 1000);
      });
      seek.addEventListener("change", () => {
        dragging = false;
        player.seek(Number(seek.value) * 1000);
      });
    }
    const show = (name, visible) => {
      const element = find(name);
      if (element) element.style.display = visible ? "" : "none";
    };
    const text = (name, value) => {
      const element = find(name);
      if (element && element.textContent !== value) element.textContent = value;
    };
    let lastChapter = null;
    const render = () => {
      const position = player.position;
      const playing = player.playing || (player.wantPlay && player.pendingMs !== null);
      show("play", !playing);
      show("pause", playing);
      text("elapsed", core.clock(position));
      text("total", core.clock(player.duration));
      if (seek && !dragging) {
        seek.value = String(Math.round(position / 1000));
        seek.setAttribute("aria-valuetext", `${core.clock(position)} of ${core.clock(player.duration)}`);
      }
      const chapter = player.chapter;
      text("chapter", chapter ? chapter.title : "");
      text("speed-label", `${player.rate}x`);
      const left = player.sleepRemaining;
      text("sleep-label", left === null ? "" : player.sleepEnd !== null ? "End of chapter" : core.clock(left));
      if (chapter && chapter.index !== lastChapter) {
        lastChapter = chapter.index;
        for (const item of bar.ownerDocument.querySelectorAll("[data-eb-chapter]")) {
          const current = Number(item.dataset.ebChapter) === chapter.index;
          item.classList.toggle("eb-current", current);
          if (current) item.setAttribute("aria-current", "true");
          else item.removeAttribute("aria-current");
        }
      }
      positionState(player);
    };
    player.on(render);
    render();
    setInterval(() => {
      if (player.sleepAt !== null) render();
    }, 1000);
    mediaSession(player, meta || {});
    return render;
  }

  function positionState(player) {
    const session = typeof navigator !== "undefined" ? navigator.mediaSession : null;
    if (!session || !session.setPositionState || !player.duration) return;
    try {
      session.setPositionState({
        duration: player.duration / 1000,
        playbackRate: player.rate,
        position: core.clamp(player.position / 1000, 0, player.duration / 1000),
      });
    } catch (error) {
      // Some browsers refuse while metadata is loading; the next tick tries again.
    }
  }

  function mediaSession(player, meta) {
    const session = typeof navigator !== "undefined" ? navigator.mediaSession : null;
    if (!session || typeof MediaMetadata === "undefined") return;
    const update = () => {
      const chapter = player.chapter;
      session.metadata = new MediaMetadata({
        title: chapter ? chapter.title : meta.title || "",
        artist: meta.artist || "",
        album: meta.title || "",
        artwork: meta.artwork ? [{ src: meta.artwork, sizes: "512x512", type: "image/jpeg" }] : [],
      });
      session.playbackState = player.playing ? "playing" : "paused";
    };
    const actions = {
      play: () => player.play(),
      pause: () => player.pause(),
      stop: () => player.pause(),
      seekbackward: (details) => player.skip(-((details && details.seekOffset) || 30)),
      seekforward: (details) => player.skip((details && details.seekOffset) || 30),
      previoustrack: () => player.previousChapter(),
      nexttrack: () => player.nextChapter(),
      seekto: (details) => player.seek(details.seekTime * 1000),
    };
    for (const [name, handler] of Object.entries(actions)) {
      try {
        session.setActionHandler(name, handler);
      } catch (error) {
        // Not supported by this browser.
      }
    }
    let lastChapter = null;
    player.on((kind) => {
      const chapter = player.chapter;
      const index = chapter ? chapter.index : null;
      if (kind !== "time" || index !== lastChapter) {
        lastChapter = index;
        update();
      }
    });
    update();
  }

  root.EchoBookPlayer = { Player, bindControls };
})(typeof window !== "undefined" ? window : globalThis);
