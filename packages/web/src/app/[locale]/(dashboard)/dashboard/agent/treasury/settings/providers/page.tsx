/**
 * Payment providers status (phase F6) — webhook.view. Which providers are
 * usable here and what each one still needs; never a secret value.
 */

'use client';

import { Loader2, RefreshCw } from 'lucide-react';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { CollectionSettingsShell } from '@/modules/treasury/components/CollectionSettingsShell';
import { CashLoadError } from '@/modules/treasury/components/CashLoadError';
import { PaymentProvidersPanel } from '@/modules/treasury/components/PaymentProvidersPanel';
import { usePaymentProviders } from '@/modules/treasury/hooks/useCollection';

export default function PaymentProvidersPage() {
  const t = useTranslations('treasuryCollection');
  const { data, isLoading, isFetching, error, refetch } = usePaymentProviders();
  return (
    <CollectionSettingsShell
      active="providers"
      actions={
        <Button size="sm" variant="outline" onClick={() => refetch()} disabled={isFetching} aria-label={t('common.refresh')}>
          <RefreshCw className={`h-4 w-4 ${isFetching ? 'animate-spin' : ''}`} aria-hidden />
        </Button>
      }
    >
      {isLoading ? (
        <div className="flex h-full items-center justify-center">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
        </div>
      ) : error || !data ? (
        <CashLoadError error={error} onRetry={() => refetch()} />
      ) : (
        <PaymentProvidersPanel providers={data} />
      )}
    </CollectionSettingsShell>
  );
}
