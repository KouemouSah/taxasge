/**
 * Next.js instrumentation entry point.
 *
 * Loaded once per Next.js process at startup (Node + Edge runtimes).
 * Without this file, sentry.server.config.ts and sentry.edge.config.ts are
 * NEVER loaded for SSR / route handlers.
 *
 * The browser SDK is initialised by src/instrumentation-client.ts, which
 * Next.js loads on its own.
 */
import * as Sentry from '@sentry/nextjs';

export async function register() {
  if (process.env.NEXT_RUNTIME === 'nodejs') {
    await import('./sentry.server.config');
  }
  if (process.env.NEXT_RUNTIME === 'edge') {
    await import('./sentry.edge.config');
  }
}

// Reports errors thrown in Server Components, route handlers, server actions
// and middleware, which never reach a client error boundary.
export const onRequestError = Sentry.captureRequestError;
