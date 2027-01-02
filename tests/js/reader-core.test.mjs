// Tests for static/reader/core.js (Node's built-in runner, no dependencies): the audio timeline,
// read-along lookups, locators, paths, and saving progress (debounce and 409), with fakes.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

function load() {
  const context = vm.createContext({ console, AbortController });
  const source = readFileSync(new URL("../../src/echobook_web/static/reader/core.js", import.meta.url), "utf8");
  vm.runInContext(source, context);
  return context.EchoBookCore;
}

const core = load();
const A = "aaaaaaaa-0000-0000-0000-000000000001";
const B = "bbbbbbbb-0000-0000-0000-000000000002";
const EPUB = "eeeeeeee-0000-0000-0000-000000000003";

function twoFiles() {
  return new core.Timeline([
    { file_id: A, duration_ms: 10000, name: "01.mp3", chapters: [{ title: "One", start: 0 }, { title: "Two", start: 6 }] },
    { file_id: B, duration_ms: 5000, name: "02.mp3", chapters: [] },
  ]);
}

// -- timeline ------------------------------------------------------------------------------------

test("files play as one timeline", () => {
  const t = twoFiles();
  assert.equal(t.duration, 15000);
  assert.deepEqual(plain(t.locate(0)), { index: 0, file_id: A, ms: 0 });
  assert.deepEqual(plain(t.locate(9999)), { index: 0, file_id: A, ms: 9999 });
  assert.deepEqual(plain(t.locate(10000)), { index: 1, file_id: B, ms: 0 }, "a boundary is the next file");
  assert.deepEqual(plain(t.locate(12500)), { index: 1, file_id: B, ms: 2500 });
  assert.deepEqual(plain(t.locate(99999)), { index: 1, file_id: B, ms: 5000 }, "past the end: the end");
  assert.deepEqual(plain(t.locate(-5)), { index: 0, file_id: A, ms: 0 });
  assert.equal(t.globalOf(B, 1000), 11000);
  assert.equal(t.globalOf(A, 20000), 10000, "clamped to the file");
  assert.equal(t.globalOf("nope", 1), null);
});

test("chapters sit on the timeline; a file without chapters is one", () => {
  const t = twoFiles();
  assert.deepEqual(plain(t.chapters.map((c) => [c.title, c.start_ms, c.end_ms])), [
    ["One", 0, 6000],
    ["Two", 6000, 10000],
    ["02.mp3", 10000, 15000],
  ]);
  assert.equal(t.chapterAt(5999), 0);
  assert.equal(t.chapterAt(6000), 1);
  assert.equal(t.chapterAt(14000), 2);
  assert.equal(new core.Timeline([{ file_id: A, duration_ms: 1000 }]).chapters.length, 0, "one file, no chapters");
});

test("Media Overlay audio inside the EPUB becomes tracks, as long as their last clip", () => {
  const sync = {
    tracks: [{ file_id: EPUB, entry: "OEBPS/audio/ch1.mp3" }, { file_id: EPUB, entry: "OEBPS/audio/ch2.mp3" }],
    anchors: [
      { audio: { file_id: EPUB, entry: "OEBPS/audio/ch1.mp3", ms: 0, end_ms: 1200 }, text: { href: "c1.xhtml", fragment: "s1" } },
      { audio: { file_id: EPUB, entry: "OEBPS/audio/ch1.mp3", ms: 1200, end_ms: 2500 }, text: { href: "c1.xhtml", fragment: "s2" } },
      { audio: { file_id: EPUB, entry: "OEBPS/audio/ch2.mp3", ms: 0, end_ms: 1300 }, text: { href: "c2.xhtml", fragment: "s1" } },
    ],
  };
  const names = { "c1.xhtml": "Letter One", "c2.xhtml": "Letter Two" };
  const tracks = core.tracksOf([], sync, (text) => names[text.href]);
  assert.deepEqual(plain(tracks.map((t) => [t.entry, t.duration_ms, t.name])), [
    ["OEBPS/audio/ch1.mp3", 2500, "Letter One"],
    ["OEBPS/audio/ch2.mp3", 1300, "Letter Two"],
  ]);
  const files = [{ file_id: A, duration_ms: 1 }];
  assert.equal(core.tracksOf(files, sync), files, "real audio files win");
  const t = new core.Timeline(tracks);
  assert.equal(t.globalOf({ file_id: EPUB, entry: "OEBPS/audio/ch2.mp3" }, 100), 2600);
  assert.equal(t.globalOf(EPUB, 100), null, "the EPUB itself isn't a track");
});

// -- read-along ----------------------------------------------------------------------------------

function syncIndex() {
  const t = twoFiles();
  const anchors = [
    // Out of order on purpose: the index sorts by time on the whole timeline.
    { audio: { file_id: B, ms: 0 }, text: { href: "c2.xhtml", fragment: "a", char: 0 } },
    { audio: { file_id: A, ms: 0 }, text: { href: "c1.xhtml", fragment: "x", char: 0 } },
    { audio: { file_id: A, ms: 4000 }, text: { href: "c1.xhtml", fragment: "y", char: 120 } },
    { audio: { file_id: A, ms: 8000, end_ms: 9000 }, text: { href: "c1.xhtml", fragment: "z", char: 300 } },
    { audio: { file_id: "unknown", ms: 0 }, text: { href: "c9.xhtml", fragment: "q" } },
  ];
  return new core.SyncIndex(anchors, t);
}

test("the anchor playing at a time, across files", () => {
  const index = syncIndex();
  assert.equal(index.size, 4, "anchors for files not on the timeline are left out");
  assert.equal(index.at(0).anchor.text.fragment, "x");
  assert.equal(index.at(3999).anchor.text.fragment, "x");
  assert.equal(index.at(3999).end, 4000);
  assert.equal(index.at(4000).anchor.text.fragment, "y");
  const z = index.at(8500);
  assert.equal(z.anchor.text.fragment, "z");
  assert.equal(z.end, 9000, "a clip's own end, not the next anchor");
  assert.equal(index.at(9500).anchor.text.fragment, "z", "still the last one (the reader clears it past its end)");
  assert.equal(index.at(10000).anchor.text.fragment, "a", "the second file");
  assert.equal(new core.SyncIndex([], twoFiles()).at(0), null);
});

test("tapped text finds its anchor: by fragment, else by character offset", () => {
  const index = syncIndex();
  assert.equal(index.forText({ href: "c1.xhtml", fragment: "y" }).at, 4000);
  assert.equal(index.forText({ href: "c2.xhtml", fragment: "a" }).at, 10000);
  assert.equal(index.forText({ href: "c1.xhtml", fragment: "nothing", char: 200 }).text.fragment, "y");
  assert.equal(index.forText({ href: "c1.xhtml", char: 5000 }).text.fragment, "z");
  assert.equal(index.forText({ href: "c1.xhtml", char: 0 }).text.fragment, "x");
  assert.equal(index.forText({ href: "c1.xhtml" }).text.fragment, "x", "the chapter's first anchor");
  assert.equal(index.forText({ href: "c7.xhtml", fragment: "a" }), null);
  const pages = new core.SyncIndex([{ audio: { file_id: A, ms: 500 }, text: { page: 3 } }], twoFiles());
  assert.equal(pages.forText({ page: 3 }).at, 500);
});

// -- locators ------------------------------------------------------------------------------------

test("EPUB locators from pages, and pages from locators", () => {
  const locator = core.epubLocator({ href: "OEBPS/c2.xhtml", page: 3, pages: 10, spineIndex: 1, spineLength: 4, char: 1234.6 });
  assert.deepEqual(plain(locator), {
    type: "epub",
    href: "OEBPS/c2.xhtml",
    progression: 0.3,
    total_progression: 0.325,
    char: 1234,
  });
  assert.equal(core.epubPage(locator, 10), 3, "round trip");
  assert.equal(core.epubPage(locator, 20), 6, "laid out again with twice the pages");
  assert.equal(core.epubPage({ progression: 1 }, 5), 4, "the end is the last page");
  assert.equal(core.epubPage({ progression: -1 }, 5), 0);
  assert.equal(core.epubPage({}, 5), 0);
  assert.equal(core.epubLocator({ href: "a", page: 0, pages: 1 }).progression, 0);
  assert.equal(core.epubLocator({ href: "a", fragment: "f" }).fragment, "f");
});

test("page and audio locators", () => {
  assert.deepEqual(plain(core.pageLocator("pdf", 1, 5)), { type: "pdf", page: 1, total_progression: 0 });
  assert.deepEqual(plain(core.pageLocator("comic", 5, 5)), { type: "comic", page: 5, total_progression: 1 });
  assert.equal(core.pageLocator("pdf", 99, 5).page, 5);
  const t = twoFiles();
  assert.deepEqual(plain(core.audioLocator(B, 2500.4, t)), { type: "audio", file_id: B, ms: 2500, total_progression: 0.833333 });
  assert.deepEqual(plain(core.audioLocator({ file_id: EPUB, entry: "a.mp3" }, 10)), { type: "audio", file_id: EPUB, ms: 10, entry: "a.mp3" });
  assert.equal(core.percentOf({ total_progression: 0.4 }), 0.4);
  assert.equal(core.percentOf(null), 0);
  assert.ok(core.validLocator({ type: "epub" }));
  assert.ok(!core.validLocator({ type: "html" }));
});

test("paths inside an archive never leave it", () => {
  assert.equal(core.resolvePath("OEBPS/text/ch1.xhtml", "../images/a b.jpg"), "OEBPS/images/a b.jpg");
  assert.equal(core.resolvePath("OEBPS/text/ch1.xhtml", "ch2.xhtml#frag"), "OEBPS/text/ch2.xhtml");
  assert.equal(core.resolvePath("OEBPS/text/ch1.xhtml", "./x%20y.css?v=1"), "OEBPS/text/x y.css");
  assert.equal(core.resolvePath("OEBPS/content.opf", "/META-INF/c.xml"), "META-INF/c.xml");
  assert.equal(core.resolvePath("a/b.xhtml", "../../../etc/passwd"), null);
  assert.equal(core.resolvePath("a/b.xhtml", "https://example.com/x.jpg"), null);
  assert.equal(core.resolvePath("a/b.xhtml", "javascript:alert(1)"), null);
  assert.equal(core.resolvePath("a/b.xhtml", "//example.com/x"), null);
  assert.equal(core.resolvePath("a/b.xhtml", "%E0%A4%A"), null, "bad escapes");
  assert.equal(core.fragmentOf("c.xhtml#s%201"), "s 1");
  assert.equal(core.entryUrl("b", "f", "OEBPS/a b/c#d.jpg"), "/media/books/b/files/f/entries/OEBPS/a%20b/c%23d.jpg");
  assert.equal(core.clock(3723000), "1:02:03");
  assert.equal(core.clock(65000), "1:05");
});

// -- saving progress -----------------------------------------------------------------------------

function fakeClock() {
  let now = 0;
  let next = 1;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout: (fn, ms) => {
      const id = next++;
      timers.set(id, { fn, at: now + ms });
      return id;
    },
    clearTimeout: (id) => timers.delete(id),
    async advance(ms) {
      const end = now + ms;
      for (;;) {
        const due = [...timers.entries()].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        now = due[1].at;
        timers.delete(due[0]);
        due[1].fn();
        await settle();
      }
      now = end;
      await settle();
    },
  };
}

async function settle() {
  for (let i = 0; i < 10; i++) await Promise.resolve();
}

function saverWith(answers, options = {}) {
  const clock = fakeClock();
  const sent = [];
  const conflicts = [];
  const errors = [];
  const saver = new core.ProgressSaver({
    delay: 2000,
    maxWait: 10000,
    now: clock.now,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    send: async (body, opts) => {
      sent.push({ body: JSON.parse(JSON.stringify(body)), opts });
      const answer = answers.length ? answers.shift() : { status: 200, body: { updated_at: `t${sent.length}` } };
      if (answer instanceof Error) throw answer;
      return typeof answer === "function" ? answer(body) : answer;
    },
    onConflict: (current) => conflicts.push(current),
    onError: (error) => errors.push(error),
    ...options,
  });
  return { saver, clock, sent, conflicts, errors };
}

const at = (page) => ({ file_id: "f", locator: core.pageLocator("pdf", page, 100) });

test("saves after changes stop, once, with the last position", async () => {
  const { saver, clock, sent } = saverWith([]);
  saver.adopt({ updated_at: "t0", locator: at(1).locator, file_id: "f" });
  saver.update(at(1));
  await clock.advance(5000);
  assert.equal(sent.length, 0, "the position the server already has isn't sent");
  saver.update(at(2));
  await clock.advance(1000);
  saver.update(at(3));
  await clock.advance(1999);
  assert.equal(sent.length, 0);
  await clock.advance(1);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body.locator.page, 3);
  assert.equal(sent[0].body.base_updated_at, "t0");
  assert.equal(sent[0].body.file_id, "f");
  assert.equal(sent[0].body.percent, core.pageLocator("pdf", 3, 100).total_progression);
  saver.update(at(4));
  await clock.advance(2000);
  assert.equal(sent[1].body.base_updated_at, "t1", "the next save builds on the last answer");
});

test("keeps saving at least every maxWait while changes keep coming (audio playing)", async () => {
  const { saver, clock, sent } = saverWith([]);
  for (let i = 1; i <= 50; i++) {
    saver.update(at(i));
    await clock.advance(500);
  }
  assert.ok(sent.length >= 2 && sent.length <= 3, `saved ${sent.length} times in 25 s`);
});

test("flush saves now (pause, page hide), keepalive passed on", async () => {
  const { saver, sent } = saverWith([]);
  saver.update(at(7));
  await saver.flush({ keepalive: true });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].opts.keepalive, true);
  await saver.flush();
  assert.equal(sent.length, 1, "nothing new to save");
});

test("extra fields (the audio's place) go along", async () => {
  const { saver, sent } = saverWith([]);
  saver.update({ ...at(2), extra: { audio_file_id: "a", audio_seconds: 12.5 } });
  await saver.flush();
  assert.equal(sent[0].body.audio_seconds, 12.5);
});

test("a 409 hands the other device's place over and stops saving until answered", async () => {
  const theirs = { file_id: "f", locator: at(40).locator, percent: 0.4, device_name: "Pixel 8", updated_at: "t9" };
  const { saver, clock, sent, conflicts } = saverWith([{ status: 409, body: { detail: "a newer update is already saved", current: theirs } }]);
  saver.adopt({ updated_at: "t0" });
  saver.update(at(5));
  await saver.flush();
  assert.equal(conflicts.length, 1);
  assert.equal(conflicts[0].device_name, "Pixel 8");
  saver.update(at(6));
  await clock.advance(30000);
  assert.equal(sent.length, 1, "nothing is sent while the question is open");
  const chosen = await saver.resolve("theirs");
  assert.equal(chosen.locator.page, 40);
  assert.equal(saver.base, "t9");
  saver.update(at(41));
  await saver.flush();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.base_updated_at, "t9", "saved on top of theirs");
});

test("after a 409, staying here saves this device's place over the other", async () => {
  const theirs = { file_id: "f", locator: at(40).locator, device_name: "Kobo", updated_at: "t9" };
  const { saver, sent } = saverWith([{ status: 409, body: { detail: "stale", current: theirs } }]);
  saver.update(at(5));
  await saver.flush();
  await saver.resolve("mine");
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.locator.page, 5);
  assert.equal(sent[1].body.base_updated_at, "t9");
});

test("a failed save is tried again with the next change; a 4xx is reported", async () => {
  const { saver, sent, errors } = saverWith([new Error("offline"), { status: 503, body: {} }, { status: 422, body: { detail: "bad" } }]);
  saver.update(at(2));
  await saver.flush();
  assert.equal(errors.length, 1);
  await saver.flush();
  assert.equal(sent.length, 2, "tried again");
  assert.equal(errors[1].status, 503);
  await saver.flush();
  assert.equal(sent.length, 3, "a 5xx is tried again too");
  assert.equal(errors[2].message, "bad");
  await saver.flush();
  assert.equal(sent.length, 3, "a 4xx isn't");
});

test("saves never overlap", async () => {
  let release;
  const slow = () => new Promise((resolve) => { release = () => resolve({ status: 200, body: { updated_at: "t1" } }); });
  const { saver, sent } = saverWith([slow]);
  saver.update(at(2));
  const first = saver.flush();
  await settle();
  saver.update(at(3));
  const second = saver.flush();
  await settle();
  assert.equal(sent.length, 1, "the second waits");
  release();
  await first;
  await second;
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.base_updated_at, "t1");
});

test("leaving the page saves at once, aborting the older save in flight", async () => {
  const signals = [];
  const hang = (body, opts) => new Promise((resolve, reject) => {
    opts.signal.addEventListener("abort", () => reject(new Error("aborted")));
  });
  const { saver, sent, errors } = saverWith([hang], {
    send: async (body, opts) => {
      sent.push({ body: JSON.parse(JSON.stringify(body)), opts });
      signals.push(opts.signal);
      return sent.length === 1 ? hang(body, opts) : { status: 200, body: { updated_at: "t2" } };
    },
  });
  saver.update(at(2));
  const first = saver.flush();
  await settle();
  assert.equal(sent.length, 1);
  await saver.leave(at(3));
  assert.equal(sent.length, 2, "sent without waiting for the first");
  assert.equal(sent[1].body.locator.page, 3);
  assert.equal(sent[1].opts.keepalive, true);
  assert.ok(signals[0].aborted, "the older save was aborted");
  assert.ok(!signals[1].aborted);
  await first;
  assert.equal(errors.length, 0, "an aborted save isn't an error");
  assert.equal(saver.base, "t2");
  await saver.leave(at(3));
  assert.equal(sent.length, 2, "nothing new: nothing sent");
});

test("leaving with nothing new still sends what is waiting", async () => {
  const { saver, sent } = saverWith([]);
  saver.update(at(4));
  await saver.leave(null);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body.locator.page, 4);
});

test("the server's place is found in each conflict body shape", () => {
  const place = { locator: { type: "pdf", page: 1 } };
  assert.equal(core.conflictBody({ current: place }), place);
  assert.equal(core.conflictBody({ detail: { current: place } }), place);
  assert.equal(core.conflictBody(place), place);
  assert.equal(core.conflictBody({ detail: "x" }), null);
  assert.equal(core.conflictBody(null), null);
});

function plain(value) {
  const copy = JSON.parse(JSON.stringify(value));
  if (copy && !Array.isArray(copy)) delete copy.track;
  return copy;
}
