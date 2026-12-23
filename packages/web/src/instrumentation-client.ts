/**
 * Sentry — browser SDK init.
 *
 * `instrumentation-client.ts` is the Next.js (15.3+) convention for code that
 * runs in the browser before the app becomes interactive. It replaces the
 * `sentry.client.config.ts` file that @sentry/nextjs used to inject through
 * webpack (deprecated in Sentry v11, ignored by Turbopack).
 *
 * Captures uncaught exceptions, unhandled promise rejections, and a 5% sample
 * of navigations. Gating mirrors LogRocket: no-op in dev, no-op when the DSN
 * is empty (forks, contributors without secrets).
 *
 * Sourcemaps: uploaded by `withSentryConfig` in next.config.mjs at build time,
 * then deleted from the build output so they are never served publicly.
 *
 * Data: nothing that came from the user is collected
 * (see src/core/observability/sentry-data-collection.ts). beforeSend below is
 * defense in depth on top of that policy.
 *
 * Bridge with LogRocket: every Sentry event gets `extra.logrocketURL` attached
 * so an Issue links straight to its replay
 * (see src/core/observability/logrocket.ts).
 */
import * as Sentry from '@sentry/nextjs';

import {
  SENTRY_DATA_COLLECTION,
  SENTRY_TUNNEL_PATH,
} from '@/core/observability/sentry-data-collection';

const DSN = process.env.NEXT_PUBLIC_SENTRY_DSN ?? '';
const IS_DEV = process.env.NODE_ENV === 'development';

if (DSN && !IS_DEV) {
  Sentry.init({
    dsn: DSN,
    environment: process.env.NEXT_PUBLIC_ENVIRONMENT ?? 'production',
    release: process.env.NEXT_PUBLIC_BUILD_VERSION ?? 'dev',

    // 5% sampling — calibrated for Sentry Free Developer plan
    // (5K errors + 10K transactions / month). Bump to 0.20 once on Team plan.
    tracesSampleRate: 0.05,
    // Replays are LogRocket's job; do not double-pay.
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: 0,

    dataCollection: SENTRY_DATA_COLLECTION,

    // Same-origin tunnel served by the Node server (serveTunnelIntegration in
    // sentry.server.config.ts) so ad-blockers do not drop events.
    tunnel: { path: SENTRY_TUNNEL_PATH },

    beforeSend(event) {
      // Defense-in-depth: strip Authorization / Cookie if a future SDK
      // bump starts capturing them despite the dataCollection policy.
      if (event.request?.headers) {
        const h = event.request.headers as Record<string, string>;
        for (const k of Object.keys(h)) {
          if (['authorization', 'cookie', 'x-api-key'].includes(k.toLowerCase())) {
            h[k] = '[REDACTED]';
          }
        }
      }
      // Drop bodies on auth-issuing routes regardless of capture path.
      const url = event.request?.url ?? '';
      if (
        url.includes('/auth/login') ||
        url.includes('/auth/register') ||
        url.includes('/auth/2fa') ||
        url.includes('/auth/refresh')
      ) {
        if (event.request) event.request.data = undefined;
      }
      return event;
    },

    // Common React + framework noise — dropped at the SDK level so
    // the issues feed stays focused on real bugs.
    ignoreErrors: [
      // Browser extensions injecting scripts
      'top.GLOBALS',
      'ResizeObserver loop limit exceeded',
      'ResizeObserver loop completed with undelivered notifications',
      // Network noise we cannot act on
      'NetworkError when attempting to fetch resource',
      'Load failed',
    ],
  });

  Sentry.setTag('service', 'taxasge-web');
}

// App Router navigation spans. Next.js calls this hook on every client-side
// transition; it is a no-op when Sentry was not initialised above.
export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
