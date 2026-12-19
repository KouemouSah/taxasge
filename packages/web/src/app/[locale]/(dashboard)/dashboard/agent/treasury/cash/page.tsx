/**
 * Ma caisse (phase E) — the counter agent's drawer: open, close, remit with
 * billetage, block status, ledger and arqueo. Permission: cash_session.manage
 * (enforced by the API).
 */

'use client';

import { MyCashDrawer } from '@/modules/treasury/components/MyCashDrawer';
import { CashPageShell } from '@/modules/treasury/components/CashPageShell';

export default function CashDrawerPage() {
  return (
    <CashPageShell active="drawer">
      <MyCashDrawer />
    </CashPageShell>
  );
}
