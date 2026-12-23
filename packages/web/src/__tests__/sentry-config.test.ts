/**
 * Guard for the Sentry v11 setup.
 *
 * Sentry v11 collects everything when `dataCollection` is unset and silently
 * ignores options it no longer knows (`sendDefaultPii`, `hideSourceMaps`,
 * `disableLogger`). Each of these regressions would build fine, so they are
 * pinned here: no user data leaves the browser or the server, sourcemaps are
 * never served, and the tunnel route is not swallowed by the i18n middleware.
 *
 * The config files run SDK side effects on import, so they are checked as
 * source text; the data-collection policy is a plain object and is imported.
 */
import { describe, it, expect } from '@jest/globals';
import { readdirSync, readFileSync } from 'fs';
import { join, relative } from 'path';

import {
  SENTRY_DATA_COLLECTION,
  SENTRY_TUNNEL_PATH,
} from '@/core/observability/sentry-data-collection';

const WEB = join(__dirname, '..', '..');
const read = (rel: string) =>
  readFileSync(join(WEB, rel), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/(^|[^:])\/\/.*$/gm, '$1');

/** Every leaf of the policy, as [path, value]. */
function leaves(value: unknown, path = ''): Array<[string, unknown]> {
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    return Object.entries(value).flatMap(([k, v]) => leaves(v, path ? `${path}.${k}` : k));
  }
  return [[path, value]];
}

describe('Sentry data collection policy', () => {
  it('collects no user data in any category', () => {
    for (const [path, value] of leaves(SENTRY_DATA_COLLECTION)) {
      if (path === 'frameContextLines') continue; // our own source lines
      if (path === 'httpBodies') {
        expect(value).toEqual([]);
        continue;
      }
      expect([path, value]).toEqual([path, false]);
    }
  });

  it.each([
    'src/instrumentation-client.ts',
    'src/sentry.server.config.ts',
    'src/sentry.edge.config.ts',
  ])('%s applies the shared policy', (file) => {
    const code = read(file);
    expect(code).toMatch(/dataCollection:\s*SENTRY_DATA_COLLECTION/);
    // Removed in v11: would be ignored, leaving the collect-everything default.
    expect(code).not.toMatch(/sendDefaultPii/);
  });
});

describe('Sentry tunnel', () => {
  it('browser and server use the same fixed path', () => {
    expect(read('src/instrumentation-client.ts')).toMatch(
      /tunnel:\s*\{\s*path:\s*SENTRY_TUNNEL_PATH\s*\}/,
    );
    expect(read('src/sentry.server.config.ts')).toMatch(
      /serveTunnelIntegration\(\{\s*path:\s*SENTRY_TUNNEL_PATH\s*\}\)/,
    );
  });

  it('the i18n middleware skips the tunnel path and nothing else', () => {
    const source = read('src/middleware.ts');
    const matcher = /matcher:\s*\[\s*'([^']+)'/.exec(source)?.[1];
    expect(matcher).toBeDefined();
    const re = new RegExp(`^${matcher!.replace(/\\\\/g, '\\')}$`);
    expect(re.test(SENTRY_TUNNEL_PATH)).toBe(false);
    expect(re.test('/fr/dashboard')).toBe(true);
    expect(re.test(`${SENTRY_TUNNEL_PATH}-reports`)).toBe(true);
  });
});

describe('Sentry build options (next.config.mjs)', () => {
  const code = read('next.config.mjs');

  it('loads withSentryConfig from its v11 entry point', () => {
    // The root entry no longer exports it: the dynamic import would yield
    // undefined and silently skip the Sentry build wrapper.
    expect(code).toMatch(/import\('@sentry\/nextjs\/config'\)/);
  });

  it('never serves sourcemaps', () => {
    expect(code).toMatch(/sourcemaps:\s*\{\s*delete:\s*true\s*\}/);
  });

  it.each(['hideSourceMaps', 'disableLogger', 'tunnelRoute'])(
    'drops the removed or deprecated option %s',
    (option) => {
      expect(code).not.toMatch(new RegExp(`\\b${option}\\s*:`));
    },
  );
});

describe('Sentry error boundaries', () => {
  /** Every App Router error boundary under src/app, found on disk. */
  function boundaries(dir = join(WEB, 'src', 'app')): string[] {
    return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) return boundaries(full);
      return /^(global-)?error\.tsx$/.test(entry.name) ? [full] : [];
    });
  }

  it('a root global-error boundary exists', () => {
    expect(boundaries().some((f) => f.endsWith('global-error.tsx'))).toBe(true);
  });

  it('every boundary reports the error it swallows', () => {
    const files = boundaries();
    expect(files.length).toBeGreaterThanOrEqual(4);
    for (const file of files) {
      const code = read(relative(WEB, file));
      expect([file, /Sentry\.captureException\(error\)/.test(code)]).toEqual([file, true]);
    }
  });
});

describe('Sentry build telemetry', () => {
  it('is switched off', () => {
    expect(read('next.config.mjs')).toMatch(/telemetry:\s*false/);
  });
});
