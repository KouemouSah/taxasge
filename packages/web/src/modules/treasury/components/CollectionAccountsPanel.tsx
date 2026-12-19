/**
 * Collection accounts & routing (F2): coverage alerts, accounts per entity
 * (masked numbers, FICTICIA badge, primary / active toggles) and the routing
 * matrix entity × channel. One screen, panels scroll internally.
 */

'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { AlertTriangle, Landmark, Plus, Star } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { useCreateAccount, useSetRouting, useUpdateAccount } from '../hooks/useCollection';
import type { CollectionOverview, EntityBankAccount } from '../types/collection';
import {
  COLLECTION_CHANNELS,
  accountsByEntity,
  canEntityCollect,
  entitiesWithoutRealAccount,
  routingMode,
} from '../utils/collection';
import { BankAccountForm } from './BankAccountForm';

function AccountRow({ account }: { account: EntityBankAccount }) {
  const t = useTranslations('treasuryCollection');
  const update = useUpdateAccount();
  const busy = update.isPending;
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-2 py-1.5 text-xs">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-medium">{t(`banks.${account.bank_code}`)}</span>
          <span className="font-mono text-muted-foreground">{account.account_number_masked}</span>
          {account.is_mock && <Badge variant="destructive">{t('accounts.mock')}</Badge>}
          {!account.is_active && <Badge variant="secondary">{t('accounts.inactive')}</Badge>}
          {account.accepts_collection && <Badge variant="outline">{t('accounts.collection')}</Badge>}
          {account.accepts_reversement && <Badge variant="outline">{t('accounts.reversement')}</Badge>}
        </div>
        <p className="truncate text-[11px] text-muted-foreground">{account.label}</p>
      </div>
      <div className="flex items-center gap-1">
        {account.accepts_collection && (
          <Button
            size="sm"
            variant={account.is_primary_collection ? 'default' : 'ghost'}
            className="h-7 px-2 text-[11px]"
            disabled={busy || !account.is_active || account.is_primary_collection}
            onClick={() => update.mutate({ id: account.id, input: { is_primary_collection: true } })}
            aria-label={t('accounts.makePrimaryCollection')}
            title={t('accounts.makePrimaryCollection')}
          >
            <Star className="mr-1 h-3 w-3" aria-hidden />
            {t('accounts.primaryCollection')}
          </Button>
        )}
        {account.accepts_reversement && (
          <Button
            size="sm"
            variant={account.is_primary_reversement ? 'default' : 'ghost'}
            className="h-7 px-2 text-[11px]"
            disabled={busy || !account.is_active || account.is_primary_reversement}
            onClick={() => update.mutate({ id: account.id, input: { is_primary_reversement: true } })}
            aria-label={t('accounts.makePrimaryReversement')}
            title={t('accounts.makePrimaryReversement')}
          >
            <Star className="mr-1 h-3 w-3" aria-hidden />
            {t('accounts.primaryReversement')}
          </Button>
        )}
        <Switch
          checked={account.is_active}
          disabled={busy}
          aria-label={t('accounts.active')}
          onCheckedChange={(v) =>
            update.mutate({
              id: account.id,
              input: v
                ? { is_active: true }
                : { is_active: false, is_primary_collection: false, is_primary_reversement: false },
            })
          }
        />
      </div>
    </li>
  );
}

function RoutingMatrix({ overview }: { overview: CollectionOverview }) {
  const t = useTranslations('treasuryCollection');
  const setRouting = useSetRouting();
  const entities = overview.coverage.filter((c) => !c.is_collector);
  return (
    <section className="flex min-h-0 flex-col rounded-lg border">
      <header className="border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('routing.title')}</h2>
        <p className="text-[11px] text-muted-foreground">
          {t('routing.subtitle', { collector: overview.default_collector })}
        </p>
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full text-xs">
          <thead className="sticky top-0 bg-background">
            <tr className="border-b text-left text-muted-foreground">
              <th className="px-3 py-1.5 font-medium">{t('routing.entity')}</th>
              {COLLECTION_CHANNELS.map((ch) => (
                <th key={ch} className="px-3 py-1.5 font-medium">
                  {t(`channels.${ch}`)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {entities.length === 0 && (
              <tr>
                <td colSpan={4} className="px-3 py-4 text-center text-muted-foreground">
                  {t('routing.empty')}
                </td>
              </tr>
            )}
            {entities.map((e) => {
              const allowed = canEntityCollect(overview, e.entity_code);
              return (
                <tr key={e.entity_code} className="border-b last:border-0">
                  <td className="px-3 py-1.5 font-medium">{e.entity_name}</td>
                  {COLLECTION_CHANNELS.map((ch) => {
                    const self = routingMode(overview, e.entity_code, ch) === 'entity_collects';
                    return (
                      <td key={ch} className="px-3 py-1.5">
                        <label className="inline-flex items-center gap-1.5">
                          <Switch
                            checked={self}
                            disabled={setRouting.isPending || (!self && !allowed)}
                            aria-label={t('routing.switchLabel', { entity: e.entity_name, channel: t(`channels.${ch}`) })}
                            onCheckedChange={(v) =>
                              setRouting.mutate({
                                entity_code: e.entity_code,
                                channel: ch,
                                mode: v ? 'entity_collects' : 'treasury_collects',
                              })
                            }
                          />
                          <span className={self ? 'font-medium' : 'text-muted-foreground'}>
                            {t(self ? 'routing.entityCollects' : 'routing.treasuryCollects')}
                          </span>
                        </label>
                      </td>
                    );
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="border-t px-3 py-1.5 text-[11px] text-muted-foreground">{t('routing.licenceNote')}</p>
    </section>
  );
}

export function CollectionAccountsPanel({ overview }: { overview: CollectionOverview }) {
  const t = useTranslations('treasuryCollection');
  const [adding, setAdding] = useState(false);
  const create = useCreateAccount();
  const missing = entitiesWithoutRealAccount(overview);
  const groups = accountsByEntity(overview.accounts);
  const nameOf = (code: string) => overview.coverage.find((c) => c.entity_code === code)?.entity_name ?? code;

  return (
    <div className="grid h-full min-h-0 gap-3 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
      <section className="flex min-h-0 flex-col rounded-lg border">
        <header className="flex items-center justify-between gap-2 border-b px-3 py-2">
          <h2 className="flex items-center gap-1.5 text-sm font-semibold">
            <Landmark className="h-4 w-4" aria-hidden /> {t('accounts.title')}
          </h2>
          <Button size="sm" onClick={() => setAdding(true)}>
            <Plus className="mr-1 h-4 w-4" aria-hidden /> {t('accounts.add')}
          </Button>
        </header>
        {missing.length > 0 && (
          <div role="alert" className="flex items-start gap-2 border-b bg-warning-subtle px-3 py-2 text-xs text-warning-subtle-foreground">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            <span>{t('accounts.missingReal', { entities: missing.join(', ') })}</span>
          </div>
        )}
        <div className="min-h-0 flex-1 space-y-3 overflow-auto p-3">
          {groups.length === 0 && <p className="text-xs text-muted-foreground">{t('accounts.empty')}</p>}
          {groups.map(([code, accounts]) => (
            <div key={code}>
              <h3 className="mb-1 text-xs font-semibold">{nameOf(code)}</h3>
              <ul className="space-y-1">
                {accounts.map((a) => (
                  <AccountRow key={a.id} account={a} />
                ))}
              </ul>
            </div>
          ))}
        </div>
      </section>
      <RoutingMatrix overview={overview} />
      <Dialog open={adding} onOpenChange={setAdding}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{t('accounts.add')}</DialogTitle>
            <DialogDescription>{t('accounts.addHint')}</DialogDescription>
          </DialogHeader>
          <BankAccountForm
            entities={overview.coverage}
            banks={overview.banks}
            production={overview.environment_is_production}
            pending={create.isPending}
            onSubmit={(input) => create.mutate(input, { onSuccess: () => setAdding(false) })}
          />
        </DialogContent>
      </Dialog>
    </div>
  );
}
