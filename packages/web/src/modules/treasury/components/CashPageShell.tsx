/**
 * Shared frame of the cash pages (phase E): title, sub-navigation between
 * "Ma caisse", "Remises à compter" and "Rapports caisse", full-height body
 * (no page scroll — the panels scroll inside themselves).
 */

'use client';

import Link from 'next/link';
import type { ReactNode } from 'react';
import { useLocale, useTranslations } from 'next-intl';

type CashTab = 'drawer' | 'remittances' | 'reports';

const TABS: ReadonlyArray<{ key: CashTab; path: string }> = [
  { key: 'drawer', path: '' },
  { key: 'remittances', path: '/remittances' },
  { key: 'reports', path: '/reports' },
];

export function CashPageShell({ active, children }: { active: CashTab; children: ReactNode }) {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{t(`pages.${active}.title`)}</h1>
          <p className="text-xs text-muted-foreground">{t(`pages.${active}.subtitle`)}</p>
        </div>
        <nav aria-label={t('pages.nav')} className="inline-flex rounded-md border p-0.5">
          {TABS.map((tab) => (
            <Link
              key={tab.key}
              href={`/${locale}/dashboard/agent/treasury/cash${tab.path}`}
              aria-current={tab.key === active ? 'page' : undefined}
              className={`rounded px-3 py-1 text-xs ${tab.key === active ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
            >
              {t(`pages.${tab.key}.tab`)}
            </Link>
          ))}
        </nav>
      </header>
      <div className="min-h-0 flex-1">{children}</div>
    </div>
  );
}
