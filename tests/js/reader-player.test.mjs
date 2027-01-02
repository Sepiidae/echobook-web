// Tests for static/reader/player.js and the safety parts of static/reader/epubview.js (Node's
// built-in runner, no dependencies). The player runs against a fake <audio> that loads files
// instantly and lets the test move time along.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const read = (name) => readFileSync(new URL(`../../src/echobook_web/static/reader/${name}`, import.meta.url), "utf8");

function load(...names) {
  const context = vm.createContext({ console, EventTarget, Event, setTimeout, clearTimeout });
  for (const name of names) vm.runInContext(read(name), context);
  return context;
}

const A = "file-a";
const B = "file-b";

// An <audio> that "loads" a file on the next tick and plays only when told.
class FakeAudio extends EventTarget {
  constructor() {
    super();
    this.src = "";
    this.currentTime = 0;
    this.paused = true;
    this.playbackRate = 1;
    this.defaultPlaybackRate = 1;
    this.loads = [];
  }

  load() {
    this.loads.push(this.src);
    this.currentTime = 0;
    queueMicrotask(() => this.dispatchEvent(new Event("loadedmetadata")));
  }

  play() {
    this.paused = false;
    this.dispatchEvent(new Event("play"));
    return Promise.resolve();
  }

  pause() {
    if (this.paused) return;
    this.paused = true;
    this.dispatchEvent(new Event("pause"));
  }

  tick(seconds) {
    this.currentTime += seconds;
    this.dispatchEvent(new Event("timeupdate"));
  }

  end() {
    this.paused = true;
    this.dispatchEvent(new Event("ended"));
  }
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function makePlayer(options = {}) {
  const context = load("core.js", "player.js");
  const audio = new FakeAudio();
  const store = new Map();
  const timers = [];
  let now = 0;
  const player = new context.EchoBookPlayer.Player({
    audio,
    tracks: [
      { file_id: A, duration_ms: 10000, name: "one.mp3", chapters: [{ title: "Start", start: 0 }, { title: "Middle", start: 5 }] },
      { file_id: B, duration_ms: 8000, name: "two.mp3", chapters: [] },
    ],
    urlOf: (track) => `/media/books/x/files/${track.file_id}`,
    storage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) },
    setTimeout: (fn, ms) => timers.push({ fn, ms }) - 1,
    clearTimeout: (id) => { if (timers[id]) timers[id].fn = null; },
    now: () => now,
    ...options,
  });
  return { player, audio, store, timers, setNow: (value) => { now = value; } };
}

test("seeking on the timeline loads the right file at the right time", async () => {
  const { player, audio } = makePlayer();
  player.seek(12500, false);
  assert.equal(audio.src, `/media/books/x/files/${B}`);
  assert.equal(player.position, 12500, "known while the file loads");
  await tick();
  assert.equal(audio.currentTime, 2.5);
  assert.equal(player.position, 12500);
  assert.equal(player.locator.file_id, B);
  assert.equal(player.locator.ms, 2500);
  player.seek(3000);
  await tick();
  assert.equal(audio.src, `/media/books/x/files/${A}`);
  assert.equal(audio.currentTime, 3);
  player.seek(4000);
  assert.equal(audio.loads.length, 2, "the same file isn't loaded again");
  assert.equal(audio.currentTime, 4);
});

test("playing through the end of a file carries on with the next", async () => {
  const { player, audio } = makePlayer();
  player.seek(9000, true);
  await tick();
  assert.equal(audio.paused, false);
  audio.tick(0.9);
  assert.equal(player.position, 9900);
  audio.end();
  await tick();
  assert.equal(audio.src, `/media/books/x/files/${B}`);
  assert.equal(audio.currentTime, 0);
  assert.equal(audio.paused, false, "still playing");
  assert.equal(player.position, 10000);
  assert.equal(player.chapter.title, "two.mp3");
  player.seek(17900);
  await tick();
  const events = [];
  player.on((kind) => events.push(kind));
  audio.end();
  assert.ok(events.includes("ended"), "the end of the last file is the end");
});

test("30-second skips cross files and stop at the ends", async () => {
  const { player, audio } = makePlayer();
  player.seek(2000, false);
  await tick();
  player.skip(30);
  await tick();
  assert.equal(player.position, 17900, "clamped just before the end");
  player.skip(-5);
  await tick();
  assert.equal(player.position, 12900);
  assert.equal(audio.src, `/media/books/x/files/${B}`);
  player.skip(-30);
  await tick();
  assert.equal(player.position, 0);
  assert.equal(audio.src, `/media/books/x/files/${A}`);
});

test("chapters: next, previous, and back to the start of this one", async () => {
  const { player } = makePlayer();
  player.seek(0, false);
  await tick();
  player.nextChapter();
  await tick();
  assert.equal(player.position, 5000);
  player.nextChapter();
  await tick();
  assert.equal(player.position, 10000);
  player.seek(14000);
  await tick();
  player.previousChapter();
  await tick();
  assert.equal(player.position, 10000, "more than 3 s in: the start of this chapter");
  player.previousChapter();
  await tick();
  assert.equal(player.position, 5000, "at its start: the one before");
  player.goToChapter(0);
  await tick();
  assert.equal(player.position, 0);
});

test("speed applies to every file and is remembered", async () => {
  const { player, audio, store } = makePlayer();
  player.setRate(1.5);
  assert.equal(audio.playbackRate, 1.5);
  assert.equal(store.get("echobook.speed"), "1.5");
  player.seek(12000, true);
  await tick();
  assert.equal(audio.playbackRate, 1.5, "kept across a file change");
  player.setRate(9);
  assert.equal(player.rate, 3, "clamped");
  const again = makePlayer({ storage: { getItem: () => "1.25", setItem: () => {} } });
  assert.equal(again.player.rate, 1.25);
});

test("the sleep timer pauses after some minutes, or at the end of the chapter", async () => {
  const { player, audio, timers, setNow } = makePlayer();
  player.seek(0, true);
  await tick();
  player.sleep(15);
  assert.equal(timers.at(-1).ms, 15 * 60000);
  setNow(60000);
  assert.equal(player.sleepRemaining, 14 * 60000);
  timers.at(-1).fn();
  assert.equal(audio.paused, true);
  assert.equal(player.sleepRemaining, null);

  player.seek(1000, true);
  await tick();
  player.sleep("chapter");
  assert.equal(player.sleepEnd, 5000);
  audio.tick(2);
  assert.equal(audio.paused, false);
  audio.tick(1.9);
  assert.equal(audio.paused, true, "paused at the end of the chapter");

  player.play();
  player.sleep(10);
  player.sleep(0);
  assert.equal(timers.at(-1).fn, null, "cancelled");
  assert.equal(player.sleepRemaining, null);
});

test("a locator from another device puts the player in the right file", async () => {
  const { player, audio } = makePlayer();
  assert.ok(player.seekLocator({ type: "audio", file_id: B, ms: 4000 }, false));
  await tick();
  assert.equal(audio.currentTime, 4);
  assert.equal(player.position, 14000);
  assert.ok(!player.seekLocator({ type: "audio", file_id: "other", ms: 1 }));
  assert.ok(!player.seekLocator({ type: "epub", href: "x" }));
});

// -- EPUB safety -----------------------------------------------------------------------------

test("the EPUB frame never allows scripts, and its documents forbid them", () => {
  const context = load("core.js", "epubview.js");
  const epub = context.EchoBookEpub;
  assert.equal(epub.SANDBOX, "allow-same-origin");
  assert.ok(!epub.SANDBOX.includes("allow-scripts"));
  for (const directive of ["default-src 'none'", "script-src 'none'", "object-src 'none'", "frame-src 'none'", "form-action 'none'", "base-uri 'none'"]) {
    assert.ok(epub.CONTENT_CSP.includes(directive), directive);
  }
  assert.ok(!/unsafe-eval|https?:/.test(epub.CONTENT_CSP), "nothing from elsewhere, no eval");
});

test("javascript: and other script URLs are recognised however they are disguised", () => {
  const { unsafeUrl } = load("core.js", "epubview.js").EchoBookEpub;
  for (const bad of ["javascript:alert(1)", " JaVaScRiPt:x", "java\tscript:x", "java\nscript:x", "vbscript:x", "data:text/html,<script>", "data:image/svg+xml,<svg onload=x>"]) {
    assert.ok(unsafeUrl(bad), bad);
  }
  for (const fine of ["../images/a.jpg", "ch2.xhtml#s1", "https://example.com/", "data:image/png;base64,AAAA"]) {
    assert.ok(!unsafeUrl(fine), fine);
  }
});

test("book CSS is pointed at the proxy, and can't import or reach elsewhere", () => {
  const { rewriteCss } = load("core.js", "epubview.js").EchoBookEpub;
  const urlOf = (path) => `/proxy/${path}`;
  const css = `@import url("https://evil.example/x.css");
    h1 { background: url(../images/a.png) }
    @font-face { src: url('../fonts/f.woff2') format('woff2') }
    p { background: url(https://tracker.example/pixel.gif); width: expression(alert(1)) }
    b { background: url(data:image/png;base64,AAAA) }`;
  const out = rewriteCss(css, "OEBPS/styles/book.css", urlOf);
  assert.ok(!out.includes("@import"));
  assert.ok(out.includes('url("/proxy/OEBPS/images/a.png")'));
  assert.ok(out.includes('url("/proxy/OEBPS/fonts/f.woff2")'));
  assert.ok(!out.includes("tracker.example"));
  assert.ok(!out.includes("expression("));
  assert.ok(out.includes('url("data:image/png;base64,AAAA")'), "inline images may stay");
});

test("comic spreads: the cover alone, then pairs", () => {
  const { spreadOf } = load("core.js", "comicview.js").EchoBookComic;
  const plain = (v) => JSON.parse(JSON.stringify(v));
  assert.deepEqual(plain(spreadOf(1, 6, true)), [1]);
  assert.deepEqual(plain(spreadOf(2, 6, true)), [2, 3]);
  assert.deepEqual(plain(spreadOf(3, 6, true)), [2, 3]);
  assert.deepEqual(plain(spreadOf(6, 6, true)), [6]);
  assert.deepEqual(plain(spreadOf(4, 6, false)), [4]);
});

test("the EPUB view locks down any frame it is given, whatever its sandbox said", () => {
  const { EpubView } = load("core.js", "epubview.js").EchoBookEpub;
  for (const given of [null, "allow-scripts allow-same-origin", "allow-scripts", ""]) {
    const attributes = new Map(given === null ? [] : [["sandbox", given]]);
    const frame = { getAttribute: (n) => attributes.get(n) ?? null, setAttribute: (n, v) => attributes.set(n, v) };
    new EpubView({ frame, bookId: "b", fileId: "f" });
    assert.equal(attributes.get("sandbox"), "allow-same-origin", `from ${given}`);
  }
});

test("escaped url( and image-set() strings in book CSS are caught too", () => {
  const { rewriteCss, unescapeCss } = load("core.js", "epubview.js").EchoBookEpub;
  const urlOf = (path) => `/proxy/${path}`;
  assert.equal(unescapeCss("u\\72l(x) \\75 rl(y) \\\"kept"), 'url(x) url(y) \\"kept');
  const css = `a { background: u\\72l(https://tracker.example/a.gif) }
    b { background: \\75\\72\\6c(https://tracker.example/b.gif) }
    c { background: image-set("https://tracker.example/c.png" 1x, '../img/c2.png' 2x) }
    d { background: -webkit-image-set(url(https://tracker.example/d.png) 1x) }
    e { width: e\\78pression(alert(1)) }
    @\\69mport "https://evil.example/x.css";`;
  const out = rewriteCss(css, "OEBPS/css/book.css", urlOf);
  assert.ok(!out.includes("tracker.example"), out);
  assert.ok(!out.includes("evil.example"), out);
  assert.ok(!/expression\s*\(/i.test(out), out);
  assert.ok(out.includes('url("/proxy/OEBPS/img/c2.png")'), out);
});

test("the spine: linear items in order, footnotes and other pages kept aside", () => {
  const { buildSpine, linearNeighbour, linearPosition, linearAt } = load("core.js", "epubview.js").EchoBookEpub;
  const item = (id, path, type = "application/xhtml+xml", properties = []) => [id, { id, path, type, properties }];
  const manifest = new Map([
    item("c1", "ch1.xhtml"), item("notes", "notes.xhtml"), item("c2", "ch2.xhtml"),
    item("nav", "nav.xhtml", "application/xhtml+xml", ["nav"]), item("extra", "extra.xhtml"),
    item("img", "a.png", "image/png"),
  ]);
  const spine = buildSpine([{ idref: "c1" }, { idref: "notes", linear: "no" }, { idref: "c2" }], manifest);
  assert.deepEqual(JSON.parse(JSON.stringify(spine.map((s) => [s.path, s.linear]))), [["ch1.xhtml", true], ["notes.xhtml", false], ["ch2.xhtml", true], ["extra.xhtml", false]]);
  assert.equal(linearNeighbour(spine, 0, 1), 2, "next skips the footnotes");
  assert.equal(linearNeighbour(spine, 2, -1), 0);
  assert.equal(linearNeighbour(spine, 2, 1), -1);
  assert.deepEqual({ ...linearPosition(spine, 2) }, { index: 1, length: 2 });
  assert.deepEqual({ ...linearAt(spine, 0.75) }, { index: 2, progression: 0.5 });
  assert.deepEqual({ ...linearAt(spine, 1) }, { index: 2, progression: 1 });
});

test("SVG images are picked out for cleaning; nothing else is", () => {
  const { svgTarget } = load("core.js", "epubview.js").EchoBookEpub;
  assert.equal(svgTarget("OEBPS/text/ch1.xhtml", "../images/map.svg"), "OEBPS/images/map.svg");
  assert.equal(svgTarget("OEBPS/text/ch1.xhtml", "../images/MAP.SVGZ"), "OEBPS/images/MAP.SVGZ");
  assert.equal(svgTarget("OEBPS/text/ch1.xhtml", "../images/a.png"), null);
  assert.equal(svgTarget("OEBPS/text/ch1.xhtml", "../../../../etc/x.svg"), null);
  assert.equal(svgTarget("OEBPS/text/ch1.xhtml", null), null);
});

test("PDFs get their CJK maps, fonts, decoders and colour profile from the vendored copy", () => {
  const context = vm.createContext({ console });
  vm.runInContext(read("pdfview.js"), context);
  const { documentOptions, BASE } = context.EchoBookPdf;
  const options = documentOptions("/media/books/b/files/f", "");
  assert.equal(options.url, "/media/books/b/files/f");
  assert.equal(options.isEvalSupported, false);
  assert.equal(options.cMapPacked, true);
  const vendor = new URL("../../src/echobook_web/static/vendor/pdfjs/", import.meta.url);
  const wanted = { cMapUrl: "cmaps/", standardFontDataUrl: "standard_fonts/", wasmUrl: "wasm/", iccUrl: "iccs/" };
  for (const [option, folder] of Object.entries(wanted)) {
    assert.equal(options[option], BASE + folder, option);
  }
  for (const file of ["cmaps/UniJIS-UTF16-H.bcmap", "standard_fonts/FoxitSerif.pfb", "wasm/openjpeg.wasm", "wasm/openjpeg_nowasm_fallback.js", "iccs/CGATS001Compat-v2-micro.icc"]) {
    assert.ok(readFileSync(new URL(file, vendor)).length > 0, file);
  }
});

test("a footnote open in the reader is never saved as the reading position", () => {
  const saved = [];
  const context = vm.createContext({
    console,
    localStorage: { getItem: () => null, setItem: () => {} },
    document: { querySelector: () => null },
    addEventListener: () => {},
  });
  context.window = context;
  vm.runInContext(read("core.js"), context);
  vm.runInContext(read("reader.js"), context);
  const reader = new context.EchoBookReader.Reader({ book_id: "b", mode: "read", view: { file_id: "f", kind: "epub" } });
  reader.saver = { update: (position) => saved.push(position) };
  const locator = { type: "epub", href: "notes.xhtml", progression: 0, total_progression: 0.5 };
  reader.view = { item: { linear: false }, locator };
  reader.moved({ label: "Notes", percent: 0.5, transient: true });
  assert.equal(reader.current(), null);
  assert.equal(saved.length, 0);
  reader.view = { item: { linear: true }, locator: { ...locator, href: "ch2.xhtml" } };
  reader.moved({ label: "Chapter 2", percent: 0.5 });
  assert.equal(saved.length, 1);
  assert.equal(saved[0].locator.href, "ch2.xhtml");
});
