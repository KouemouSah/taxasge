/**
 * Guard for next.config.mjs security settings (incident follow-up 2026-12-16).
 *
 * Next 14.x is end-of-life: the Image Optimization API (/_next/image) has
 * unauthenticated RCE / DoS / SSRF advisories fixed only in 15.5.x. Until the
 * Next 15.5+ migration, the optimizer must stay disabled and no wildcard remote
 * host may be allowed (a wildcard on a shared platform such as *.run.app or
 * *.supabase.co accepts images hosted by anyone).
 *
 * The config is ESM with top-level await (dynamic Sentry import), so it is
 * checked as source text rather than imported.
 */
import { describe, it, expect } from '@jest/globals';
import { readFileSync } from 'fs';
import { join } from 'path';

const source = readFileSync(join(__dirname, '..', '..', 'next.config.mjs'), 'utf8');
// Comments may legitimately mention the old patterns: strip them first.
const code = source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:])\/\/.*$/gm, '$1');

function imagesBlock(): string {
  const start = code.indexOf('images:');
  expect(start).toBeGreaterThanOrEqual(0);
  let depth = 0;
  for (let i = code.indexOf('{', start); i < code.length; i++) {
    if (code[i] === '{') depth++;
    if (code[i] === '}' && --depth === 0) return code.slice(start, i + 1);
  }
  throw new Error('unterminated images block');
}

describe('next.config.mjs security', () => {
  it('keeps the image optimizer disabled while Next is < 15.5', () => {
    expect(imagesBlock()).toMatch(/unoptimized:\s*true/);
  });

  it('allows no wildcard remote image host', () => {
    expect(imagesBlock()).not.toMatch(/hostname:\s*['"][^'"]*\*/);
  });

  it('does not advertise the framework', () => {
    expect(code).toMatch(/poweredByHeader:\s*false/);
  });
});
