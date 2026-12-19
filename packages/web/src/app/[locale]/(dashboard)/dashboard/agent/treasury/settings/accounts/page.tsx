/**
 * Collection accounts & routing (phase F2) — supervisor_tesoro / super_admin
 * (treasury.manage_settings). Accounts per entity with masked numbers,
 * FICTICIA placeholders, coverage alert and the routing matrix.
 */

'use client';

import { Loader2, RefreshCw } from 'lucide-react';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { CollectionAccountsPanel } from '@/modules/treasury/components/CollectionAccountsPanel';
import { CollectionSettingsShell } from '@/modules/treasury/components/CollectionSettingsShell';
import { CashLoadError } from '@/modules/treasury/components/CashLoadError';
import { useCollectionOverview } from '@/modules/treasury/hooks/useCollection';

export default function CollectionAccountsPage() {
  const t = useTranslations('treasuryCollection');
  const { data, isLoading, isFetching, error, refetch } = useCollectionOverview();
  return (
    <CollectionSettingsShell
      active="accounts"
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
        <CollectionAccountsPanel overview={data} />
      )}
    </CollectionSettingsShell>
  );
}
