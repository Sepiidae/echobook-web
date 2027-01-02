// WCAG 2.1 AA contrast of every visible piece of text on a page (the layout test runs it).
(() => {
  // WCAG 2.1 AA for every visible piece of text: 4.5:1, or 3:1 for large text (24px, or
  // 18.66px bold). The background is found by compositing the ancestors' background colours;
  // text over an image (a background-image on the way up) can't be judged and is left out, as
  // is text in disabled controls (WCAG exempts them).
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null;
    const [r, g, b, a = 1] = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number); return [r, g, b, a]; };
  const over = (top, under) => { const a = top[3] + under[3] * (1 - top[3]);
    if (a === 0) return [0, 0, 0, 0];
    return [0, 1, 2].map(i => (top[i] * top[3] + under[i] * under[3] * (1 - top[3])) / a).concat([a]); };
  const lum = ([r, g, b]) => { const f = (v) => { v /= 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
    return (x + 0.05) / (y + 0.05); };
  const failures = [];
  const seen = new Set();
  for (const el of document.body.querySelectorAll('*')) {
    if (el.closest('[disabled], .disabled, [aria-disabled=true], .q-field--disabled')) continue;
    const text = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim();
    if (!text) continue;
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    if (style.visibility !== 'visible' || box.width === 0 || box.height === 0) continue;
    let opacity = 1, layers = [], image = false;
    for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
      const s = getComputedStyle(node);
      if (s.display === 'none') { image = true; break; }
      opacity *= Number(s.opacity);
      if (s.backgroundImage !== 'none') { image = true; break; }
      const bg = parse(s.backgroundColor);
      if (bg && bg[3] > 0) { layers.push(bg); if (bg[3] >= 1) break; }
    }
    if (image || opacity === 0) continue;
    let bg = [255, 255, 255, 1];  // the canvas, under everything
    for (const layer of layers.reverse()) bg = over(layer, bg);
    const fg0 = parse(style.color); if (!fg0) continue;
    const fg = over([fg0[0], fg0[1], fg0[2], fg0[3] * opacity], bg);
    const size = parseFloat(style.fontSize), bold = Number(style.fontWeight) >= 700;
    const need = size >= 24 || (size >= 18.66 && bold) ? 3 : 4.5;
    const got = ratio(fg, bg);
    if (got < need - 0.01) {
      const what = `${el.tagName.toLowerCase()}.${[...el.classList].slice(0, 3).join('.')} "${text.slice(0, 30)}" ${got.toFixed(2)}:1`;
      if (!seen.has(what)) { seen.add(what); failures.push(what); }
    }
  }
  return failures.slice(0, 20);
})
