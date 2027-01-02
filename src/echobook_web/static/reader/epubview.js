// EchoBook EPUB view: a small renderer, written for EchoBook, that never runs a book's code.
//
// - Every entry (container.xml, the OPF, chapters, styles, images, fonts) is fetched one at a
//   time through this web server's session-checked route (`/media/books/{id}/files/{fid}/
//   entries/{path}`), never from the API and never as a whole zip.
// - A chapter is parsed with DOMParser (an inert document: nothing in it runs or loads), then
//   cleaned: scripts, frames, objects, forms, <base>, <meta>, <link>, event-handler attributes
//   and javascript: URLs are removed, links become inert (handled here), and images, styles and
//   fonts are pointed at the route above.
// - It is shown in an iframe with `sandbox="allow-same-origin"` and never `allow-scripts`, so
//   even something the cleaning missed can't run; the frame's document also carries a
//   Content-Security-Policy (CONTENT_CSP) that allows no scripts and nothing from elsewhere.
//   allow-same-origin only lets this page lay the chapter out and highlight it.
//
// Paginated (CSS columns, one page per frame width) or scrolled; themes, font size and family;
// table of contents; search; positions as the server's EPUB locators (href + progression, plus
// `char`, the characters of text before the position).
(function (root) {
  "use strict";
  const core = root.EchoBookCore;

  const SANDBOX = "allow-same-origin";
  const CONTENT_CSP =
    "default-src 'none'; script-src 'none'; object-src 'none'; frame-src 'none'; " +
    "form-action 'none'; base-uri 'none'; img-src 'self' data: blob:; " +
    "style-src 'self' 'unsafe-inline'; font-src 'self' data:; media-src 'none'";
  const DROP = new Set([
    "script", "iframe", "frame", "frameset", "object", "embed", "applet", "form", "base", "meta",
    "link", "noscript", "audio", "video", "portal", "template", "set", "animate",
    "animatemotion", "animatetransform", "handler", "listener",
  ]);
  const REMOVED_ATTRIBUTES = new Set(["srcdoc", "formaction", "action", "ping", "poster", "background", "srcset"]);
  const OPS = "http://www.idpf.org/2007/ops";
  const XLINK = "http://www.w3.org/1999/xlink";
  const THEMES = {
    light: { bg: "#ffffff", fg: "#1c1b1f", link: "#4f378b", mark: "rgba(255, 213, 79, 0.55)" },
    sepia: { bg: "#f4ecd8", fg: "#5b4636", link: "#7d5260", mark: "rgba(255, 183, 77, 0.5)" },
    dark: { bg: "#121212", fg: "#e6e1e5", link: "#d0bcff", mark: "rgba(255, 213, 79, 0.35)" },
  };
  const FAMILIES = {
    book: "",
    serif: "Georgia, 'Times New Roman', serif",
    sans: "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif",
    mono: "ui-monospace, Menlo, Consolas, monospace",
  };

  function unsafeUrl(value) {
    const cleaned = String(value).replace(/[\u0000-\u0020]/g, "").toLowerCase();
    return /^(javascript|vbscript|data:text\/html|data:image\/svg)/.test(cleaned);
  }

  // Remove everything that could run, load from elsewhere, or navigate, from `doc` (a chapter
  // at `path` in the archive); point resources at `urlOf(path)`.
  function sanitize(doc, path, urlOf) {
    // The URLs made here, so none is ever taken for a path in the book and resolved again.
    const made = new Set();
    const point = (target) => {
      const url = urlOf(target);
      made.add(url);
      return url;
    };
    point.made = made;
    const all = Array.from(doc.getElementsByTagName("*"));
    for (const element of all) {
      const name = (element.localName || "").toLowerCase();
      if (DROP.has(name)) {
        if (!(name === "link" && /stylesheet/i.test(element.getAttribute("rel") || ""))) {
          element.remove();
        }
        continue;
      }
      for (const attribute of Array.from(element.attributes)) {
        const attr = attribute.name.toLowerCase();
        const local = (attribute.localName || attr).toLowerCase();
        if (attr.startsWith("on") || REMOVED_ATTRIBUTES.has(local) || unsafeUrl(attribute.value)) {
          element.removeAttributeNode(attribute);
        }
      }
      if (name === "img" && svgTarget(path, element.getAttribute("src"))) {
        // Shown later from a cleaned copy (see svgUrl): never straight from the book.
        element.setAttribute("data-eb-svg", svgTarget(path, element.getAttribute("src")));
        element.removeAttribute("src");
      } else if (name === "image" && svgTarget(path, element.getAttribute("href") ?? element.getAttributeNS(XLINK, "href"))) {
        element.setAttribute("data-eb-svg", svgTarget(path, element.getAttribute("href") ?? element.getAttributeNS(XLINK, "href")));
        element.removeAttribute("href");
        element.removeAttributeNS(XLINK, "href");
      } else if (name === "img" || name === "input") {
        rewrite(element, "src", path, point);
      } else if (name === "image" || name === "use" || name === "feimage") {
        // Every href, plain or xlink:, rewritten exactly once (one pass over the attributes:
        // reading `xlink:href` by name and then by namespace would see the same attribute twice).
        for (const attribute of Array.from(element.attributes)) {
          if ((attribute.localName || attribute.name).toLowerCase() !== "href") continue;
          if (name === "use" && attribute.value.trim().startsWith("#")) continue;
          const value = pointAt(path, attribute.value, point);
          if (value === null) element.removeAttributeNode(attribute);
          else attribute.value = value;
        }
      } else if (name === "a" || name === "area") {
        const href = element.getAttribute("href") ?? element.getAttributeNS(XLINK, "href");
        element.removeAttribute("href");
        element.removeAttributeNS(XLINK, "href");
        element.removeAttribute("target");
        if (href) {
          element.setAttribute("data-eb-href", href);
          element.setAttribute("role", "link");
          element.setAttribute("tabindex", "0");
        }
      } else if (name === "style") {
        element.textContent = rewriteCss(element.textContent || "", path, point);
      }
      const style = element.getAttribute("style");
      if (style && /url\s*\(|expression|@import/i.test(style)) {
        element.setAttribute("style", rewriteCss(style, path, point));
      }
    }
    return doc;
  }

  // The archive path of an SVG image, or null.
  function svgTarget(path, value) {
    if (value === null || value === undefined) return null;
    const target = core.resolvePath(path, value);
    return target && /\.svgz?$/i.test(target) ? target : null;
  }

  // An SVG from a book, made safe to show as an image: scripts, foreign content, handlers and
  // every reference outside the image itself removed. It is only ever shown through <img> (from
  // a blob: URL typed image/svg+xml), where SVG can neither run script nor load anything, so
  // this cleaning is a second line. Returns the SVG text, or null if it doesn't parse.
  function cleanSvg(text) {
    const doc = new DOMParser().parseFromString(String(text), "image/svg+xml");
    if (doc.getElementsByTagName("parsererror").length || !doc.documentElement) return null;
    for (const element of Array.from(doc.getElementsByTagName("*"))) {
      const name = (element.localName || "").toLowerCase();
      if (DROP.has(name) || name === "foreignobject" || name === "style") {
        element.remove();
        continue;
      }
      for (const attribute of Array.from(element.attributes)) {
        const attr = attribute.name.toLowerCase();
        const local = (attribute.localName || attr).toLowerCase();
        const value = attribute.value.trim();
        const outside = (local === "href" || local === "src") && !value.startsWith("#") && !INLINE_DATA.test(value);
        if (attr.startsWith("on") || outside || unsafeUrl(value) || (local === "style" && /url\s*\(|@import/i.test(value))) {
          element.removeAttributeNode(attribute);
        }
      }
    }
    return new XMLSerializer().serializeToString(doc);
  }

  function rewrite(element, attr, path, point) {
    const value = element.getAttribute(attr);
    if (value === null) return;
    const rewritten = pointAt(path, value, point);
    if (rewritten === null) element.removeAttribute(attr);
    else if (rewritten !== value) element.setAttribute(attr, rewritten);
  }

  // What a resource reference in the book becomes: the proxy URL of the entry it names, or null
  // to drop it. A URL already made (`point.made`) and inline images (data:) stay as they are:
  // they are never resolved as paths in the book again.
  function pointAt(path, value, point) {
    const trimmed = String(value).trim();
    if (point.made && point.made.has(trimmed)) return trimmed;
    if (INLINE_DATA.test(trimmed)) return trimmed;
    const target = core.resolvePath(path, trimmed);
    return target === null ? null : point(target);
  }

  // CSS escapes that spell ordinary characters ("u\72l(", "\40import") are decoded first, so a
  // disguised url( or @import can't slip past. Escaped quotes, backslashes and line breaks stay
  // escaped, so strings keep their shape.
  function unescapeCss(css) {
    return String(css).replace(/\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\([^0-9a-fA-F\n\r\f])/g, (match, hex, plain) => {
      const code = hex ? parseInt(hex, 16) : null;
      const char = hex ? (code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : "\ufffd") : plain;
      return /["'\\\n\r\f]/.test(char) ? match : char;
    });
  }

  const INLINE_DATA = /^data:(image\/(png|jpe?g|gif|webp)|font\/|application\/font)/i;

  // CSS from a book: url()s (and image-set() strings) resolved against the style's own path and
  // pointed at the route; @import and anything outside the book dropped.
  function rewriteCss(css, path, urlOf) {
    const point = (value) => {
      const trimmed = value.trim();
      if (INLINE_DATA.test(trimmed)) return `url("${trimmed}")`;
      if (urlOf.made && urlOf.made.has(trimmed)) return `url("${trimmed}")`;
      const target = core.resolvePath(path, trimmed);
      return target === null ? "none" : `url("${urlOf(target)}")`;
    };
    return unescapeCss(css)
      .replace(/@import[^;]*;?/gi, "")
      .replace(/expression\s*\(/gi, "(")
      .replace(/url\(\s*(['"]?)([^'")]*)\1\s*\)/gi, (match, quote, value) => point(value))
      .replace(/((?:-webkit-)?image-set)\(((?:[^()]|\([^()]*\))*)\)/gi, (match, name, args) => {
        const rewritten = args.replace(/(^|,)(\s*)(['"])([^'"]*)\3/g, (m, lead, space, q, value) => `${lead}${space}${point(value)}`);
        return `${name}(${rewritten})`;
      });
  }

  function parse(text, type) {
    const parser = new DOMParser();
    if (/xml/i.test(type || "application/xhtml+xml")) {
      const doc = parser.parseFromString(text, "application/xhtml+xml");
      if (!doc.getElementsByTagName("parsererror").length) return doc;
    }
    return parser.parseFromString(text, "text/html");
  }

  // Text nodes in reading order, leaving out styles and the like (what `char` counts).
  function textNodes(rootNode) {
    const doc = rootNode.ownerDocument || rootNode;
    const walker = doc.createTreeWalker(rootNode, 4 /* SHOW_TEXT */, {
      acceptNode(node) {
        const parent = node.parentNode && node.parentNode.localName;
        return parent === "style" || parent === "title" ? 2 /* REJECT */ : 1 /* ACCEPT */;
      },
    });
    const out = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) out.push(node);
    return out;
  }

  function charOffset(rootNode, container, offset) {
    let point = null;
    if (container.nodeType !== 3) {
      point = rootNode.ownerDocument.createRange();
      point.setStart(container, offset);
    }
    let total = 0;
    for (const node of textNodes(rootNode)) {
      if (node === container) return total + offset;
      // A position between elements: count up to the first text node after it.
      if (point && point.comparePoint(node, 0) >= 0) return total;
      total += node.data.length;
    }
    return total;
  }

  function rangeAtChar(rootNode, start, end) {
    let total = 0;
    const doc = rootNode.ownerDocument;
    const range = doc.createRange();
    let started = false;
    for (const node of textNodes(rootNode)) {
      const length = node.data.length;
      if (!started && start < total + length) {
        range.setStart(node, Math.max(0, start - total));
        started = true;
      }
      if (started && end <= total + length) {
        range.setEnd(node, Math.max(0, Math.min(length, end - total)));
        return range;
      }
      total += length;
    }
    return started ? range : null;
  }

  // -- the reading order --------------------------------------------------------------------

  // Every spine item in order, linear or not, then any other (X)HTML in the manifest, which only
  // links reach (footnotes, say). `linear` ones are paged through and count toward progress;
  // the others are shown when a link leads there, and their positions are never saved.
  // `refs`: [{idref, linear}]; `manifest`: Map id -> {path, type, properties}.
  function buildSpine(refs, manifest) {
    const out = [];
    const seen = new Set();
    for (const ref of refs) {
      const item = manifest.get(ref.idref);
      if (!item || !item.path || !/html|xml/.test(item.type) || seen.has(item.path)) continue;
      seen.add(item.path);
      out.push({ ...item, linear: ref.linear !== "no" });
    }
    for (const item of manifest.values()) {
      if (!item.path || !/html/.test(item.type) || seen.has(item.path)) continue;
      if ((item.properties || []).includes("nav")) continue;
      seen.add(item.path);
      out.push({ ...item, linear: false });
    }
    return out;
  }

  // The next (step 1) or previous (step -1) linear item from `index`, or -1.
  function linearNeighbour(spine, index, step) {
    for (let i = index + step; i >= 0 && i < spine.length; i += step) {
      if (spine[i].linear) return i;
    }
    return -1;
  }

  // Where item `index` sits among the linear items: {index, length} (for total_progression).
  function linearPosition(spine, index) {
    let before = 0;
    let length = 0;
    for (const [i, item] of spine.entries()) {
      if (!item.linear) continue;
      if (i < index) before++;
      length++;
    }
    return { index: before, length: Math.max(1, length) };
  }

  // The linear item at `share` (0..1) of the book, and how far into it: {index, progression}.
  function linearAt(spine, share) {
    const linear = spine.map((item, i) => (item.linear ? i : -1)).filter((i) => i >= 0);
    if (!linear.length) return { index: 0, progression: 0 };
    const at = core.clamp(Number(share) || 0, 0, 1) * linear.length;
    const k = Math.min(linear.length - 1, Math.floor(at));
    return { index: linear[k], progression: core.clamp(at - k, 0, 1) };
  }

  class EpubView {
    // options: {frame (an <iframe sandbox="allow-same-origin">), bookId, fileId,
    //           onRelocate(position), onTap({href, fragment, char}) -> bool, onReady}
    constructor(options) {
      this.frame = options.frame;
      this.bookId = options.bookId;
      this.fileId = options.fileId;
      this.onRelocate = options.onRelocate || (() => {});
      this.onTap = options.onTap || (() => false);
      this.onLink = options.onLink || ((href) => window.open(href, "_blank", "noopener,noreferrer"));
      this.settings = { theme: "light", size: 100, family: "book", flow: "paginated" };
      this.spine = [];
      this.toc = [];
      this.index = -1;
      this.page = 0;
      this.texts = new Map(); // path -> text, for search
      this.css = new Map();
      this.highlights = [];
      this.active = null;
      this.rendering = Promise.resolve();
      // The frame must never run scripts, whatever set it up.
      if (this.frame.getAttribute("sandbox") !== SANDBOX) this.frame.setAttribute("sandbox", SANDBOX);
    }

    urlOf(path) {
      return (root.path_prefix || "") + core.entryUrl(this.bookId, this.fileId, path);
    }

    async fetchText(path) {
      const response = await fetch(this.urlOf(path), { credentials: "same-origin" });
      if (!response.ok) throw new Error(`${path}: ${response.status}`);
      return response.text();
    }

    async open() {
      const container = parse(await this.fetchText("META-INF/container.xml"), "application/xml");
      const rootfile = container.getElementsByTagName("rootfile")[0];
      const opfPath = rootfile && rootfile.getAttribute("full-path");
      if (!opfPath) throw new Error("This EPUB has no package document.");
      const opf = parse(await this.fetchText(opfPath), "application/xml");
      const manifest = new Map();
      for (const item of Array.from(opf.getElementsByTagName("item"))) {
        manifest.set(item.getAttribute("id"), {
          path: core.resolvePath(opfPath, item.getAttribute("href") || ""),
          type: item.getAttribute("media-type") || "",
          properties: (item.getAttribute("properties") || "").split(/\s+/),
        });
      }
      const spineElement = opf.getElementsByTagName("spine")[0];
      this.direction = spineElement && spineElement.getAttribute("page-progression-direction") === "rtl" ? "rtl" : "ltr";
      const refs = Array.from(opf.getElementsByTagName("itemref")).map((ref) => ({
        idref: ref.getAttribute("idref"),
        linear: ref.getAttribute("linear"),
      }));
      this.spine = buildSpine(refs, manifest);
      if (!this.spine.some((item) => item.linear)) throw new Error("This EPUB has nothing to read.");
      const nav = Array.from(manifest.values()).find((item) => item.properties.includes("nav"));
      const ncx = spineElement && manifest.get(spineElement.getAttribute("toc"));
      try {
        if (nav) this.toc = this.navToc(parse(await this.fetchText(nav.path), nav.type), nav.path);
        if (!this.toc.length && ncx) this.toc = this.ncxToc(parse(await this.fetchText(ncx.path), "application/xml"), ncx.path);
      } catch (error) {
        this.toc = [];
      }
      return { toc: this.toc, spine: this.spine.filter((s) => s.linear).map((s) => s.path), direction: this.direction };
    }

    navToc(doc, path) {
      const navs = Array.from(doc.getElementsByTagName("nav"));
      const toc = navs.find((n) => (n.getAttributeNS(OPS, "type") || n.getAttribute("epub:type") || "").split(/\s+/).includes("toc")) || navs[0];
      const out = [];
      const walk = (list, level) => {
        for (const li of Array.from(list.children).filter((c) => c.localName === "li")) {
          const link = Array.from(li.children).find((c) => c.localName === "a" || c.localName === "span");
          if (link) {
            const href = link.getAttribute("href");
            out.push({
              title: (link.textContent || "").replace(/\s+/g, " ").trim() || "Untitled",
              level,
              href: href ? core.resolvePath(path, href) : null,
              fragment: href ? core.fragmentOf(href) : "",
            });
          }
          const sub = Array.from(li.children).find((c) => c.localName === "ol" || c.localName === "ul");
          if (sub) walk(sub, level + 1);
        }
      };
      const list = toc && Array.from(toc.children).find((c) => c.localName === "ol" || c.localName === "ul");
      if (list) walk(list, 0);
      return out;
    }

    ncxToc(doc, path) {
      const out = [];
      const walk = (parent, level) => {
        for (const point of Array.from(parent.children).filter((c) => c.localName === "navPoint")) {
          const label = point.getElementsByTagName("text")[0];
          const content = point.getElementsByTagName("content")[0];
          const src = content && content.getAttribute("src");
          out.push({
            title: ((label && label.textContent) || "").trim() || "Untitled",
            level,
            href: src ? core.resolvePath(path, src) : null,
            fragment: src ? core.fragmentOf(src) : "",
          });
          walk(point, level + 1);
        }
      };
      const map = doc.getElementsByTagName("navMap")[0];
      if (map) walk(map, 0);
      return out;
    }

    // -- showing a chapter -------------------------------------------------------------------

    get doc() {
      return this.frame.contentDocument;
    }

    get width() {
      return Math.max(1, Math.round(this.frame.clientWidth));
    }

    get height() {
      return Math.max(1, Math.round(this.frame.clientHeight));
    }

    async chapter(index) {
      const item = this.spine[index];
      const text = await this.fetchText(item.path);
      const doc = sanitize(parse(text, item.type), item.path, (p) => this.urlOf(p));
      const styles = [];
      for (const link of Array.from(doc.getElementsByTagName("link"))) {
        const target = core.resolvePath(item.path, link.getAttribute("href") || "");
        link.remove();
        if (target === null) continue;
        if (!this.css.has(target)) {
          this.css.set(target, this.fetchText(target).then((css) => rewriteCss(css, target, (p) => this.urlOf(p))).catch(() => ""));
        }
        styles.push(await this.css.get(target));
      }
      for (const style of Array.from(doc.getElementsByTagName("style"))) {
        styles.push(style.textContent || "");
        style.remove();
      }
      return { item, doc, styles };
    }

    // Load a fresh, empty, locked-down document into the frame.
    blank() {
      return new Promise((resolve) => {
        const done = () => {
          this.frame.removeEventListener("load", done);
          resolve();
        };
        this.frame.addEventListener("load", done);
        this.frame.srcdoc =
          '<!DOCTYPE html><html><head><meta charset="utf-8">' +
          `<meta http-equiv="Content-Security-Policy" content="${CONTENT_CSP}">` +
          "</head><body></body></html>";
      });
    }

    display(index, where) {
      const run = this.rendering.then(() => this._display(index, where));
      this.rendering = run.catch(() => {});
      return run;
    }

    async _display(index, where = {}) {
      const target = core.clamp(index, 0, this.spine.length - 1);
      if (target !== this.index || where.reload) {
        const { item, doc: source, styles } = await this.chapter(target);
        await this.blank();
        const doc = this.doc;
        const sourceRoot = source.documentElement;
        for (const name of ["lang", "xml:lang", "dir"]) {
          const value = sourceRoot.getAttribute(name);
          if (value) doc.documentElement.setAttribute(name === "xml:lang" ? "lang" : name, value);
        }
        for (const css of styles) {
          const style = doc.createElement("style");
          style.textContent = css;
          doc.head.append(style);
        }
        for (const id of ["eb-theme", "eb-layout"]) {
          const style = doc.createElement("style");
          style.id = id;
          doc.head.append(style);
        }
        const body = source.body || source.getElementsByTagName("body")[0];
        const imported = doc.importNode(body || sourceRoot, true);
        if (body) doc.body.replaceWith(imported);
        else doc.body.append(imported);
        this.index = target;
        this.item = item;
        this.active = null;
        await this.svgImages(doc);
        this.applySettings(false);
        // Right-to-left text lays its columns out right to left: pages go leftwards.
        this.rtl = doc.defaultView.getComputedStyle(doc.body).direction === "rtl";
        this.listen(doc);
        await this.settled(doc);
        this.paintHighlights();
      }
      this.page = 0;
      if (where.char !== undefined && where.char !== null) this.toChar(where.char);
      else if (where.fragment) this.toElement(this.doc.getElementById(where.fragment));
      else if (where.page === "last") this.toPage(Math.max(1, this.pages - 1));
      else if (where.progression !== undefined) this.toProgression(where.progression);
      else this.toPage(0);
      this.report();
    }

    // SVG images, from cleaned copies (cleanSvg) as blob: URLs.
    async svgImages(doc) {
      for (const element of Array.from(doc.querySelectorAll("[data-eb-svg]"))) {
        const url = await this.svgUrl(element.getAttribute("data-eb-svg"));
        if (!url) continue;
        if (element.localName === "img") element.setAttribute("src", url);
        else element.setAttribute("href", url);
      }
    }

    svgUrl(path) {
      this.svgs = this.svgs || new Map();
      if (!this.svgs.has(path)) {
        this.svgs.set(path, this.fetchText(path).then((text) => {
          const clean = cleanSvg(text);
          return clean === null ? null : URL.createObjectURL(new Blob([clean], { type: "image/svg+xml" }));
        }).catch(() => null));
      }
      return this.svgs.get(path);
    }

    // Wait (briefly) for fonts and images, which change the layout.
    async settled(doc) {
      const images = Array.from(doc.images).map((img) => (img.decode ? img.decode().catch(() => {}) : null));
      const fonts = doc.fonts && doc.fonts.ready ? doc.fonts.ready : null;
      await Promise.race([Promise.all([...images, fonts]), new Promise((r) => setTimeout(r, 1500))]);
    }

    listen(doc) {
      doc.addEventListener("click", (event) => this.click(event));
      doc.addEventListener("keydown", (event) => root.dispatchEvent(new KeyboardEvent("keydown", event)));
      let start = null;
      doc.addEventListener("touchstart", (event) => {
        const t = event.changedTouches[0];
        start = { x: t.clientX, y: t.clientY, at: Date.now() };
      }, { passive: true });
      doc.addEventListener("touchend", (event) => {
        if (!start) return;
        const t = event.changedTouches[0];
        const dx = t.clientX - start.x;
        const dy = t.clientY - start.y;
        start = null;
        if (this.settings.flow === "paginated" && Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) {
          if ((dx < 0) !== !!this.rtl) this.next();
          else this.prev();
        }
      }, { passive: true });
      doc.defaultView.addEventListener("resize", () => this.relayout());
    }

    click(event) {
      const doc = this.doc;
      const link = event.target.closest && event.target.closest("[data-eb-href]");
      if (link) {
        event.preventDefault();
        const href = link.getAttribute("data-eb-href");
        const path = core.resolvePath(this.item.path, href);
        if (path === null) {
          if (/^https?:/i.test(href)) this.onLink(href);
        } else {
          const target = path || this.item.path;
          const index = this.spineIndexOf(target);
          if (index < 0) return; // not in this book: nowhere to go
          if (this.item.linear && !this.spine[index].linear) this.returnTo = this.locator;
          this.goTo({ type: "epub", href: target, fragment: core.fragmentOf(href) });
        }
        return;
      }
      const selection = doc.getSelection();
      if (selection && !selection.isCollapsed) return;
      // Read-along: tapped text seeks the audio.
      let char = null;
      const caret = doc.caretPositionFromPoint
        ? doc.caretPositionFromPoint(event.clientX, event.clientY)
        : doc.caretRangeFromPoint
          ? doc.caretRangeFromPoint(event.clientX, event.clientY)
          : null;
      if (caret) {
        const node = caret.offsetNode || caret.startContainer;
        const offset = caret.offset ?? caret.startOffset;
        if (node) char = charOffset(doc.body, node, offset);
      }
      for (let element = event.target; element && element !== doc.body; element = element.parentElement) {
        if (element.id && this.onTap({ href: this.item.path, fragment: element.id, char })) return;
      }
      if (char !== null && this.onTap({ href: this.item.path, char })) return;
      // Otherwise the sides of the page turn it.
      if (this.settings.flow === "paginated") {
        const x = event.clientX / this.width;
        const forward = this.rtl ? x < 0.25 : x > 0.75;
        const back = this.rtl ? x > 0.75 : x < 0.25;
        if (forward) this.next();
        else if (back) this.prev();
      }
    }

    // -- layout ------------------------------------------------------------------------------

    applySettings(keepPlace = true) {
      const doc = this.doc;
      if (!doc || !doc.getElementById("eb-theme")) return;
      const place = keepPlace ? this.charAtView() : null;
      const theme = THEMES[this.settings.theme] || THEMES.light;
      const family = FAMILIES[this.settings.family] || "";
      doc.getElementById("eb-theme").textContent = `
        :root { background: ${theme.bg} !important; color: ${theme.fg} !important;
                font-size: ${Number(this.settings.size) || 100}% !important; }
        body { background: transparent !important; color: inherit !important; }
        ${family ? `body, body * { font-family: ${family} !important; }` : ""}
        ${this.settings.theme !== "light" ? "body *:not(img):not(svg) { color: inherit !important; background-color: transparent !important; }" : ""}
        [data-eb-href] { color: ${theme.link} !important; text-decoration: underline; cursor: pointer; }
        .eb-readalong { background-color: ${theme.mark} !important; border-radius: 2px; }
        ::highlight(eb-readalong) { background-color: ${theme.mark}; }
        ::highlight(eb-user) { background-color: rgba(129, 199, 132, 0.45); }
        :focus-visible { outline: 2px solid ${theme.link}; }`;
      const w = this.width;
      const h = this.height;
      const margin = w < 600 ? 16 : 48;
      doc.getElementById("eb-layout").textContent = this.settings.flow === "paginated"
        ? `
        :root { margin: 0 !important; padding: 0 !important; height: ${h}px !important;
                overflow: hidden !important; column-width: ${w}px !important;
                column-gap: 0 !important; column-fill: auto !important; }
        body { margin: 0 !important; padding: 24px ${margin}px !important;
               box-sizing: border-box !important; -webkit-box-decoration-break: clone;
               box-decoration-break: clone; min-height: ${h}px; overflow: visible !important; }
        img, svg, video { max-width: 100% !important; max-height: ${h - 48}px !important;
                          object-fit: contain; break-inside: avoid; }`
        : `
        :root { margin: 0 !important; padding: 0 !important; overflow-y: auto !important; }
        body { margin: 0 auto !important; max-width: 42em; padding: 24px ${margin}px 96px !important; }
        img, svg, video { max-width: 100% !important; height: auto; }`;
      if (place !== null) {
        this.toChar(place);
        this.report();
      }
    }

    relayout() {
      if (this.index < 0) return;
      this.applySettings(true);
    }

    set(changes) {
      Object.assign(this.settings, changes);
      this.applySettings(true);
    }

    get scroller() {
      return this.doc.scrollingElement || this.doc.documentElement;
    }

    get pages() {
      if (!this.doc || this.settings.flow !== "paginated") return 1;
      return Math.max(1, Math.round(this.scroller.scrollWidth / this.width));
    }

    toPage(page) {
      if (this.settings.flow !== "paginated") {
        const max = Math.max(0, this.scroller.scrollHeight - this.scroller.clientHeight);
        this.scroller.scrollTop = page > 0 ? max : 0;
        return;
      }
      this.page = core.clamp(page, 0, this.pages - 1);
      // In right-to-left text scrollLeft runs from 0 down to negative values.
      this.scroller.scrollLeft = (this.rtl ? -1 : 1) * this.page * this.width;
    }

    // The page a box (from getBoundingClientRect, on the current page's view) falls on.
    pageOfRect(rect) {
      const current = Math.round(Math.abs(this.scroller.scrollLeft) / this.width);
      const shift = Math.floor((rect.left + 1) / this.width);
      return this.rtl ? current - shift : current + shift;
    }

    toProgression(progression) {
      if (this.settings.flow === "paginated") {
        this.toPage(core.epubPage({ progression }, this.pages));
      } else {
        const max = Math.max(0, this.scroller.scrollHeight - this.scroller.clientHeight);
        this.scroller.scrollTop = Math.round(core.clamp(progression, 0, 1) * max);
      }
    }

    toElement(element) {
      if (!element) return this.toPage(0);
      const rect = element.getBoundingClientRect();
      if (this.settings.flow === "paginated") {
        this.toPage(this.pageOfRect(rect));
      } else {
        this.scroller.scrollTop += rect.top - this.height * 0.3;
      }
    }

    toChar(char) {
      const range = rangeAtChar(this.doc.body, char, char + 1);
      if (!range) return this.toPage(0);
      const rects = range.getClientRects();
      const rect = rects.length ? rects[0] : range.getBoundingClientRect();
      if (this.settings.flow === "paginated") {
        this.toPage(this.pageOfRect(rect));
      } else {
        this.scroller.scrollTop += rect.top - 24;
      }
    }

    // Characters of text before the first one in view.
    charAtView() {
      const doc = this.doc;
      if (!doc || !doc.body) return null;
      const w = this.width;
      const h = this.height;
      let total = 0;
      const range = doc.createRange();
      for (const node of textNodes(doc.body)) {
        range.selectNodeContents(node);
        for (const rect of Array.from(range.getClientRects())) {
          const visible = this.settings.flow === "paginated"
            ? rect.right > 0 && rect.left < w && rect.width > 0
            : rect.bottom > 0 && rect.top < h && rect.height > 0;
          if (visible) return total + this.firstVisibleIn(node);
        }
        total += node.data.length;
      }
      return null;
    }

    // The first character of a text node that is on this page or after it (a paragraph may
    // start on the page before).
    firstVisibleIn(node) {
      const range = this.doc.createRange();
      const paginated = this.settings.flow === "paginated";
      let low = 0;
      let high = node.data.length - 1;
      while (low < high) {
        const mid = (low + high) >> 1;
        range.setStart(node, mid);
        range.setEnd(node, mid + 1);
        const rect = range.getBoundingClientRect();
        // On this page or a later one: to the right of its start, or to the left in RTL.
        const here = paginated ? (this.rtl ? rect.left < this.width - 1 : rect.left >= -1) : rect.bottom > 0;
        if (here) high = mid;
        else low = mid + 1;
      }
      return Math.max(0, low);
    }

    progression() {
      if (this.settings.flow === "paginated") {
        return this.pages <= 1 ? 0 : this.page / this.pages;
      }
      const max = this.scroller.scrollHeight - this.scroller.clientHeight;
      return max <= 0 ? 0 : this.scroller.scrollTop / max;
    }

    get locator() {
      if (this.index < 0) return null;
      const pages = this.settings.flow === "paginated" ? this.pages : 1000;
      const page = this.settings.flow === "paginated" ? this.page : Math.round(this.progression() * pages);
      const place = linearPosition(this.spine, this.index);
      return core.epubLocator({
        href: this.item.path,
        page,
        pages,
        spineIndex: place.index,
        spineLength: place.length,
        char: this.charAtView(),
      });
    }

    tocLabel() {
      if (!this.item) return "";
      let label = "";
      for (const entry of this.toc) {
        if (entry.href === this.item.path) {
          label = entry.title;
          break;
        }
      }
      return label;
    }

    report() {
      const locator = this.locator;
      if (!locator) return;
      this.onRelocate({
        locator,
        percent: locator.total_progression,
        // A footnote or other non-linear item: shown, but not where the reader "is".
        transient: !this.item.linear,
        label: this.tocLabel(),
        page: this.settings.flow === "paginated" ? this.page + 1 : null,
        pages: this.settings.flow === "paginated" ? this.pages : null,
      });
    }

    // -- moving ------------------------------------------------------------------------------

    // Leaving the end (or start) of an item: back to where a link came from, for a non-linear
    // item, else the next (or previous) linear one.
    async leave(step) {
      if (!this.item.linear && this.returnTo) {
        const back = this.returnTo;
        this.returnTo = null;
        return this.goTo(back);
      }
      const target = linearNeighbour(this.spine, this.index, step);
      if (target < 0) return null;
      return this.display(target, step > 0 ? { page: 0 } : this.settings.flow === "paginated" ? { page: "last" } : { progression: 1 });
    }

    async next() {
      if (this.settings.flow === "paginated") {
        if (this.page + 1 < this.pages) {
          this.toPage(this.page + 1);
          this.report();
        } else {
          await this.leave(1);
        }
        return;
      }
      const s = this.scroller;
      if (s.scrollTop + s.clientHeight >= s.scrollHeight - 2) {
        await this.leave(1);
      } else {
        s.scrollTop += s.clientHeight * 0.9;
        this.report();
      }
    }

    async prev() {
      if (this.settings.flow === "paginated") {
        if (this.page > 0) {
          this.toPage(this.page - 1);
          this.report();
        } else {
          await this.leave(-1);
        }
        return;
      }
      const s = this.scroller;
      if (s.scrollTop <= 0) {
        await this.leave(-1);
      } else {
        s.scrollTop -= s.clientHeight * 0.9;
        this.report();
      }
    }

    spineIndexOf(href) {
      return this.spine.findIndex((item) => item.path === href);
    }

    // Go to a locator. One naming an entry this book doesn't have goes nowhere (and so saves
    // nothing); one without an href goes by its total_progression.
    async goTo(locator) {
      if (!locator) return this.display(Math.max(0, linearNeighbour(this.spine, -1, 1)), {});
      let index = locator.href ? this.spineIndexOf(locator.href) : -1;
      if (index < 0) {
        if (locator.href || typeof locator.total_progression !== "number") return null;
        const found = linearAt(this.spine, locator.total_progression);
        return this.display(found.index, { progression: found.progression });
      }
      return this.display(index, {
        char: locator.char,
        fragment: locator.fragment,
        progression: locator.progression,
      });
    }

    async goToPercent(percent) {
      const found = linearAt(this.spine, percent);
      return this.display(found.index, { progression: found.progression });
    }

    // -- read-along and highlights ----------------------------------------------------------

    // Mark the text an anchor points at ({href, fragment} from Media Overlays, or {href, char,
    // char_end} from generated audio), turning to it if `follow`.
    async readAlong(text, follow) {
      if (this.index < 0 || !text) return;
      const href = text.href || (text.spine !== undefined && this.spine[text.spine] ? this.spine[text.spine].path : null);
      if (href && href !== this.item.path) {
        if (!follow) return;
        await this.goTo({ href, fragment: text.fragment, char: text.fragment ? undefined : text.char });
      }
      this.clearReadAlong();
      const doc = this.doc;
      if (text.fragment) {
        const element = doc.getElementById(text.fragment);
        this.active = element;
        if (!element) return;
        element.classList.add("eb-readalong");
        if (follow && !this.inView(element)) {
          this.toElement(element);
          this.report();
        }
      } else if (text.char !== undefined && text.char !== null) {
        const range = rangeAtChar(doc.body, text.char, text.char_end ?? text.char + 1);
        const win = this.frame.contentWindow;
        if (!range) return;
        if (win && win.CSS && win.CSS.highlights && typeof win.Highlight === "function") {
          win.CSS.highlights.set("eb-readalong", new win.Highlight(range));
        }
        const rects = range.getClientRects();
        const rect = rects.length ? rects[0] : null;
        const visible = rect && (this.settings.flow === "paginated" ? rect.left >= -1 && rect.left < this.width : rect.top >= 0 && rect.bottom <= this.height);
        if (follow && !visible) {
          this.toChar(text.char);
          this.report();
        }
      }
    }

    clearReadAlong() {
      if (this.active && this.active.isConnected) this.active.classList.remove("eb-readalong");
      this.active = null;
      const win = this.frame.contentWindow;
      if (win && win.CSS && win.CSS.highlights) win.CSS.highlights.delete("eb-readalong");
    }

    inView(element) {
      const rect = element.getBoundingClientRect();
      if (this.settings.flow === "paginated") return rect.left >= -1 && rect.left < this.width;
      return rect.top >= 0 && rect.bottom <= this.height;
    }

    // The selected text as a highlight: {locator, end_locator, text}, or null.
    selection() {
      const doc = this.doc;
      const selection = doc && doc.getSelection();
      if (!selection || selection.isCollapsed || !selection.rangeCount) return null;
      const range = selection.getRangeAt(0);
      const start = charOffset(doc.body, range.startContainer, range.startOffset);
      const end = charOffset(doc.body, range.endContainer, range.endOffset);
      const locator = this.locator;
      locator.char = start;
      selection.removeAllRanges();
      return {
        locator,
        end_locator: { type: "epub", href: this.item.path, char: end },
        text: range.toString().replace(/\s+/g, " ").trim().slice(0, 1000),
      };
    }

    setHighlights(list) {
      this.highlights = (list || []).filter((h) => h.kind === "highlight" && h.locator && h.locator.type === "epub");
      this.paintHighlights();
    }

    paintHighlights() {
      const win = this.frame.contentWindow;
      if (!win || !win.CSS || !win.CSS.highlights || typeof win.Highlight !== "function" || !this.item) return;
      const ranges = [];
      for (const h of this.highlights) {
        if (h.locator.href !== this.item.path || h.locator.char === undefined || !h.end_locator) continue;
        const range = rangeAtChar(this.doc.body, h.locator.char, h.end_locator.char);
        if (range) ranges.push(range);
      }
      win.CSS.highlights.set("eb-user", new win.Highlight(...ranges));
    }

    // -- search ------------------------------------------------------------------------------

    async plainText(index) {
      const item = this.spine[index];
      if (!this.texts.has(item.path)) {
        const doc = sanitize(parse(await this.fetchText(item.path), item.type), item.path, (p) => p);
        const body = doc.body || doc.documentElement;
        for (const style of Array.from(body.getElementsByTagName("style"))) style.remove();
        this.texts.set(item.path, textNodes(body).map((n) => n.data).join(""));
      }
      return this.texts.get(item.path);
    }

    async search(query, limit = 100) {
      const needle = String(query || "").trim().toLowerCase();
      const results = [];
      if (!needle) return results;
      for (let i = 0; i < this.spine.length && results.length < limit; i++) {
        let text;
        try {
          text = await this.plainText(i);
        } catch (error) {
          continue;
        }
        const lower = text.toLowerCase();
        for (let at = lower.indexOf(needle); at >= 0 && results.length < limit; at = lower.indexOf(needle, at + needle.length)) {
          const before = text.slice(Math.max(0, at - 40), at).replace(/\s+/g, " ");
          const after = text.slice(at + needle.length, at + needle.length + 60).replace(/\s+/g, " ");
          results.push({
            label: this.toc.find((t) => t.href === this.spine[i].path)?.title || `Section ${linearPosition(this.spine, i).index + 1}`,
            snippet: `…${before}${text.slice(at, at + needle.length)}${after}…`,
            locator: { type: "epub", href: this.spine[i].path, char: at, total_progression: linearPosition(this.spine, i).index / linearPosition(this.spine, i).length },
          });
        }
      }
      return results;
    }
  }

  root.EchoBookEpub = {
    EpubView, SANDBOX, CONTENT_CSP, sanitize, rewriteCss, unsafeUrl,
    buildSpine, linearNeighbour, linearPosition, linearAt, svgTarget, cleanSvg, unescapeCss,
  };
})(typeof window !== "undefined" ? window : globalThis);
