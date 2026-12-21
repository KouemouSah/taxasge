/**
 * Reversement policies (phase F3) — treasury.manage_settings (enforced by
 * the API): which entities have their own budget (transfer) and which stay
 * in the State budget, inherited from the parent entity when not set.
 */

'use client';

import { useCanManageTreasurySettings } from '@/modules/treasury/hooks/useCollection';
import { CollectionSettingsShell } from '@/modules/treasury/components/CollectionSettingsShell';
import { ReversementPoliciesPanel } from '@/modules/treasury/components/ReversementPoliciesPanel';

export default function ReversementPoliciesPage() {
  const canEdit = useCanManageTreasurySettings();
  return (
    <CollectionSettingsShell active="reversement-policies">
      <ReversementPoliciesPanel canEdit={canEdit} />
    </CollectionSettingsShell>
  );
}
