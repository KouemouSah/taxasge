/**
 * Payment providers status (F6): which providers citizens can use HERE and
 * what is missing for the others (specification, enablement, secrets,
 * webhook). Secret values never reach the browser — only "present / missing".
 * Above the table, the method → provider routing (F6b).
 */

'use client';

import { useTranslations } from 'next-intl';
import { CheckCircle2, CircleSlash, KeyRound, PlugZap, TriangleAlert } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import type { PaymentProviderStatus } from '../types/collection';
import { PaymentMethodRoutesSection } from './PaymentMethodRoutesSection';
import { missingSecrets, providerHealth } from '../utils/collection';

const HEALTH_STYLE = {
  ready: 'bg-success-subtle text-success-subtle-foreground',
  disabled: 'bg-muted text-muted-foreground',
  incomplete: 'bg-warning-subtle text-warning-subtle-foreground',
  invalid: 'bg-destructive text-destructive-foreground',
} as const;

const CAPABILITIES = ['initiate', 'status', 'refund', 'split', 'qr'] as const;

export function PaymentProvidersPanel({ providers }: { providers: PaymentProviderStatus[] }) {
  const t = useTranslations('treasuryCollection');
  const environment = providers[0]?.environment ?? '';
  return (
    <section className="flex h-full min-h-0 flex-col rounded-lg border">
      <header className="flex items-center justify-between border-b px-3 py-2">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <PlugZap className="h-4 w-4" aria-hidden /> {t('providers.title')}
        </h2>
        <span className="text-[11px] text-muted-foreground">{t('providers.environment', { env: environment })}</span>
      </header>
      <PaymentMethodRoutesSection />
      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full text-xs">
          <thead className="sticky top-0 bg-background">
            <tr className="border-b text-left text-muted-foreground">
              <th className="px-3 py-1.5 font-medium">{t('providers.provider')}</th>
              <th className="px-3 py-1.5 font-medium">{t('providers.state')}</th>
              <th className="px-3 py-1.5 font-medium">{t('providers.spec')}</th>
              <th className="px-3 py-1.5 font-medium">{t('providers.secrets')}</th>
              <th className="px-3 py-1.5 font-medium">{t('providers.webhook')}</th>
              <th className="px-3 py-1.5 font-medium">{t('providers.capabilities')}</th>
            </tr>
          </thead>
          <tbody>
            {providers.map((p) => {
              const health = providerHealth(p);
              const missing = missingSecrets(p);
              return (
                <tr key={p.code} className="border-b align-top last:border-0">
                  <td className="px-3 py-2">
                    <div className="font-medium">{p.name}</div>
                    <div className="font-mono text-[11px] text-muted-foreground">{p.code}</div>
                  </td>
                  <td className="px-3 py-2">
                    <span className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] ${HEALTH_STYLE[health]}`}>
                      {health === 'ready' ? (
                        <CheckCircle2 className="h-3 w-3" aria-hidden />
                      ) : health === 'disabled' ? (
                        <CircleSlash className="h-3 w-3" aria-hidden />
                      ) : (
                        <TriangleAlert className="h-3 w-3" aria-hidden />
                      )}
                      {t(`providers.health.${health}`)}
                    </span>
                    {p.profile_error && <p className="mt-1 text-[11px] text-destructive">{p.profile_error}</p>}
                  </td>
                  <td className="max-w-xs px-3 py-2">
                    {p.spec_status && <Badge variant="outline">{t(`providers.specStatus.${p.spec_status}`)}</Badge>}
                    {p.spec_note && <p className="mt-1 text-[11px] text-muted-foreground">{p.spec_note}</p>}
                  </td>
                  <td className="px-3 py-2">
                    {Object.keys(p.secrets).length === 0 ? (
                      <span className="text-muted-foreground">—</span>
                    ) : missing.length === 0 ? (
                      <span className="inline-flex items-center gap-1 text-success">
                        <KeyRound className="h-3 w-3" aria-hidden /> {t('providers.secretsOk')}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-destructive">
                        <KeyRound className="h-3 w-3" aria-hidden /> {t('providers.secretsMissing', { roles: missing.join(', ') })}
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-2">
                    {p.webhook_configured ? (
                      <Badge variant="outline">{t('providers.webhookOk')}</Badge>
                    ) : (
                      <Badge variant="secondary">{t('providers.webhookMissing')}</Badge>
                    )}
                  </td>
                  <td className="px-3 py-2">
                    <div className="flex flex-wrap gap-1">
                      {CAPABILITIES.filter((c) => p.capabilities[c]).map((c) => (
                        <Badge key={c} variant="outline">
                          {t(`providers.capability.${c}`)}
                        </Badge>
                      ))}
                      {!CAPABILITIES.some((c) => p.capabilities[c]) && <span className="text-muted-foreground">—</span>}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="border-t px-3 py-1.5 text-[11px] text-muted-foreground">{t('providers.footer')}</p>
    </section>
  );
}
