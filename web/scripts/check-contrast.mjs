#!/usr/bin/env node
// WCAG 2.x contrast check for the pairs the Console prototype and shell use.
// Reads src/styles/tokens.css (or the file given as argv[2]); exits 1 on any failure.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const file = process.argv[2] ?? path.join(here, '..', 'src', 'styles', 'tokens.css');
const css = readFileSync(file, 'utf8');

const tokens = {};
for (const m of css.matchAll(/--([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;/g)) tokens[m[1]] = m[2];

// [foreground, background, minimum ratio, what it is]
// 4.5 = normal text; 3 = large text or UI component borders.
// --border (hairline) is deliberately NOT checked: it is decorative only. Any edge that identifies
// an interactive control must use --border-strong (3:1), which is checked below.
export const PAIRS = [
  ['ink', 'canvas', 4.5, 'body text on canvas'],
  ['ink', 'panel', 4.5, 'body text on panel'],
  ['ink', 'panel-muted', 4.5, 'text on muted panel'],
  ['ink-muted', 'canvas', 4.5, 'secondary text on canvas'],
  ['ink-muted', 'panel', 4.5, 'secondary text on panel'],
  ['ink-muted', 'panel-muted', 4.5, 'secondary text on muted panel'],
  ['accent', 'panel', 4.5, 'accent links and tab labels on panel'],
  ['accent', 'canvas', 4.5, 'accent text on canvas'],
  ['accent-ink', 'accent', 4.5, 'primary button label'],
  ['accent-soft-ink', 'accent-soft', 4.5, 'citation pill and model badge text'],
  ['accent', 'accent-soft', 4.5, 'accent text on soft accent'],
  ['danger', 'panel', 4.5, 'error text on panel'],
  ['danger', 'danger-soft', 4.5, 'quarantine reason text'],
  ['highlight-ink', 'highlight', 4.5, 'highlighted source passage'],
  ['border-strong', 'panel', 3, 'UI component border on panel'],
  ['border-strong', 'canvas', 3, 'UI component border on canvas'],
  ['focus-ring', 'panel', 3, 'focus ring on panel'],
  ['focus-ring', 'canvas', 3, 'focus ring on canvas'],
  ['accent', 'panel', 3, 'accent as UI colour (active tab underline) on panel'],
];

function luminance(hex) {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const [r, g, b] = c.map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
export function ratio(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

let failed = 0;
for (const [fg, bg, min, label] of PAIRS) {
  if (!tokens[fg] || !tokens[bg]) {
    console.error(`MISSING token for pair ${fg} on ${bg} (${label})`);
    failed++;
    continue;
  }
  const r = ratio(tokens[fg], tokens[bg]);
  const ok = r >= min;
  if (!ok) failed++;
  console.log(`${ok ? 'PASS' : 'FAIL'} ${r.toFixed(2)}:1 (min ${min}) ${fg} on ${bg} - ${label}`);
}
if (failed) {
  console.error(`${failed} contrast check(s) failed`);
  process.exit(1);
}
console.log('contrast OK');
