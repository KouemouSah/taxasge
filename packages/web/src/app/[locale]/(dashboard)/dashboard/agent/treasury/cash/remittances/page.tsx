/**
 * Remises à compter (phase E) — supervisor queue, count, discrepancy
 * resolution, block lift, field remittance by QR. Permission:
 * cash_remittance.validate (enforced by the API).
 */

'use client';

import { CashRemittanceDesk } from '@/modules/treasury/components/CashRemittanceDesk';
import { CashPageShell } from '@/modules/treasury/components/CashPageShell';

export default function CashRemittancesPage() {
  return (
    <CashPageShell active="remittances">
      <CashRemittanceDesk />
    </CashPageShell>
  );
}
