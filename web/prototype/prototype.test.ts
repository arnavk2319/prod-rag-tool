import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const dir = path.resolve(import.meta.dirname);
const html = readFileSync(path.join(dir, 'index.html'), 'utf8');
const tokens = readFileSync(path.join(dir, '..', 'src', 'styles', 'tokens.css'), 'utf8');
const doc = new DOMParser().parseFromString(html, 'text/html');
const inlineCss = Array.from(doc.querySelectorAll('style')).map((s) => s.textContent ?? '').join('\n');

/** Split the stylesheet into base rules and the body of the `max-width: 767px` media block. */
function splitNarrow(css: string): { base: string; narrow: string } {
  const start = css.indexOf('@media (max-width: 767px)');
  expect(start).toBeGreaterThan(-1);
  const open = css.indexOf('{', start);
  let depth = 1;
  let i = open + 1;
  while (depth > 0 && i < css.length) {
    if (css[i] === '{') depth++;
    if (css[i] === '}') depth--;
    i++;
  }
  return { base: css.slice(0, start) + css.slice(i), narrow: css.slice(open + 1, i - 1) };
}

/** Declarations of the last rule whose selector list contains `selector` exactly. */
function decls(css: string, selector: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = (m[1] ?? '').split(',').map((s) => s.trim());
    if (!selectors.includes(selector)) continue;
    for (const d of (m[2] ?? '').split(';')) {
      const [k, ...v] = d.split(':');
      if (k && v.length) out[k.trim()] = v.join(':').trim();
    }
  }
  return out;
}

const { base, narrow } = splitNarrow(inlineCss);

describe('prototype markup', () => {
  it('has a tablist with the five Console tabs', () => {
    const tabs = Array.from(doc.querySelectorAll('#main-tabs[role="tablist"] [role="tab"]')).map((t) =>
      t.textContent?.trim(),
    );
    expect(tabs).toEqual(['Chat', 'Documents', 'Index versions', 'Traces', 'System']);
  });
  it('has a menu button, a drawer with Source and Trace, citation pills and a model badge', () => {
    expect(doc.querySelector('#menu-btn')).not.toBeNull();
    expect(doc.querySelector('#drawer')).not.toBeNull();
    expect(doc.querySelector('#drawer-source mark')).not.toBeNull();
    expect(doc.querySelector('#drawer-trace')).not.toBeNull();
    expect(doc.querySelectorAll('.pill[data-drawer="source"]').length).toBeGreaterThan(0);
    expect(doc.querySelector('.badge.model')).not.toBeNull();
  });
  it('shows a quarantine reason and a disabled commit button', () => {
    expect(doc.querySelector('.reason')?.textContent).toMatch(/Quarantined/);
    expect(doc.querySelector('#view-index button.btn')?.hasAttribute('disabled')).toBe(true);
  });
  it('links the shared tokens file', () => {
    expect(doc.querySelector('link[href="../src/styles/tokens.css"]')).not.toBeNull();
  });
});

describe('prototype responsive behaviour', () => {
  it('wide (>=768px): tabs visible as tablist, menu hidden, drawer is a side panel', () => {
    expect(decls(base, '.tabs').display).toBe('flex');
    expect(decls(base, '.menu-btn').display).toBe('none');
    expect(decls(base, '.layout')['grid-template-columns']).toMatch(/380px/);
    expect(decls(base, '.drawer').position).toBe('sticky');
  });
  it('narrow (390px): tabs hidden, menu button shown, drawer is a full-screen sheet', () => {
    expect(decls(narrow, '.tabs').display).toBe('none');
    expect(decls(narrow, '.menu-btn').display).toBe('inline-flex');
    const d = decls(narrow, '.drawer');
    expect(d.position).toBe('fixed');
    expect(d.inset).toBe('0');
    expect(d.width).toBe('100%');
    expect(d.height).toBe('100%');
    expect(decls(narrow, '.drawer-close').display).toBe('inline-flex');
  });
});

describe('prototype hygiene', () => {
  const all = `${html}\n${inlineCss}\n${tokens}`;
  it('has no dark colour scheme', () => {
    expect(all).not.toMatch(/prefers-color-scheme/);
  });
  it('has no external script', () => {
    expect(html).not.toMatch(/<script[^>]+src=["']http/i);
  });
  it('has no box-shadow blur above 8px', () => {
    for (const m of all.matchAll(/box-shadow\s*:\s*([^;}]+)/g)) {
      const value = (m[1] ?? '').trim();
      if (value.startsWith('var(')) continue;
      const blur = Number(/^\S+\s+\S+\s+(\d+(?:\.\d+)?)px/.exec(value)?.[1] ?? 0);
      expect(blur).toBeLessThanOrEqual(8);
    }
    for (const m of tokens.matchAll(/--shadow-[a-z]+\s*:\s*([^;]+)/g)) {
      const blur = Number(/^\S+\s+\S+\s+(\d+(?:\.\d+)?)px/.exec((m[1] ?? '').trim())?.[1] ?? 0);
      expect(blur).toBeLessThanOrEqual(8);
    }
  });
  it('has a reduced-motion block', () => {
    expect(tokens).toMatch(/@media \(prefers-reduced-motion: reduce\)/);
  });
  it('limits transitions to opacity and transform', () => {
    for (const m of all.matchAll(/transition\s*:\s*([^;}]+)/g)) {
      const value = m[1] ?? '';
      if (/^\s*(var\(--transition-|none)/.test(value)) continue;
      expect(value).toMatch(/^\s*(opacity|transform)\b/);
    }
  });
});
