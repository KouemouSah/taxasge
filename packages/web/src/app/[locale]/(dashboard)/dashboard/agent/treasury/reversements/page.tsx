/**
 * Reversements (phase F3) — transfers of collected shares to the entities
 * with their own budget. Treasury supervisors prepare / approve / execute;
 * supervisors of a beneficiary entity follow their batches and confirm
 * receipt. Every rule is enforced by the API.
 */

'use client';

import { ReversementsDesk } from '@/modules/treasury/components/ReversementsDesk';

export default function ReversementsPage() {
  return <ReversementsDesk />;
}
