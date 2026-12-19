'use client';

/**
 * Public verification of inspection documents (phase C — migration 344).
 *
 * QR printed on inspection reports, formal notices (mise en demeure), seal
 * notices, mission reports, inspection exports and licence payment
 * attestations (migration 346 — live ministry processing progress):
 *   /verify/document/{code}?t={hmac}
 * The backend answers identically for an unknown code and a forged token.
 * Inspection documents show their LIVE state (notice settled, seal decided);
 * exports show the figures printed on the PDF.
 */

import { useEffect, useState } from 'react';
import { useParams, useSearchParams } from 'next/navigation';
import { useLocale, useTranslations } from 'next-intl';
import { CheckCircle, XCircle, Loader2, ShieldAlert, FileText } from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { appConfig } from '@/core/config/app';

interface DocumentSummary {
  period?: string | null;
  inspections?: number | null;
  conforme?: number | null;
  non_conforme?: number | null;
  total_collected?: number | null;
  currency?: string | null;
  fiscal_year?: number | null;
  obligations?: number | null;
  processed?: number | null;
  amount_paid?: number | null;
  // cash_arqueo (aggregated, no personal data)
  site?: string | null;
  payments_count?: number | null;
  expected_total?: number | null;
  counted_total?: number | null;
  variance?: number | null;
}

interface DocumentResult {
  valid: boolean;
  code: string;
  message: string;
  doc_type?: string | null;
  issued_at?: string | null;
  entity_name?: string | null;
  company_name?: string | null;
  document_date?: string | null;
  state?: string | null;
  deadline?: string | null;
  decided_at?: string | null;
  summary?: DocumentSummary | null;
}

const DOC_TYPES = [
  'inspection_report', 'mise_en_demeure', 'seal', 'mission_report', 'inspection_export',
  'payment_attestation', 'cash_arqueo',
] as const;
const STATES = [
  'conforme', 'non_conforme', 'pending', 'settled', 'overdue', 'proposed', 'approved',
  'rejected', 'closed', 'planned', 'in_progress', 'completed', 'cancelled', 'paid', 'complete',
  'booked',
] as const;

function known<T extends string>(list: readonly T[], value?: string | null): value is T {
  return !!value && (list as readonly string[]).includes(value);
}

export default function VerifyDocumentPage() {
  const t = useTranslations('documentVerify');
  const locale = useLocale();
  const params = useParams<{ code: string }>();
  const searchParams = useSearchParams();
  const code = (params?.code || '').toUpperCase();
  const token = searchParams?.get('t') || '';

  const [result, setResult] = useState<DocumentResult | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function run() {
      if (!code || !token) {
        setFailed(true);
        return;
      }
      try {
        const url = `${appConfig.api.baseUrl}/api/v1/verify/document/${encodeURIComponent(code)}?t=${encodeURIComponent(token)}`;
        const response = await fetch(url);
        if (!response.ok) throw new Error(String(response.status));
        const data = (await response.json()) as DocumentResult;
        if (!cancelled) setResult(data);
      } catch {
        if (!cancelled) setFailed(true);
      }
    }
    run();
    return () => {
      cancelled = true;
    };
  }, [code, token]);

  const fmtDate = (value?: string | null) => {
    if (!value) return null;
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? value : d.toLocaleDateString(locale);
  };
  const fmtNumber = (value?: number | null) =>
    value === null || value === undefined ? null : new Intl.NumberFormat(locale).format(value);
  const fmtMoney = (value?: number | null, currency?: string | null) =>
    value === null || value === undefined ? null : `${fmtNumber(value)} ${currency || ''}`.trim();

  if (!result && !failed) {
    return (
      <main className="min-h-[60vh] flex items-center justify-center p-4" aria-busy="true">
        <Loader2 className="h-8 w-8 animate-spin text-primary" aria-hidden="true" />
        <span className="sr-only">{t('loading')}</span>
      </main>
    );
  }

  if (failed || !result) {
    return (
      <main className="min-h-[60vh] flex items-center justify-center p-4">
        <Card className="w-full max-w-md">
          <CardContent className="pt-6 text-center space-y-3">
            <ShieldAlert className="mx-auto h-12 w-12 text-destructive" aria-hidden="true" />
            <p className="font-semibold">{t('errorTitle')}</p>
            <p className="text-sm text-muted-foreground">{t('errorBody')}</p>
          </CardContent>
        </Card>
      </main>
    );
  }

  const valid = result.valid;
  const summary = result.summary;
  const progress =
    summary?.obligations !== undefined && summary?.obligations !== null &&
    summary?.processed !== undefined && summary?.processed !== null
      ? t('progressValue', { processed: summary.processed, total: summary.obligations })
      : null;
  const docLabel = known(DOC_TYPES, result.doc_type) ? t(`docType.${result.doc_type}`) : null;
  const stateLabel = known(STATES, result.state) ? t(`state.${result.state}`) : result.state;

  const rows: Array<[string, string | null | undefined]> = valid
    ? [
        [t('field.type'), docLabel],
        [t('field.entity'), result.entity_name],
        [t('field.company'), result.company_name],
        [t('field.documentDate'), fmtDate(result.document_date)],
        [t('field.state'), stateLabel],
        [t('field.deadline'), fmtDate(result.deadline)],
        [t('field.decidedAt'), fmtDate(result.decided_at)],
        [t('field.period'), result.summary?.period],
        [t('field.inspections'), fmtNumber(result.summary?.inspections)],
        [t('field.conforme'), fmtNumber(result.summary?.conforme)],
        [t('field.nonConforme'), fmtNumber(result.summary?.non_conforme)],
        [
          t('field.collected'),
          result.summary?.total_collected !== undefined && result.summary?.total_collected !== null
            ? `${fmtNumber(result.summary.total_collected)} ${result.summary.currency || ''}`.trim()
            : null,
        ],
        [t('field.fiscalYear'), summary?.fiscal_year ? String(summary.fiscal_year) : null],
        [t('field.progress'), progress],
        [
          t('field.amountPaid'),
          summary?.amount_paid !== undefined && summary?.amount_paid !== null
            ? `${fmtNumber(summary.amount_paid)} ${summary.currency || ''}`.trim()
            : null,
        ],
        [t('field.site'), summary?.site],
        [t('field.payments'), fmtNumber(summary?.payments_count)],
        [t('field.expected'), fmtMoney(summary?.expected_total, summary?.currency)],
        [t('field.counted'), fmtMoney(summary?.counted_total, summary?.currency)],
        [t('field.variance'), fmtMoney(summary?.variance, summary?.currency)],
        [t('field.issuedAt'), fmtDate(result.issued_at)],
      ]
    : [[t('field.type'), docLabel]];

  return (
    <main className="min-h-[60vh] flex items-center justify-center p-4">
      <Card className="w-full max-w-lg">
        <CardHeader
          className={`text-center rounded-t-lg ${valid ? 'bg-success-subtle text-success-subtle-foreground' : 'bg-destructive-subtle text-destructive-subtle-foreground'}`}
        >
          {valid ? (
            <CheckCircle className="mx-auto h-12 w-12" aria-hidden="true" />
          ) : (
            <XCircle className="mx-auto h-12 w-12" aria-hidden="true" />
          )}
          <CardTitle className="text-xl">{valid ? t('validTitle') : t('invalidTitle')}</CardTitle>
          <p className="text-sm">{valid ? t('validBody') : result.doc_type ? t('revokedBody') : t('invalidBody')}</p>
        </CardHeader>
        <CardContent className="pt-4">
          <dl className="grid grid-cols-[auto,1fr] gap-x-4 gap-y-2 text-sm">
            <dt className="text-muted-foreground flex items-center gap-1">
              <FileText className="h-4 w-4" aria-hidden="true" />
              {t('field.code')}
            </dt>
            <dd className="font-mono font-semibold break-all">{result.code}</dd>
            {rows
              .filter(([, value]) => value !== null && value !== undefined && value !== '')
              .map(([label, value]) => (
                <div key={label} className="contents">
                  <dt className="text-muted-foreground">{label}</dt>
                  <dd className="font-medium">{value}</dd>
                </div>
              ))}
          </dl>
          {valid && result.doc_type === 'payment_attestation' && (
            <p className="mt-4 text-xs font-medium">{t('attestationNote')}</p>
          )}
          <p className="mt-4 text-xs text-muted-foreground">{t('privacyNote')}</p>
        </CardContent>
      </Card>
    </main>
  );
}
