/**
 * RetryPaymentSheet — modal that lets the citizen re-initiate a payment for an
 * existing service request after a failed/cancelled/abandoned attempt.
 *
 * Web parity: same workflow as `dashboard/service-requests/[id]` "Retry payment".
 *
 * Backend wiring:
 *   GET  /service-requests/{id}/payment/methods   -> list of active methods
 *   POST /service-requests/{id}/payment/initiate  -> redirect_url | agent_validation
 *        | wait_confirmation / payer_instructions (F6b: phone approval or
 *          merchant code, no redirect → the parent opens the waiting screen)
 *
 * The list of methods is built dynamically by the backend's
 * `payment_processor_registry`, so this component never hardcodes the catalogue
 * (and stays correct when a new processor — e.g. card — is enabled in prod).
 */

import { useEffect, useMemo, useState } from 'react';
import { StyleSheet, View } from 'react-native';
import { openExternalUrl } from '@core/utils/external-url';
import {
  ActivityIndicator,
  Button,
  HelperText,
  Modal,
  Portal,
  RadioButton,
  Text,
  TextInput,
} from 'react-native-paper';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import {
  useRequestPaymentMethods,
  useRetryRequestPayment,
  type PaymentMethod,
  type RequestPaymentMethodInfo,
} from '@modules/payments';
import { getCurrentLanguage } from '@core/i18n';
import { WalletChooser } from './wallet-chooser';
import {
  GQ_PHONE_INPUT_MAX_LENGTH,
  isValidGqPhone,
  normalizeGqPhone,
} from '../utils/gq-phone';
import {
  awaitingRouteParams,
  needsProviderChoice,
  nextStepAfterInitiation,
  paymentResultHref,
  paymentRoutingErrorCode,
  phoneRequiredFor,
  providerChoiceComplete,
  providerCodeToSend,
  routingErrorKey,
} from '../utils/payment-flow';

interface Props {
  visible: boolean;
  onDismiss: () => void;
  serviceRequestId: string;
  /** Called with the result so the parent can show snackbars / refetch. */
  onResult: (outcome:
    | { kind: 'redirect'; url: string }
    /** F6b — phone approval / merchant code: open the waiting screen at `href`. */
    | { kind: 'awaiting'; href: string }
    | { kind: 'agent_validation'; messageKey: 'cash' | 'check' | 'generic' }
    | { kind: 'error'; message: string }
  ) => void;
}

function methodLabel(m: RequestPaymentMethodInfo): string {
  const lang = getCurrentLanguage();
  if (lang === 'fr') return m.label_fr;
  if (lang === 'en') return m.label_en;
  return m.label_es;
}

function methodIconHint(m: PaymentMethod): string {
  switch (m) {
    case 'mobile_money':
      return 'cellphone';
    case 'card':
      return 'credit-card-outline';
    case 'bank_transfer':
      return 'bank-transfer';
    case 'cash':
      return 'cash';
    case 'check':
      return 'checkbook';
    default:
      return 'currency-usd';
  }
}

export function RetryPaymentSheet({
  visible,
  onDismiss,
  serviceRequestId,
  onResult,
}: Props) {
  const { t } = useTranslation();
  const { colors, spacing, borderRadius } = useAppTheme();

  const methodsQuery = useRequestPaymentMethods(serviceRequestId, visible);
  const retry = useRetryRequestPayment();

  const [selected, setSelected] = useState<PaymentMethod | null>(null);
  const [providerCode, setProviderCode] = useState<string | null>(null);
  const [phone, setPhone] = useState('');

  // Default-select either the backend default_method or the first method in the list.
  useEffect(() => {
    if (!visible) return;
    if (selected) return;
    const data = methodsQuery.data;
    if (!data) return;
    const def = data.default_method ?? data.methods[0]?.code ?? null;
    if (def) setSelected(def);
  }, [visible, methodsQuery.data, selected]);

  // Reset on close so re-open starts fresh.
  useEffect(() => {
    if (visible) return;
    setSelected(null);
    setProviderCode(null);
    setPhone('');
  }, [visible]);

  const selectedMethod = useMemo<RequestPaymentMethodInfo | undefined>(
    () => methodsQuery.data?.methods.find((m) => m.code === selected) ?? undefined,
    [methodsQuery.data, selected],
  );

  const chooseWallet = needsProviderChoice(selectedMethod);
  const phoneRequired = phoneRequiredFor(selectedMethod, providerCode);
  const phoneValid = !phoneRequired || isValidGqPhone(phone);
  const canSubmit = !!selectedMethod
    && providerChoiceComplete(selectedMethod, providerCode)
    && phoneValid
    && !retry.isPending;

  const routingMessage = (errOrResult: unknown): string | null => {
    const code = paymentRoutingErrorCode(errOrResult);
    return code ? t(routingErrorKey(code)) : null;
  };

  const handleSubmit = async () => {
    if (!selectedMethod) return;
    try {
      const normalized = phoneRequired ? normalizeGqPhone(phone) : null;
      const provider = providerCodeToSend(selectedMethod, providerCode);
      const res = await retry.mutateAsync({
        serviceRequestId,
        body: {
          payment_method: selectedMethod.code,
          ...(normalized ? { phone_number: normalized } : {}),
          ...(provider ? { provider_code: provider } : {}),
        },
      });
      if (!res.success) {
        onResult({
          kind: 'error',
          message: routingMessage(res) ?? res.message_es ?? t('payments.result.failed'),
        });
        return;
      }
      const next = nextStepAfterInitiation(res);
      if (next.kind === 'await') {
        onResult({
          kind: 'awaiting',
          href: paymentResultHref(awaitingRouteParams(serviceRequestId, next, {
            paymentId: res.payment_id,
          })),
        });
        onDismiss();
        return;
      }
      if (next.kind === 'redirect') {
        onResult({ kind: 'redirect', url: next.url });
        onDismiss();
        // Open the checkout page in the system browser. Deep-linking back
        // is handled by `app/_layout.tsx` (deep-link router).
        await openExternalUrl(next.url); // https only
        return;
      }
      if (res.action_type === 'agent_validation') {
        const messageKey: 'cash' | 'check' | 'generic' =
          selectedMethod.code === 'cash' ? 'cash'
          : selectedMethod.code === 'check' ? 'check'
          : 'generic';
        onResult({ kind: 'agent_validation', messageKey });
        onDismiss();
        return;
      }
      onResult({ kind: 'error', message: t('payments.retry.unknownResponse') });
    } catch (err) {
      const message = routingMessage(err) ?? (err instanceof Error ? err.message : t('common.error'));
      onResult({ kind: 'error', message });
    }
  };

  return (
    <Portal>
      <Modal
        visible={visible}
        onDismiss={onDismiss}
        contentContainerStyle={[
          styles.modal,
          {
            backgroundColor: colors.surface,
            borderRadius: borderRadius.md,
            padding: spacing.md,
          },
        ]}
      >
        <Text
          variant="titleMedium"
          style={{ color: colors.onSurface, fontWeight: '600', marginBottom: spacing.sm }}
        >
          {t('payments.retry.title')}
        </Text>
        <Text
          variant="bodySmall"
          style={{ color: colors.onSurfaceVariant, marginBottom: spacing.md }}
        >
          {t('payments.retry.subtitle')}
        </Text>

        {methodsQuery.isLoading ? (
          <View style={styles.loadingRow}>
            <ActivityIndicator size="small" color={colors.primary} />
          </View>
        ) : methodsQuery.isError || !methodsQuery.data ? (
          <Text
            variant="bodySmall"
            style={{ color: colors.error, marginBottom: spacing.md }}
          >
            {t('payments.retry.methodsLoadError')}
          </Text>
        ) : (
          <RadioButton.Group
            onValueChange={(v) => { setSelected(v as PaymentMethod); setProviderCode(null); }}
            value={selected ?? ''}
          >
            {methodsQuery.data.methods.map((m) => (
              <RadioButton.Item
                key={m.code}
                label={methodLabel(m)}
                value={m.code}
                position="trailing"
                style={styles.radioItem}
                accessibilityLabel={`${methodLabel(m)} (${methodIconHint(m.code)})`}
              />
            ))}
          </RadioButton.Group>
        )}

        {chooseWallet && selectedMethod?.providers ? (
          <WalletChooser
            providers={selectedMethod.providers}
            value={providerCode}
            onChange={setProviderCode}
            disabled={retry.isPending}
            showRequiredHint
          />
        ) : null}

        {phoneRequired ? (
          <View>
            <TextInput
              mode="outlined"
              label={t('payments.retry.phoneLabel')}
              placeholder={t('payments.phone.placeholder')}
              keyboardType="phone-pad"
              autoComplete="tel"
              textContentType="telephoneNumber"
              maxLength={GQ_PHONE_INPUT_MAX_LENGTH}
              value={phone}
              onChangeText={setPhone}
              style={{ marginTop: spacing.sm }}
              autoCorrect={false}
              error={phone.length > 0 && !phoneValid}
              accessibilityLabel={t('payments.retry.phoneLabel')}
              accessibilityHint={t('payments.phone.pushHint')}
            />
            <HelperText type={phone.length > 0 && !phoneValid ? 'error' : 'info'} visible>
              {phone.length > 0 && !phoneValid ? t('payments.phone.invalid') : t('payments.phone.pushHint')}
            </HelperText>
          </View>
        ) : null}

        <View style={[styles.actionsRow, { marginTop: spacing.md }]}>
          <Button onPress={onDismiss} disabled={retry.isPending}>
            {t('common.cancel')}
          </Button>
          <Button
            mode="contained"
            onPress={handleSubmit}
            disabled={!canSubmit}
            loading={retry.isPending}
            style={{ marginLeft: spacing.sm }}
          >
            {t('payments.retry.submit')}
          </Button>
        </View>
      </Modal>
    </Portal>
  );
}

const styles = StyleSheet.create({
  modal: { marginHorizontal: 16 },
  loadingRow: { paddingVertical: 24, alignItems: 'center' },
  radioItem: { minHeight: 48 },
  actionsRow: { flexDirection: 'row', justifyContent: 'flex-end' },
});
