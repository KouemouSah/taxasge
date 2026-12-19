/**
 * Rapports caisse (phase E) — cash KPIs, risks, beneficiaries, daily
 * bookings and the cash journal export. Permission: cash_report.view
 * (enforced by the API).
 */

'use client';

import { CashReports } from '@/modules/treasury/components/CashReports';
import { CashPageShell } from '@/modules/treasury/components/CashPageShell';

export default function CashReportsPage() {
  return (
    <CashPageShell active="reports">
      <CashReports />
    </CashPageShell>
  );
}
