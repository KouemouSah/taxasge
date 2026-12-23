'use client';

/**
 * Last-resort error boundary: catches errors thrown by the root layouts
 * (app/layout.tsx, [locale]/layout.tsx and their providers), which the
 * segment error.tsx files cannot catch. It replaces the whole document, so it
 * renders its own <html>/<body> and imports the global stylesheet itself.
 *
 * It sits outside the next-intl provider: the locale is read from the URL and
 * the texts are inline, like the other error boundaries.
 */
import * as Sentry from '@sentry/nextjs';
import { useEffect } from 'react';

import { defaultLocale, locales, type Locale } from '@/i18n/config';

import './globals.css';

const texts: Record<Locale, { title: string; subtitle: string; retry: string }> = {
  es: {
    title: 'Error inesperado',
    subtitle: 'La aplicación encontró un problema. Por favor intente de nuevo.',
    retry: 'Reintentar',
  },
  fr: {
    title: 'Erreur inattendue',
    subtitle: "L'application a rencontré un problème. Veuillez réessayer.",
    retry: 'Réessayer',
  },
  en: {
    title: 'Unexpected error',
    subtitle: 'The application ran into a problem. Please try again.',
    retry: 'Retry',
  },
};

function localeFromPath(): Locale {
  if (typeof window === 'undefined') return defaultLocale;
  const segment = window.location.pathname.split('/')[1];
  return (locales as readonly string[]).includes(segment) ? (segment as Locale) : defaultLocale;
}

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    Sentry.captureException(error);
  }, [error]);

  const locale = localeFromPath();
  const t = texts[locale];

  return (
    <html lang={locale}>
      <body className="bg-background text-foreground">
        <main className="flex min-h-screen items-center justify-center p-6">
          <div className="max-w-md w-full text-center space-y-4">
            <h1 className="text-lg font-semibold text-destructive">{t.title}</h1>
            <p className="text-sm text-muted-foreground">{t.subtitle}</p>
            {error.digest && (
              <p className="text-xs text-muted-foreground font-mono">Ref: {error.digest}</p>
            )}
            <button
              type="button"
              onClick={reset}
              className="inline-flex min-h-11 items-center rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground"
            >
              {t.retry}
            </button>
          </div>
        </main>
      </body>
    </html>
  );
}
