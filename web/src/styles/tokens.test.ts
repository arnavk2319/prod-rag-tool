import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const root = path.resolve(import.meta.dirname, '..', '..');
const tokens = readFileSync(path.join(root, 'src', 'styles', 'tokens.css'), 'utf8');
const script = path.join(root, 'scripts', 'check-contrast.mjs');

describe('tokens.css', () => {
  it('is light only', () => {
    expect(tokens).not.toMatch(/prefers-color-scheme/);
    expect(tokens).toMatch(/color-scheme:\s*light/);
  });
  it('keeps motion at 200ms or less', () => {
    for (const m of tokens.matchAll(/--duration-[a-z]+\s*:\s*(\d+)ms/g)) {
      expect(Number(m[1])).toBeLessThanOrEqual(200);
    }
  });
  it('limits transitions to opacity and transform', () => {
    for (const m of tokens.matchAll(/--transition-[a-z]+\s*:\s*([^;]+);/g)) {
      const parts = (m[1] ?? '').split(/,(?![^(]*\))/).map((p) => p.trim());
      for (const p of parts) expect(p).toMatch(/^(opacity|transform)\b|^none$/);
    }
  });
  it('disables motion under prefers-reduced-motion', () => {
    const block = /@media \(prefers-reduced-motion: reduce\)\s*\{([\s\S]*)\}\s*$/.exec(tokens)?.[1] ?? '';
    expect(block).toMatch(/transition:\s*none/);
    expect(block).toMatch(/animation:\s*none/);
    expect(block).toMatch(/--duration-base:\s*0ms/);
  });
  it('keeps shadow blur at 8px or less', () => {
    for (const m of tokens.matchAll(/--shadow-[a-z]+\s*:\s*([^;]+);/g)) {
      const blur = Number(/^\S+\s+\S+\s+(\d+)px/.exec((m[1] ?? '').trim())?.[1] ?? 0);
      expect(blur).toBeLessThanOrEqual(8);
    }
  });
  it('uses radius 10 to 12px and the accent teal', () => {
    expect(tokens).toMatch(/--radius:\s*12px/);
    expect(tokens).toMatch(/--radius-sm:\s*10px/);
    expect(tokens).toMatch(/--accent:\s*#0f766e/);
  });
});

describe('check:contrast', () => {
  it('exits 0 for the committed tokens', () => {
    const r = spawnSync('node', [script], { encoding: 'utf8' });
    expect(r.status).toBe(0);
    expect(r.stdout).toMatch(/contrast OK/);
  });
  it('exits non-zero when a pair fails', () => {
    const dir = mkdtempSync(path.join(tmpdir(), 'tokens-'));
    const bad = path.join(dir, 'tokens.css');
    writeFileSync(bad, tokens.replace('--ink-muted: #4a5754', '--ink-muted: #b0b8b6'));
    const r = spawnSync('node', [script, bad], { encoding: 'utf8' });
    expect(r.status).toBe(1);
    expect(r.stdout).toMatch(/FAIL/);
  });
});
