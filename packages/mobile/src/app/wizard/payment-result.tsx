/**
 * Payment Result Screen — wizard exit after a gateway payment.
 *
 * Two entries:
 * 1. Checkout page (BANGE / bank, deep link target):
 *    `facil://wizard/payment-result?session_id=...&service_request_id=...&payment_id=...&status=...`
 *    Polls `GET /service-requests/{service_request_id}/payment/status` every 3s
 *    while non-terminal; stops on `completed | failed | cancelled | refunded`
 *    (request or latest payment) or after 100 attempts (~5 min).
 * 2. Mobile money without checkout page (F6b), pushed by the app:
 *    `/wizard/payment-result?service_request_id=...&flow=push_request|payer_initiated
 *     &expires_at=...&phone_masked=...`
 *    → `PaymentAwaitingPanel` (confirm on the phone + countdown, or merchant
 *    code + reference + USSD), expiry → retry from the request page.
 *    Merchant code / reference / USSD are read ONLY from the status poll
 *    (server-side `instructions`): any such URL param is ignored (a crafted
 *    deep link must not show an attacker's merchant code). The raw phone
 *    number is never part of the URL (only the backend mask, validated).
 *
 * Backend route: `service_requests/api/routes.py::get_payment_status`
 * (`PaymentStatusResponse` + F6b `last_payment_status`, `gateway_flow`, `expires_at`).
 */

import { useEffect, useMemo, useState } from 'react';
import { ActivityIndicator, ScrollView, StyleSheet, View } from 'react-native';
import { Button, Surface, Text } from 'react-native-paper';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { MaterialCommunityIcons } from '@expo/vector-icons';

import { useAppTheme } from '@core/theme';
import {
  PaymentAwaitingPanel,
  parseAwaitingFlow,
  parseIsoParam,
  parsePhoneMask,
  usePaymentStatusPolling,
  type AwaitingFlow,
} from '@modules/payments';

const MAX_ATTEMPTS = 100;
const POLL_INTERVAL_MS = 3000;
const POLL_TIMEOUT_MS = MAX_ATTEMPTS * POLL_INTERVAL_MS;

type UIPhase = 'loading' | 'polling' | 'completed' | 'failed' | 'timeout';

type Params = {
  session_id?: string;
  service_request_id?: string;
  payment_id?: string;
  status?: string;
  flow?: string;
  expires_at?: string;
  phone_masked?: string;
};

function useResultNavigation(serviceRequestId: string | null, paymentId: string | null) {
  const router = useRouter();
  const viewRequest = () => {
    if (!serviceRequestId) {
      router.replace('/(tabs)/requests' as never);
      return;
    }
    router.replace(`/(tabs)/requests/${serviceRequestId}` as never);
  };
  const viewPayment = () => {
    if (!paymentId) return;
    const target = serviceRequestId
      ? `/(tabs)/payments/${paymentId}?serviceRequestId=${serviceRequestId}`
      : `/(tabs)/payments/${paymentId}`;
    router.replace(target as never);
  };
  const goHome = () => router.replace('/(tabs)' as never);
  /** Back to the request page (its "retry payment" CTA) — pops to it when it
   *  is already below in the stack (retry sheet), else replaces this screen. */
  const retryFromRequest = () => {
    if (!serviceRequestId) return viewRequest();
    router.dismissTo(`/(tabs)/requests/${serviceRequestId}` as never);
  };
  return { viewRequest, viewPayment, goHome, retryFromRequest };
}

export default function PaymentResultScreen() {
  const params = useLocalSearchParams<Params>();
  const flow = parseAwaitingFlow(params.flow);
  const serviceRequestId = params.service_request_id ?? null;

  if (flow && serviceRequestId) {
    return <AwaitingResult params={params} flow={flow} serviceRequestId={serviceRequestId} />;
  }
  return <RedirectResult params={params} serviceRequestId={serviceRequestId} />;
}

// ---------------------------------------------------------------------------
// F6b — phone approval / merchant code
// ---------------------------------------------------------------------------

function AwaitingResult({
  params,
  flow,
  serviceRequestId,
}: {
  params: Params;
  flow: AwaitingFlow;
  serviceRequestId: string;
}) {
  const { t } = useTranslation();
  const { colors, spacing } = useAppTheme();
  const paymentId = params.payment_id ?? null;
  const nav = useResultNavigation(serviceRequestId, paymentId);

  return (
    <SafeAreaView style={[styles.container, { backgroundColor: colors.background }]}>
      <ScrollView contentContainerStyle={[styles.scroll, { padding: spacing.lg }]}>
        <PaymentAwaitingPanel
          serviceRequestId={serviceRequestId}
          flow={flow}
          expiresAt={parseIsoParam(params.expires_at)}
          phoneMasked={parsePhoneMask(params.phone_masked)}
          // The request page holds the "retry payment" action (cancelled payment).
          onRetry={nav.retryFromRequest}
          completedActions={
            paymentId ? (
              <Button mode="contained" icon="receipt" onPress={nav.viewPayment} contentStyle={styles.action}>
                {t('payments.result.viewReceipt')}
              </Button>
            ) : null
          }
          footerActions={
            <>
              <Button mode="outlined" icon="file-document-outline" onPress={nav.viewRequest} contentStyle={styles.action}>
                {t('payments.result.viewRequest')}
              </Button>
              <Button mode="text" onPress={nav.goHome} contentStyle={styles.action}>
                {t('payments.result.goHome')}
              </Button>
            </>
          }
        />
      </ScrollView>
    </SafeAreaView>
  );
}

// ---------------------------------------------------------------------------
// Checkout page (redirect) — unchanged contract, F6b-aware verdict
// ---------------------------------------------------------------------------

function RedirectResult({ params, serviceRequestId }: { params: Params; serviceRequestId: string | null }) {
  const { t } = useTranslation();
  const { colors, spacing, borderRadius } = useAppTheme();

  const polling = usePaymentStatusPolling(serviceRequestId, {
    enabled: !!serviceRequestId,
    intervalMs: POLL_INTERVAL_MS,
    maxAttempts: MAX_ATTEMPTS,
  });

  // Independent fail-safe timeout: if backend never reports a terminal status
  // within ~5 min, switch to the "timeout" phase regardless of the polling hook.
  const [timedOut, setTimedOut] = useState(false);
  useEffect(() => {
    if (!serviceRequestId) return undefined;
    setTimedOut(false);
    const timer = setTimeout(() => setTimedOut(true), POLL_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [serviceRequestId]);

  const phase: UIPhase = useMemo(() => {
    if (!serviceRequestId) {
      return params.status === 'failed' ? 'failed' : 'timeout';
    }
    const status = polling.data?.status;
    const last = polling.data?.last_payment_status;
    if (status === 'completed' || status === 'refunded' || last === 'completed') return 'completed';
    // F6b — the latest payment's verdict wins over an older request status
    // (a previous failed attempt must not hide the one in progress).
    if (last) {
      if (last === 'failed' || last === 'cancelled') return 'failed';
    } else if (status === 'failed' || status === 'cancelled') {
      return 'failed';
    }
    if (timedOut) return 'timeout';
    if (polling.isLoading || !polling.data) return 'loading';
    return 'polling';
  }, [serviceRequestId, params.status, polling.isLoading, polling.data, timedOut]);

  const config = (() => {
    switch (phase) {
      case 'completed':
        return { icon: 'check-circle-outline' as const, color: colors.primary, title: t('payments.result.completed') };
      case 'failed':
        return { icon: 'close-circle-outline' as const, color: colors.error, title: t('payments.result.failed') };
      case 'timeout':
        return { icon: 'clock-alert-outline' as const, color: colors.onSurfaceVariant, title: t('payments.result.timeout') };
      case 'polling':
        return { icon: 'progress-clock' as const, color: colors.primary, title: t('payments.result.processing') };
      case 'loading':
      default:
        return { icon: 'progress-clock' as const, color: colors.primary, title: t('payments.result.checking') };
    }
  })();

  const showSpinner = phase === 'loading' || phase === 'polling';
  const paymentId = polling.data?.payment_id ?? params.payment_id ?? null;
  const nav = useResultNavigation(serviceRequestId, paymentId);

  return (
    <SafeAreaView style={[styles.container, { backgroundColor: colors.background }]}>
      <View style={[styles.content, { padding: spacing.lg }]}>
        <Surface
          style={[
            styles.card,
            {
              padding: spacing.xl,
              borderRadius: borderRadius.lg,
              backgroundColor: colors.surface,
            },
          ]}
          elevation={1}
        >
          {showSpinner ? (
            <ActivityIndicator size="large" color={config.color} style={{ marginBottom: 12 }} />
          ) : (
            <MaterialCommunityIcons name={config.icon} size={72} color={config.color} />
          )}
          <Text
            variant="titleMedium"
            style={[styles.title, { color: colors.onSurface, marginTop: spacing.md }]}
            accessibilityLiveRegion="polite"
          >
            {config.title}
          </Text>

          {phase === 'completed' ? (
            <View style={{ marginTop: spacing.lg, gap: 12, width: '100%' }}>
              {paymentId ? (
                <Button mode="contained" icon="receipt" onPress={nav.viewPayment}>
                  {t('payments.result.viewReceipt')}
                </Button>
              ) : null}
              <Button mode="outlined" icon="file-document-outline" onPress={nav.viewRequest}>
                {t('payments.result.viewRequest')}
              </Button>
            </View>
          ) : null}

          {phase === 'failed' ? (
            <View style={{ marginTop: spacing.lg, gap: 12, width: '100%' }}>
              {/* The request page holds the "retry payment" action. */}
              <Button mode="contained" icon="refresh" onPress={nav.viewRequest}>
                {t('payments.result.retry')}
              </Button>
              <Button mode="outlined" onPress={nav.goHome}>
                {t('payments.result.goHome')}
              </Button>
            </View>
          ) : null}

          {phase === 'timeout' ? (
            <Button
              mode="outlined"
              style={{ marginTop: spacing.lg }}
              onPress={nav.viewRequest}
            >
              {t('payments.result.viewRequest')}
            </Button>
          ) : null}
        </Surface>
      </View>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { flex: 1, justifyContent: 'center', alignItems: 'center' },
  scroll: { flexGrow: 1, justifyContent: 'center', alignItems: 'center' },
  card: { alignItems: 'center', width: '100%', maxWidth: 420 },
  title: { fontWeight: '700', textAlign: 'center' },
  action: { minHeight: 48 },
});
