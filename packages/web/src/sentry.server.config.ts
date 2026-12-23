/**
 * Sentry — Next.js server-side SDK init (Node runtime: SSR, RSC, route
 * handlers, server actions).
 *
 * Note: NEXT_PUBLIC_SENTRY_DSN is intentionally reused — the same project
 * receives client + server events for one Next.js app. Filter by tag
 * `runtime:node` vs `runtime:browser` in the Sentry UI to disambiguate.
 *
 * Data collection follows src/core/observability/sentry-data-collection.ts.
 *
 * Sampling 5% mirrors the client config to stay within the Free plan
 * envelope. Server-side errors are usually rarer but they're correlated
 * to client errors via the same `release` tag.
 */
import * as Sentry from '@sentry/nextjs';

import {
  SENTRY_DATA_COLLECTION,
  SENTRY_TUNNEL_PATH,
} from '@/core/observability/sentry-data-collection';

const DSN = process.env.NEXT_PUBLIC_SENTRY_DSN ?? process.env.SENTRY_DSN ?? '';
const IS_DEV = process.env.NODE_ENV === 'development';

if (DSN && !IS_DEV) {
  Sentry.init({
    dsn: DSN,
    environment: process.env.NEXT_PUBLIC_ENVIRONMENT ?? 'production',
    release: process.env.NEXT_PUBLIC_BUILD_VERSION ?? 'dev',
    tracesSampleRate: 0.05,
    dataCollection: SENTRY_DATA_COLLECTION,
    // Answers the browser SDK's same-origin tunnel (instrumentation-client.ts)
    // and forwards to Sentry only envelopes for this app's own DSN, so the
    // route is not an open relay.
    integrations: [Sentry.serveTunnelIntegration({ path: SENTRY_TUNNEL_PATH })],
  });

  Sentry.setTag('service', 'taxasge-web');
  Sentry.setTag('runtime', 'node');
}
