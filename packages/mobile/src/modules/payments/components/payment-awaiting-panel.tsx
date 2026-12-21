/**
 * PaymentAwaitingPanel — waiting screen of a mobile money payment completed
 * outside the app (phase F6b):
 *
 * - `push_request`: "confirm on your phone (+240*****1234)" + live countdown
 *   to the approval deadline;
 * - `payer_initiated`: merchant code + payment reference (+ USSD code) to pay
 *   from the wallet, each copyable.
 *
 * Polls `GET /service-requests/{id}/payment/status` (the server re-checks the
 * provider on each poll and cancels an expired phone request) and stops on
 * completed / failed / expired (`last_payment_status === 'cancelled'`).
 * Past the deadline without a server verdict it shows "still checking" —
 * never "expired" — so a late confirmation never leads to a double payment.
 *
 * Payer instructions (merchant code, reference, USSD) come ONLY from the
 * status poll `instructions` (rebuilt server-side) or, when the panel is in
 * the screen that initiated the payment, from that in-memory response —
 * never from route params (phishing via crafted deep link). Missing
 * instructions → generic waiting state, never a guessed value.
 *
 * Shared by `/wizard/payment-result`, the licence bundle confirmation and the
 * licence plan panel.
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';
import { Button, Surface, Text } from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useTranslation } from 'react-i18next';
import * as Clipboard from 'expo-clipboard';
import { useQueryClient } from '@tanstack/react-query';

import { useAppTheme } from '@core/theme';
import { PAYMENTS_QUERY_KEYS, usePaymentStatusPolling } from '../services/payments-hooks';
import {
  awaitingMaxAttempts,
  awaitingPhase,
  formatCountdown,
  secondsLeft,
  type AwaitingFlow,
  type AwaitingPhase,
} from '../utils/payment-flow';
import type { PaymentInstructions } from '../types/payments.types';

const POLL_INTERVAL_MS = 3000;

export interface PaymentAwaitingPanelProps {
  serviceRequestId: string;
  flow: AwaitingFlow;
  /** ISO deadline from the initiation response (or the status poll). */
  expiresAt?: string | null;
  /**
   * In-memory initiation response of the SAME screen (licence panel / bundle
   * confirmation). Never built from route params.
   */
  initialInstructions?: PaymentInstructions | null;
  /** Masked by the backend (`+240*****1234`) — never the raw number. */
  phoneMasked?: string | null;
  /** Back to the payment choice after an expiry / failure. */
  onRetry: () => void;
  /** Extra actions once the payment is completed (receipt, request…). */
  completedActions?: ReactNode;
  /** Actions always available under the panel (e.g. "view my request"). */
  footerActions?: ReactNode;
  onPhaseChange?: (phase: AwaitingPhase) => void;
}

export function PaymentAwaitingPanel({
  serviceRequestId,
  flow,
  expiresAt,
  initialInstructions,
  phoneMasked,
  onRetry,
  completedActions,
  footerActions,
  onPhaseChange,
}: PaymentAwaitingPanelProps) {
  const { t } = useTranslation();
  const { colors, spacing, borderRadius } = useAppTheme();

  const qc = useQueryClient();
  // A previous attempt's verdict (e.g. 'cancelled') must never show for this
  // one: drop the cached status (and its poll count) before the first poll.
  useState(() => {
    qc.removeQueries({ queryKey: PAYMENTS_QUERY_KEYS.serviceRequestStatus(serviceRequestId), exact: true });
    return null;
  });
  const startedAt = useRef(Date.now());
  const [now, setNow] = useState(() => Date.now());
  const [copied, setCopied] = useState<string | null>(null);

  // The deadline given at initiation wins; the status poll may refine it.
  const maxAttempts = useMemo(
    () => awaitingMaxAttempts(expiresAt, startedAt.current, POLL_INTERVAL_MS),
    [expiresAt],
  );
  const polling = usePaymentStatusPolling(serviceRequestId, {
    intervalMs: POLL_INTERVAL_MS,
    maxAttempts,
  });
  const data = polling.dataUpdatedAt >= startedAt.current ? polling.data : undefined;
  const deadline = expiresAt ?? data?.expires_at ?? null;
  const left = secondsLeft(deadline, now);
  const pollingExhausted = now - startedAt.current >= maxAttempts * POLL_INTERVAL_MS;

  const phase = awaitingPhase(data, { pollingExhausted, secondsLeft: left });
  const waiting = phase === 'waiting' || phase === 'loading';

  // 1 s ticker for the countdown, only while waiting.
  useEffect(() => {
    if (!waiting) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [waiting]);

  // Notify once per phase change (the callback identity may change each render).
  const onPhaseChangeRef = useRef(onPhaseChange);
  onPhaseChangeRef.current = onPhaseChange;
  useEffect(() => { onPhaseChangeRef.current?.(phase); }, [phase]);

  const copy = async (key: string, value: string) => {
    try {
      await Clipboard.setStringAsync(value);
      setCopied(key);
    } catch {
      setCopied(null);
    }
  };

  const header = (() => {
    switch (phase) {
      case 'completed':
        return { icon: 'check-circle-outline' as const, color: colors.primary, title: t('payments.awaiting.completed') };
      case 'failed':
        return { icon: 'close-circle-outline' as const, color: colors.error, title: t('payments.awaiting.failed') };
      case 'expired':
        return { icon: 'timer-off-outline' as const, color: colors.error, title: t('payments.awaiting.expired') };
      case 'timeout':
        return { icon: 'clock-alert-outline' as const, color: colors.onSurfaceVariant, title: t('payments.awaiting.timeout') };
      default:
        return {
          icon: 'cellphone-message' as const,
          color: colors.primary,
          title: flow === 'push_request'
            ? (phoneMasked
                ? t('payments.awaiting.confirmOnPhoneMasked', { phone: phoneMasked })
                : t('payments.awaiting.confirmOnPhone'))
            : t('payments.awaiting.payFromWallet'),
        };
    }
  })();

  // Server-side instructions win; else the in-memory initiation response.
  const instructions = data?.instructions ?? initialInstructions ?? null;
  const merchantCode = instructions?.merchant_code ?? null;
  const reference = instructions?.payment_reference ?? null;
  const ussdCode = instructions?.ussd_code ?? null;

  const rows: { key: string; label: string; value: string }[] = [];
  if (flow === 'payer_initiated' && merchantCode) {
    rows.push({ key: 'merchant', label: t('payments.awaiting.merchantCode'), value: merchantCode });
  }
  if (reference) rows.push({ key: 'reference', label: t('payments.awaiting.reference'), value: reference });
  if (flow === 'payer_initiated' && ussdCode) {
    rows.push({ key: 'ussd', label: t('payments.awaiting.ussdCode'), value: ussdCode });
  }

  return (
    <Surface
      style={[styles.card, { padding: spacing.lg, borderRadius: borderRadius.lg, backgroundColor: colors.surface }]}
      elevation={1}
    >
      <View style={styles.headerRow} accessibilityRole="header" accessibilityLiveRegion="polite">
        {waiting ? (
          <ActivityIndicator size="small" color={header.color} accessibilityLabel={t('payments.awaiting.checking')} />
        ) : (
          <MaterialCommunityIcons name={header.icon} size={32} color={header.color} accessibilityElementsHidden importantForAccessibility="no" />
        )}
        <Text variant="titleMedium" style={[styles.title, { color: colors.onSurface }]}>
          {header.title}
        </Text>
      </View>

      {waiting && (
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginTop: spacing.sm }}>
          {flow === 'push_request'
            ? t('payments.awaiting.pushHint')
            : merchantCode
              ? t('payments.awaiting.payerHint')
              : t('payments.awaiting.checking')}
        </Text>
      )}

      {waiting && left != null && left > 0 && (
        <View
          style={[styles.countdown, { marginTop: spacing.md, borderRadius: borderRadius.sm, backgroundColor: colors.surfaceVariant }]}
          accessible
          accessibilityLabel={t('payments.awaiting.countdownA11y', { minutes: Math.ceil(left / 60) })}
        >
          <Text variant="labelMedium" style={{ color: colors.onSurfaceVariant }}>
            {t('payments.awaiting.timeLeft')}
          </Text>
          <Text variant="headlineSmall" style={[styles.mono, { color: colors.onSurface }]}>
            {formatCountdown(left)}
          </Text>
        </View>
      )}

      {(waiting || phase === 'timeout') && rows.length > 0 && (
        <View style={{ marginTop: spacing.md, gap: spacing.sm }}>
          {rows.map((r) => (
            <View key={r.key} style={[styles.row, { borderColor: colors.outlineVariant, borderRadius: borderRadius.sm }]}>
              <View style={{ flex: 1 }}>
                <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{r.label}</Text>
                <Text variant="titleMedium" selectable style={[styles.mono, { color: colors.onSurface }]}>
                  {r.value}
                </Text>
              </View>
              <Button
                compact
                icon={copied === r.key ? 'check' : 'content-copy'}
                onPress={() => void copy(r.key, r.value)}
                style={styles.copyBtn}
                contentStyle={styles.copyContent}
                accessibilityLabel={t('payments.awaiting.copyA11y', { label: r.label })}
              >
                {copied === r.key ? t('payments.awaiting.copied') : t('payments.awaiting.copy')}
              </Button>
            </View>
          ))}
        </View>
      )}

      {phase === 'completed' && completedActions ? (
        <View style={{ marginTop: spacing.lg, gap: spacing.sm }}>{completedActions}</View>
      ) : null}

      {(phase === 'expired' || phase === 'failed') && (
        <View style={{ marginTop: spacing.md, gap: spacing.sm }}>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
            {phase === 'expired' ? t('payments.awaiting.expiredHint') : t('payments.awaiting.failedHint')}
          </Text>
          <Button
            mode="contained"
            icon="refresh"
            onPress={onRetry}
            contentStyle={styles.actionContent}
            accessibilityLabel={t('payments.awaiting.retryA11y')}
          >
            {t('payments.awaiting.retry')}
          </Button>
        </View>
      )}

      {phase === 'timeout' && (
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginTop: spacing.md }}>
          {t('payments.awaiting.timeoutHint')}
        </Text>
      )}

      {footerActions ? <View style={{ marginTop: spacing.md, gap: spacing.sm }}>{footerActions}</View> : null}
    </Surface>
  );
}

const styles = StyleSheet.create({
  card: { width: '100%', maxWidth: 480 },
  headerRow: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  title: { flex: 1, fontWeight: '700' },
  countdown: { alignItems: 'center', paddingVertical: 8 },
  mono: { fontVariant: ['tabular-nums'], fontWeight: '700' },
  row: { flexDirection: 'row', alignItems: 'center', borderWidth: 1, paddingHorizontal: 12, paddingVertical: 8, gap: 8 },
  copyBtn: { minHeight: 44, justifyContent: 'center' },
  copyContent: { minHeight: 44 },
  actionContent: { minHeight: 48 },
});
