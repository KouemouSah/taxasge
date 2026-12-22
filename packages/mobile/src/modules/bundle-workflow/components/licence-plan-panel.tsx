/**
 * Company screen — instalment plan of the current licence (mobile).
 *
 * Active plan: schedule + pay the next tranche (mobile money → checkout page,
 * or F6b phone approval / merchant code with an inline waiting panel;
 * cash → QR slip) + cancel before the first payment (two-step, no Alert).
 * No plan but instalments allowed: entry point to the bundle wizard.
 */
import { useState } from 'react';
import { View, StyleSheet } from 'react-native';
import { openExternalUrl } from '@core/utils/external-url';
import { ActivityIndicator, Button, HelperText, RadioButton, Text, TextInput } from 'react-native-paper';
import { router } from 'expo-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAppTheme } from '@core/theme';
import { downloadPaymentSlip } from '@modules/companies/services/company-pdf';
import { PaymentAwaitingPanel } from '@modules/payments/components/payment-awaiting-panel';
import { WalletChooser } from '@modules/payments/components/wallet-chooser';
import { GQ_PHONE_INPUT_MAX_LENGTH, normalizeGqPhone } from '@modules/payments/utils/gq-phone';
import {
  needsProviderChoice,
  nextStepAfterInitiation,
  phoneRequiredFor,
  providerCodeToSend,
} from '@modules/payments/utils/payment-flow';
import * as bundleApi from '../services/bundle-api';
import type { BundlePaymentResult, PaymentMethod } from '../types';
import {
  COUNTER_METHOD,
  apiErrorMessage,
  canSubmitMethod,
  electronicMethods,
  findElectronicMethod,
  formatXAF,
  isValidGqPhone,
  methodLabel,
  toLang,
} from '../utils/payment';
import { InstallmentPlanSummary } from './installment-plan-summary';

const L = {
  loading: { es: 'Cargando las opciones de pago…', fr: 'Chargement des options de paiement…', en: 'Loading payment options…' },
  loadError: { es: 'Opciones de pago no disponibles.', fr: 'Options de paiement indisponibles.', en: 'Payment options unavailable.' },
  retry: { es: 'Reintentar', fr: 'Réessayer', en: 'Retry' },
  eligible: {
    es: 'Puede pagar esta licencia a plazos (hasta {n} cuotas).',
    fr: "Vous pouvez payer cette licence en plusieurs fois (jusqu'à {n} échéances).",
    en: 'You can pay this licence in instalments (up to {n} tranches).',
  },
  choose: { es: 'Elegir', fr: 'Choisir', en: 'Choose' },
  cash: { es: 'Efectivo (ventanilla del Tesoro)', fr: 'Espèces (guichet du Trésor)', en: 'Cash (Treasury counter)' },
  phone: { es: 'Número de teléfono', fr: 'Numéro de téléphone', en: 'Phone number' },
  phoneInvalid: {
    es: 'Número inválido: 9 cifras que empiezan por 222, 333, 551 o 555, con o sin +240',
    fr: 'Numéro invalide : 9 chiffres commençant par 222, 333, 551 ou 555, avec ou sans +240',
    en: 'Invalid number: 9 digits starting with 222, 333, 551 or 555, with or without +240',
  },
  pay: { es: 'Pagar la cuota', fr: "Payer l'échéance", en: 'Pay tranche' },
  inProgress: {
    es: 'Una cuota está en curso de pago.',
    fr: 'Une échéance est en cours de paiement.',
    en: 'A tranche is being paid.',
  },
  registered: { es: 'Pago registrado', fr: 'Paiement enregistré', en: 'Payment registered' },
  slip: { es: 'Comprobante (QR)', fr: 'Justificatif (QR)', en: 'Slip (QR)' },
  slipError: { es: 'No se pudo descargar el comprobante.', fr: 'Impossible de télécharger le justificatif.', en: 'Could not download the slip.' },
  cancel: { es: 'Anular el plan', fr: 'Annuler le plan', en: 'Cancel the plan' },
  confirmCancel: {
    es: '¿Anular? Las obligaciones vuelven a pagarse en una sola vez.',
    fr: 'Annuler ? Les obligations redeviennent payables en une fois.',
    en: 'Cancel? The obligations become payable at once again.',
  },
  confirm: { es: 'Confirmar', fr: 'Confirmer', en: 'Confirm' },
  keep: { es: 'Mantener', fr: 'Conserver', en: 'Keep' },
  failed: { es: 'La operación falló.', fr: "L'opération a échoué.", en: 'The operation failed.' },
} as const;

export function LicencePlanPanel({ licenseId, companyId, lang: rawLang }: {
  licenseId: string; companyId: string; lang: string;
}) {
  const { colors } = useAppTheme();
  const lang = toLang(rawLang);
  const qc = useQueryClient();
  const [method, setMethodState] = useState<PaymentMethod | null>(null);
  const [providerCode, setProviderCode] = useState<string | null>(null);
  const [phone, setPhone] = useState('');
  // A wallet belongs to one method: changing method resets the choice.
  const setMethod = (m: PaymentMethod) => { setMethodState(m); setProviderCode(null); };
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastResult, setLastResult] = useState<BundlePaymentResult | null>(null);
  const [slipFailed, setSlipFailed] = useState(false);

  const optionsKey = ['licence-payment-options', licenseId];
  const options = useQuery({
    queryKey: optionsKey,
    queryFn: () => bundleApi.getPaymentOptions(licenseId),
    staleTime: 30_000,
  });
  const refreshAll = () => {
    void qc.invalidateQueries({ queryKey: optionsKey });
    void qc.invalidateQueries({ queryKey: ['bundles', 'my-companies', companyId] });
  };

  const plan = options.data?.active_plan ?? null;
  const next = plan?.installments.find((i) => i.seq === plan.next_installment_seq) ?? null;
  const inFlight = !!plan?.installments.some((i) => i.status === 'payment_pending');
  const cancellable = !!plan && plan.amount_paid <= 0
    && !plan.installments.some((i) => i.status === 'paid' || i.status === 'payment_pending');
  // F6b: electronic methods = those with a ready provider (backend list).
  const electronic = electronicMethods(options.data?.payment_methods);
  const routed = findElectronicMethod(options.data?.payment_methods, method);
  const chooseWallet = needsProviderChoice(routed);
  const needsPhone = phoneRequiredFor(routed, providerCode);
  const phoneError = needsPhone && phone.length > 0 && !isValidGqPhone(phone);

  const pay = useMutation({
    mutationFn: () => {
      if (!plan || !next || !method) throw new Error('INSTALLMENT_NOT_PAYABLE');
      const normalized = needsPhone ? normalizeGqPhone(phone) : null;
      const provider = providerCodeToSend(routed, providerCode);
      return bundleApi.payInstallment(licenseId, plan.id, next.seq, {
        payment_method: method,
        ...(normalized ? { phone_number: normalized } : {}),
        ...(provider ? { provider_code: provider } : {}),
      });
    },
    onMutate: () => { setError(null); setLastResult(null); setSlipFailed(false); },
    onSuccess: async (result) => {
      setLastResult(result);
      refreshAll();
      // Checkout page → browser; F6b phone approval / merchant code → the
      // waiting panel below (no redirect).
      const step = nextStepAfterInitiation(result);
      // Checkout URL from the API: https only (MobSF js_deeplink_open_url).
      if (step.kind === 'redirect') await openExternalUrl(step.url);
    },
    onError: (e) => setError(apiErrorMessage(e, lang, L.failed[lang])),
  });

  const cancel = useMutation({
    mutationFn: () => {
      if (!plan) throw new Error('PLAN_NOT_FOUND');
      return bundleApi.cancelPaymentPlan(licenseId, plan.id);
    },
    onMutate: () => setError(null),
    onSuccess: () => { setConfirming(false); refreshAll(); },
    onError: (e) => { setConfirming(false); setError(apiErrorMessage(e, lang, L.failed[lang])); },
  });

  const onSlip = async (r: BundlePaymentResult) => {
    setSlipFailed(false);
    try {
      await downloadPaymentSlip(r.payment_id, r.payment_reference);
    } catch {
      setSlipFailed(true);
    }
  };

  if (options.isLoading) {
    return (
      <View style={s.inline} accessibilityRole="progressbar">
        <ActivityIndicator size="small" color={colors.primary} />
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{L.loading[lang]}</Text>
      </View>
    );
  }
  if (options.isError || !options.data) {
    return (
      <View style={s.inline} accessibilityRole="alert">
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, flex: 1 }}>{L.loadError[lang]}</Text>
        <Button compact onPress={() => void options.refetch()}>{L.retry[lang]}</Button>
      </View>
    );
  }

  if (!plan) {
    const isEmpty = !options.data.installments.eligible;
    if (isEmpty) return null;
    return (
      <View style={[s.inline, s.box, { borderColor: colors.outlineVariant }]}>
        <Text variant="bodySmall" style={{ flex: 1 }}>
          {L.eligible[lang].replace('{n}', String(options.data.installments.max_installments))}
        </Text>
        <Button
          mode="outlined"
          compact
          onPress={() => router.push(`/bundle-wizard?company_id=${encodeURIComponent(companyId)}` as never)}
        >
          {L.choose[lang]}
        </Button>
      </View>
    );
  }

  const awaiting = lastResult ? nextStepAfterInitiation(lastResult) : null;
  const footer = (
    <View style={{ gap: 8 }}>
      {lastResult && awaiting?.kind === 'await' && lastResult.service_request_id ? (
        <PaymentAwaitingPanel
          serviceRequestId={lastResult.service_request_id}
          flow={awaiting.flow}
          expiresAt={awaiting.expiresAt}
          initialInstructions={awaiting.instructions}
          phoneMasked={awaiting.instructions?.payer_phone_masked}
          onRetry={() => { setLastResult(null); refreshAll(); }}
          onPhaseChange={(phase) => { if (phase === 'completed') refreshAll(); }}
        />
      ) : lastResult && (
        <View style={[s.box, { borderColor: colors.primary, gap: 6 }]} accessibilityRole="summary">
          <Text variant="bodySmall" style={{ fontWeight: '600' }}>
            {L.registered[lang]} · {lastResult.payment_reference}
          </Text>
          {lastResult.slip_url ? (
            <Button mode="outlined" icon="qrcode" compact onPress={() => void onSlip(lastResult)}>
              {L.slip[lang]}
            </Button>
          ) : null}
          {slipFailed && <Text variant="bodySmall" style={{ color: colors.error }}>{L.slipError[lang]}</Text>}
        </View>
      )}
      {inFlight && !lastResult && (
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{L.inProgress[lang]}</Text>
      )}
      {next && !inFlight && (
        <>
          <RadioButton.Group onValueChange={(v) => setMethod(v as PaymentMethod)} value={method ?? ''}>
            {electronic.map((m) => (
              <RadioButton.Item key={m.code} label={methodLabel(m, lang)} value={m.code} style={s.radioItem} />
            ))}
            <RadioButton.Item label={L.cash[lang]} value={COUNTER_METHOD} style={s.radioItem} />
          </RadioButton.Group>
          {chooseWallet && routed?.providers && (
            <WalletChooser
              providers={routed.providers}
              value={providerCode}
              onChange={setProviderCode}
              disabled={pay.isPending}
              showRequiredHint
            />
          )}
          {needsPhone && (
            <View>
              <TextInput
                label={L.phone[lang]}
                value={phone}
                onChangeText={setPhone}
                mode="outlined"
                keyboardType="phone-pad"
                autoComplete="tel"
                maxLength={GQ_PHONE_INPUT_MAX_LENGTH}
                error={phoneError}
                accessibilityLabel={L.phone[lang]}
              />
              <HelperText type="error" visible={phoneError}>{L.phoneInvalid[lang]}</HelperText>
            </View>
          )}
          <Button
            mode="contained"
            icon="credit-card-outline"
            onPress={() => pay.mutate()}
            loading={pay.isPending}
            disabled={!canSubmitMethod(method, phone, routed, providerCode) || pay.isPending}
          >
            {`${L.pay[lang]} ${next.seq}/${plan.installments_count} · ${formatXAF(next.amount)}`}
          </Button>
        </>
      )}
      {error && (
        <Text variant="bodySmall" style={{ color: colors.error }} accessibilityRole="alert">{error}</Text>
      )}
      {cancellable && (confirming ? (
        <View style={{ gap: 6 }}>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{L.confirmCancel[lang]}</Text>
          <View style={s.inline}>
            <Button
              mode="contained"
              buttonColor={colors.error}
              textColor={colors.onError}
              onPress={() => cancel.mutate()}
              loading={cancel.isPending}
              disabled={cancel.isPending}
            >
              {L.confirm[lang]}
            </Button>
            <Button onPress={() => setConfirming(false)}>{L.keep[lang]}</Button>
          </View>
        </View>
      ) : (
        <Button icon="close-circle-outline" onPress={() => setConfirming(true)} textColor={colors.onSurfaceVariant}>
          {L.cancel[lang]}
        </Button>
      ))}
    </View>
  );

  return <InstallmentPlanSummary plan={plan} lang={lang} footer={footer} />;
}

const s = StyleSheet.create({
  inline: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  box: { borderWidth: 1, borderRadius: 10, padding: 10 },
  radioItem: { minHeight: 48 },
});
