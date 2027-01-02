// EchoBook PDF view, on pdf.js (Apache-2.0, vendored under static/vendor/pdfjs with its
// licence). The PDF streams from /media with Range requests. pdf.js is used as a renderer only:
// no viewer, no scripting sandbox (PDF JavaScript never runs) and no eval.
(function (root) {
  "use strict";
  const core = root.EchoBookCore;
  const BASE = "/static/echobook/vendor/pdfjs/";

  // What pdf.js is told: everything it may fetch comes from this server (CMaps for CJK text,
  // standard fonts, the JPEG 2000 / JBIG2 decoders and colour profiles, all vendored in
  // static/vendor/pdfjs), and no eval, XFA or scripting.
  function documentOptions(url, prefix = "") {
    const base = prefix + BASE;
    return {
      url: prefix + url,
      isEvalSupported: false,
      enableXfa: false,
      disableAutoFetch: true,
      withCredentials: true,
      cMapUrl: base + "cmaps/",
      cMapPacked: true,
      standardFontDataUrl: base + "standard_fonts/",
      wasmUrl: base + "wasm/",
      iccUrl: base + "iccs/",
    };
  }

  class PdfView {
    // options: {container, url, onRelocate}
    constructor(options) {
      this.container = options.container;
      this.url = options.url;
      this.onRelocate = options.onRelocate || (() => {});
      this.settings = { fit: "page", theme: "light" };
      this.page = 1;
      this.pages = 1;
      this.toc = [];
      this.texts = new Map();
      this.rendering = null;
      this.canvas = document.createElement("canvas");
      this.canvas.setAttribute("role", "img");
      this.container.replaceChildren(this.canvas);
    }

    async open() {
      const prefix = root.path_prefix || "";
      const lib = await import(prefix + BASE + "pdf.min.mjs");
      lib.GlobalWorkerOptions.workerSrc = prefix + BASE + "pdf.worker.min.mjs";
      this.lib = lib;
      this.pdf = await lib.getDocument(documentOptions(this.url, prefix)).promise;
      this.pages = this.pdf.numPages;
      try {
        this.toc = await this.outline(await this.pdf.getOutline(), 0);
      } catch (error) {
        this.toc = [];
      }
      new ResizeObserver(() => this.render()).observe(this.container);
      return { toc: this.toc };
    }

    async outline(items, level) {
      const out = [];
      for (const item of items || []) {
        let page = null;
        try {
          const dest = typeof item.dest === "string" ? await this.pdf.getDestination(item.dest) : item.dest;
          if (dest && dest[0]) page = (await this.pdf.getPageIndex(dest[0])) + 1;
        } catch (error) {
          page = null;
        }
        out.push({ title: item.title || "Untitled", level, page });
        out.push(...(await this.outline(item.items, level + 1)));
      }
      return out;
    }

    async render() {
      if (!this.pdf) return;
      const number = this.page;
      const page = await this.pdf.getPage(number);
      const base = page.getViewport({ scale: 1 });
      const width = Math.max(1, this.container.clientWidth);
      const height = Math.max(1, this.container.clientHeight);
      const scale = this.settings.fit === "width" ? width / base.width : Math.min(width / base.width, height / base.height);
      const ratio = root.devicePixelRatio || 1;
      const viewport = page.getViewport({ scale: scale * ratio });
      if (this.rendering) this.rendering.cancel();
      const canvas = this.canvas;
      canvas.width = Math.floor(viewport.width);
      canvas.height = Math.floor(viewport.height);
      canvas.style.width = `${Math.floor(viewport.width / ratio)}px`;
      canvas.style.height = `${Math.floor(viewport.height / ratio)}px`;
      canvas.style.filter = this.settings.theme === "dark" ? "invert(0.9) hue-rotate(180deg)" : this.settings.theme === "sepia" ? "sepia(0.35)" : "";
      canvas.setAttribute("aria-label", `Page ${number} of ${this.pages}`);
      this.rendering = page.render({ canvasContext: canvas.getContext("2d"), viewport });
      try {
        await this.rendering.promise;
      } catch (error) {
        // Cancelled by a newer render.
      }
      this.rendering = null;
    }

    get locator() {
      return core.pageLocator("pdf", this.page, this.pages);
    }

    report() {
      const locator = this.locator;
      this.onRelocate({ locator, percent: locator.total_progression, label: `Page ${this.page} of ${this.pages}`, page: this.page, pages: this.pages });
    }

    async show(page) {
      this.page = core.clamp(Math.floor(page) || 1, 1, this.pages);
      this.container.scrollTop = 0;
      this.report();
      await this.render();
    }

    next() {
      if (this.page < this.pages) return this.show(this.page + 1);
    }

    prev() {
      if (this.page > 1) return this.show(this.page - 1);
    }

    goTo(locator) {
      return this.show(locator && locator.page ? locator.page : 1);
    }

    goToPercent(percent) {
      return this.show(1 + Math.round(core.clamp(percent, 0, 1) * (this.pages - 1)));
    }

    set(changes) {
      Object.assign(this.settings, changes);
      this.render();
    }

    // Read-along on a PDF is by page.
    readAlong(text, follow) {
      if (follow && text && text.page && text.page !== this.page) this.show(text.page);
    }

    clearReadAlong() {}

    selection() {
      return null;
    }

    setHighlights() {}

    async search(query, limit = 100) {
      const needle = String(query || "").trim().toLowerCase();
      const results = [];
      if (!needle || !this.pdf) return results;
      for (let number = 1; number <= this.pages && results.length < limit; number++) {
        if (!this.texts.has(number)) {
          const content = await (await this.pdf.getPage(number)).getTextContent();
          this.texts.set(number, content.items.map((item) => item.str || "").join(" "));
        }
        const text = this.texts.get(number);
        const at = text.toLowerCase().indexOf(needle);
        if (at >= 0) {
          results.push({
            label: `Page ${number}`,
            snippet: `…${text.slice(Math.max(0, at - 40), at + needle.length + 60)}…`,
            locator: core.pageLocator("pdf", number, this.pages),
          });
        }
      }
      return results;
    }
  }

  root.EchoBookPdf = { PdfView, documentOptions, BASE };
})(typeof window !== "undefined" ? window : globalThis);
