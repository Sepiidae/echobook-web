// EchoBook comic view (CBZ): page images from /media, one at a time or as two-page spreads,
// left to right or right to left (manga), fitted to the page, the width or shown at full size.
// The page list comes from the server (GET /books/{id}/files/{fid}/pages), in reading order.
(function (root) {
  "use strict";
  const core = root.EchoBookCore;

  // Pages shown together in a spread: the cover alone, then pairs (2-3, 4-5, ...). 1-based.
  function spreadOf(page, pages, spread) {
    if (!spread || page <= 1) return [page];
    const first = page % 2 === 0 ? page : page - 1;
    return first + 1 <= pages ? [first, first + 1] : [first];
  }

  class ComicView {
    // options: {container, bookId, fileId, pages: [{path, ...}], onRelocate}
    constructor(options) {
      this.container = options.container;
      this.bookId = options.bookId;
      this.fileId = options.fileId;
      this.list = options.pages || [];
      this.pages = Math.max(1, this.list.length);
      this.onRelocate = options.onRelocate || (() => {});
      this.settings = { fit: "page", spread: false, rtl: false };
      this.page = 1;
      this.toc = [];
      this.container.classList.add("eb-comic");
    }

    async open() {
      if (!this.list.length) throw new Error("This comic has no pages.");
      let start = null;
      this.container.addEventListener("touchstart", (event) => {
        const t = event.changedTouches[0];
        start = { x: t.clientX, y: t.clientY };
      }, { passive: true });
      this.container.addEventListener("touchend", (event) => {
        if (!start) return;
        const t = event.changedTouches[0];
        const dx = t.clientX - start.x;
        const dy = t.clientY - start.y;
        start = null;
        if (this.settings.fit === "page" && Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) {
          // Swipe left = the page to the right of this one.
          if ((dx < 0) !== this.settings.rtl) this.next();
          else this.prev();
        }
      }, { passive: true });
      this.container.addEventListener("click", (event) => {
        const x = event.offsetX / Math.max(1, this.container.clientWidth);
        if (x < 0.3) this.settings.rtl ? this.next() : this.prev();
        else if (x > 0.7) this.settings.rtl ? this.prev() : this.next();
      });
      return { toc: [] };
    }

    url(page) {
      const entry = this.list[page - 1];
      return (root.path_prefix || "") + core.entryUrl(this.bookId, this.fileId, entry.path);
    }

    render() {
      const shown = spreadOf(this.page, this.pages, this.settings.spread);
      const ordered = this.settings.rtl ? [...shown].reverse() : shown;
      const row = document.createElement("div");
      row.className = `eb-comic-row eb-fit-${this.settings.fit}`;
      row.setAttribute("dir", "ltr");
      for (const number of ordered) {
        const img = document.createElement("img");
        img.src = this.url(number);
        img.alt = `Page ${number} of ${this.pages}`;
        img.decoding = "async";
        img.draggable = false;
        if (shown.length > 1) img.classList.add("eb-half");
        row.append(img);
      }
      this.container.replaceChildren(row);
      this.container.scrollTop = 0;
      // Fetch the next pages ahead.
      for (const ahead of [shown[shown.length - 1] + 1, shown[shown.length - 1] + 2]) {
        if (ahead <= this.pages) new Image().src = this.url(ahead);
      }
    }

    get locator() {
      return core.pageLocator("comic", this.page, this.pages);
    }

    report() {
      const locator = this.locator;
      const shown = spreadOf(this.page, this.pages, this.settings.spread);
      const label = shown.length > 1 ? `Pages ${shown[0]}–${shown[1]} of ${this.pages}` : `Page ${this.page} of ${this.pages}`;
      this.onRelocate({ locator, percent: locator.total_progression, label, page: this.page, pages: this.pages });
    }

    show(page) {
      this.page = core.clamp(Math.floor(page) || 1, 1, this.pages);
      this.render();
      this.report();
    }

    next() {
      const shown = spreadOf(this.page, this.pages, this.settings.spread);
      const after = shown[shown.length - 1] + 1;
      if (after <= this.pages) this.show(after);
    }

    prev() {
      const shown = spreadOf(this.page, this.pages, this.settings.spread);
      if (shown[0] <= 1) return;
      this.show(spreadOf(shown[0] - 1, this.pages, this.settings.spread)[0]);
    }

    goTo(locator) {
      this.show(locator && locator.page ? locator.page : 1);
    }

    goToPercent(percent) {
      this.show(1 + Math.round(core.clamp(percent, 0, 1) * (this.pages - 1)));
    }

    set(changes) {
      Object.assign(this.settings, changes);
      this.show(spreadOf(this.page, this.pages, this.settings.spread)[0]);
    }

    readAlong(text, follow) {
      if (follow && text && text.page && text.page !== this.page) this.show(text.page);
    }

    clearReadAlong() {}

    selection() {
      return null;
    }

    setHighlights() {}

    async search() {
      return [];
    }
  }

  root.EchoBookComic = { ComicView, spreadOf };
})(typeof window !== "undefined" ? window : globalThis);
