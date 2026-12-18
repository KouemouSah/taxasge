/**
 * Instalment plan summary (mobile): progress, overdue warning, schedule with
 * per-tranche status. Actions are rendered by the host (wizard / company).
 */
import type { ReactNode } from 'react';
import { View, StyleSheet } from 'react-native';
import { Text, ProgressBar } from 'react-native-paper';
import { useAppTheme } from '@core/theme';
import type { InstallmentPlan, InstallmentPlanStatus, InstallmentStatus } from '../types';
import { formatDay, formatXAF, type Lang } from '../utils/payment';

export const INSTALLMENT_STATUS_LABELS: Record<InstallmentStatus, Record<Lang, string>> = {
  pending: { es: 'Pendiente', fr: 'À payer', en: 'Due' },
  payment_pending: { es: 'Pago en curso', fr: 'Paiement en cours', en: 'Payment in progress' },
  paid: { es: 'Pagada', fr: 'Payée', en: 'Paid' },
  overdue: { es: 'Vencida', fr: 'En retard', en: 'Overdue' },
  cancelled: { es: 'Anulada', fr: 'Annulée', en: 'Cancelled' },
};

const PLAN_STATUS_LABELS: Record<InstallmentPlanStatus, Record<Lang, string>> = {
  active: { es: 'En curso', fr: 'En cours', en: 'Active' },
  completed: { es: 'Completado', fr: 'Soldé', en: 'Completed' },
  defaulted: { es: 'Incumplido', fr: 'Défaillant', en: 'Defaulted' },
  cancelled: { es: 'Anulado', fr: 'Annulé', en: 'Cancelled' },
};

const L = {
  title: { es: 'Plan de pago a plazos', fr: 'Plan de paiement échelonné', en: 'Instalment plan' },
  paid: { es: 'Pagado', fr: 'Payé', en: 'Paid' },
  remaining: { es: 'Restante', fr: 'Restant', en: 'Remaining' },
  overdue: {
    es: 'Cuota vencida: regularice para evitar el incumplimiento del plan.',
    fr: 'Échéance en retard : régularisez pour éviter la défaillance du plan.',
    en: 'Overdue tranche: pay now to avoid the plan defaulting.',
  },
} as const;

export function InstallmentPlanSummary({
  plan, lang, compact = false, footer,
}: { plan: InstallmentPlan; lang: Lang; compact?: boolean; footer?: ReactNode }) {
  const { colors } = useAppTheme();
  const progress = plan.total_amount > 0 ? Math.min(1, plan.amount_paid / plan.total_amount) : 0;
  const next = plan.installments.find((i) => i.seq === plan.next_installment_seq);
  const hasOverdue = plan.installments.some((i) => i.status === 'overdue');
  const shown = compact && next ? [next] : plan.installments;

  return (
    <View style={[s.card, { borderColor: colors.outlineVariant, backgroundColor: colors.surface }]}>
      <View style={s.row}>
        <Text variant="titleSmall" style={s.bold}>{L.title[lang]}</Text>
        <Text variant="labelSmall" style={{ color: plan.status === 'defaulted' ? colors.error : colors.primary }}>
          {PLAN_STATUS_LABELS[plan.status]?.[lang] ?? plan.status}
        </Text>
      </View>
      <ProgressBar progress={progress} color={colors.primary} style={s.bar} />
      <View style={s.row}>
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
          {L.paid[lang]}: {formatXAF(plan.amount_paid)} / {formatXAF(plan.total_amount)}
        </Text>
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
          {L.remaining[lang]}: {formatXAF(plan.remaining)}
        </Text>
      </View>
      {hasOverdue && (
        <Text variant="bodySmall" style={{ color: colors.error }} accessibilityRole="alert">
          {L.overdue[lang]}
        </Text>
      )}
      {shown.map((i) => (
        <View
          key={i.seq}
          style={[s.row, s.tranche, i.payable && { backgroundColor: colors.primaryContainer }]}
        >
          <Text variant="bodySmall">{i.seq}/{plan.installments_count} · {formatDay(i.due_date)}</Text>
          <Text variant="bodySmall" style={s.bold}>
            {formatXAF(i.amount)} · {' '}
            <Text style={{ color: i.status === 'overdue' ? colors.error : colors.onSurfaceVariant }}>
              {INSTALLMENT_STATUS_LABELS[i.status]?.[lang] ?? i.status}
            </Text>
          </Text>
        </View>
      ))}
      {footer}
    </View>
  );
}

const s = StyleSheet.create({
  card: { padding: 14, borderRadius: 12, borderWidth: 1, gap: 8 },
  row: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', gap: 8 },
  tranche: { paddingVertical: 6, paddingHorizontal: 8, borderRadius: 6 },
  bold: { fontWeight: '600' },
  bar: { height: 6, borderRadius: 3 },
});
