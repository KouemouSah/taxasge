/**
 * Bank deposits (phase F4) — booked cash of the drawers carried to the
 * bank: preparation per entity, slip + scan, confirmation by the bank
 * statement (or manually by a third person). Every rule is enforced by the API.
 */

'use client';

import { DepositsDesk } from '@/modules/treasury/components/DepositsDesk';

export default function DepositsPage() {
  return <DepositsDesk />;
}
