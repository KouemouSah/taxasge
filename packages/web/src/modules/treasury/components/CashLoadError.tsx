/**
 * Load failure of a cash screen: a 403 means the role lacks the screen's
 * permission (the sub-navigation shows all three cash screens), anything
 * else is retryable.
 */

'use client';

import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Lock, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { extractApiError } from '@/core/api/errors';

export function CashLoadError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const t = useTranslations('treasuryCash');
  const locale = useLocale() as 'es' | 'fr' | 'en';
  const forbidden = extractApiError(error, locale).status === 403;
  return (
    <div className="flex h-full flex-col items-center justify-center gap-2 p-4 text-center text-sm text-destructive" role="alert">
      {forbidden ? <Lock className="h-5 w-5" aria-hidden /> : <AlertTriangle className="h-5 w-5" aria-hidden />}
      {forbidden ? t('common.forbidden') : t('common.loadError')}
      {!forbidden && (
        <Button size="sm" variant="outline" onClick={onRetry}>
          <RefreshCw className="mr-1 h-4 w-4" aria-hidden /> {t('common.retry')}
        </Button>
      )}
    </div>
  );
}
