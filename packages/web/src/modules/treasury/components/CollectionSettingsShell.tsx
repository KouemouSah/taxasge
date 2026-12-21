/**
 * Frame of the collection settings screens (F2/F6/F3): accounts & routing,
 * payment providers, reversement policies. Full height, the panels scroll
 * inside themselves.
 */

'use client';

import Link from 'next/link';
import type { ReactNode } from 'react';
import { useLocale, useTranslations } from 'next-intl';

type CollectionTab = 'accounts' | 'providers' | 'reversement-policies';

const TABS: ReadonlyArray<CollectionTab> = ['accounts', 'providers', 'reversement-policies'];

export function CollectionSettingsShell({
  active,
  actions,
  children,
}: {
  active: CollectionTab;
  actions?: ReactNode;
  children: ReactNode;
}) {
  const t = useTranslations('treasuryCollection');
  const tr = useTranslations('treasury.reversements');
  const locale = useLocale();
  // The reversement tab (F3) keeps its texts under treasury.reversements.
  const text = (tab: CollectionTab, key: 'title' | 'subtitle' | 'tab') =>
    tab === 'reversement-policies' ? tr(`policies.${key}`) : t(`pages.${tab}.${key}`);
  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{text(active, 'title')}</h1>
          <p className="text-xs text-muted-foreground">{text(active, 'subtitle')}</p>
        </div>
        <div className="flex items-center gap-2">
          {actions}
          <nav aria-label={t('pages.nav')} className="inline-flex rounded-md border p-0.5">
            {TABS.map((tab) => (
              <Link
                key={tab}
                href={`/${locale}/dashboard/agent/treasury/settings/${tab}`}
                aria-current={tab === active ? 'page' : undefined}
                className={`rounded px-3 py-1 text-xs ${tab === active ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
              >
                {text(tab, 'tab')}
              </Link>
            ))}
          </nav>
        </div>
      </header>
      <div className="min-h-0 flex-1">{children}</div>
    </div>
  );
}
