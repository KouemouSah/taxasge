/**
 * Sentry `dataCollection` policy shared by the browser, Node and Edge SDKs.
 *
 * Sentry v11 replaced `sendDefaultPii: false` with `dataCollection`, and an
 * UNSET `dataCollection` collects everything (user info, cookies, headers,
 * HTTP bodies, query strings, local variables of stack frames). TaxasGE
 * handles tax, identity and payment data, so every category is switched off:
 * an error report carries the stack trace and the tags we set, nothing that
 * came from the user.
 *
 * Why each switch matters here:
 * - `urlQueryParams`: password-reset and invitation links carry tokens.
 * - `httpBodies`: login, registration and payment forms.
 * - `stackFrameVariables`: a frame of the auth code can hold a password.
 *
 * `satisfies ExhaustiveDataCollection` makes the build fail when an SDK update
 * adds a category, so each new kind of data is decided here before it is
 * collected (Sentry documents this pattern for exactly that purpose).
 */
import type { ExhaustiveDataCollection } from '@sentry/nextjs';

export const SENTRY_DATA_COLLECTION = {
  userInfo: false,
  cookies: false,
  httpHeaders: { request: false, response: false },
  httpBodies: [],
  urlQueryParams: false,
  graphQL: { document: false, variables: false },
  genAI: { inputs: false, outputs: false },
  mcp: { inputs: false, outputs: false },
  databaseQueryData: false,
  queues: false,
  stackFrameVariables: false,
  // Source lines around a frame come from our own bundle, not from the user.
  frameContextLines: 5,
} satisfies ExhaustiveDataCollection;

/**
 * Same-origin path the browser SDK posts its events to, so ad-blockers do not
 * drop them. The Node server forwards them to Sentry (serveTunnelIntegration),
 * and only for the app's own DSN, so the route cannot be used as an open relay.
 */
export const SENTRY_TUNNEL_PATH = '/monitoring';
