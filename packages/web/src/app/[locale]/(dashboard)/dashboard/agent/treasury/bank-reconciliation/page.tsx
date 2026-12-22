/**
 * Bank reconciliation (phase F4) — MT940 / CAMT.053 statements imported and
 * matched to deposits, gateway notifications and reversements; the manual
 * queue keeps every decision justified. Every rule is enforced by the API.
 */

'use client';

import { BankReconciliationDesk } from '@/modules/treasury/components/BankReconciliationDesk';

export default function BankReconciliationPage() {
  return <BankReconciliationDesk />;
}
