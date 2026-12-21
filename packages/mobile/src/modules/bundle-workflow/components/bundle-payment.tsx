import { View, StyleSheet } from 'react-native';
import { Text, TextInput, RadioButton, ActivityIndicator, Chip, HelperText } from 'react-native-paper';
import { useAppTheme } from '@core/theme';
import { CompanyCard } from './company-card';
import { InstallmentPlanSummary } from './installment-plan-summary';
import type { useBundleWizard } from '../services/bundle-hooks';
import type { PaymentMethod, PaymentSchedule } from '../types';
import { WalletChooser } from '@modules/payments/components/wallet-chooser';
import { GQ_PHONE_INPUT_MAX_LENGTH } from '@modules/payments/utils/gq-phone';
import { needsProviderChoice, phoneRequiredFor } from '@modules/payments/utils/payment-flow';
import {
  COUNTER_METHOD,
  electronicMethods,
  findElectronicMethod,
  formatDay,
  formatXAF,
  isValidGqPhone,
  methodLabel,
  splitEqual,
  toLang,
} from '../utils/payment';

type Wizard = ReturnType<typeof useBundleWizard>;

const L = {
  processing: { es: 'Procesando pago...', fr: 'Traitement du paiement...', en: 'Processing payment...' },
  summary: { es: 'Resumen', fr: 'Résumé', en: 'Summary' },
  obligations: { es: 'obligaciones', fr: 'obligations', en: 'obligations' },
  collector: {
    es: 'Un único pago al Tesoro, repartido después entre las entidades.',
    fr: 'Un paiement unique au Trésor, réparti ensuite entre les entités.',
    en: 'One payment to the Treasury, then allocated to each entity.',
  },
  schedule: { es: 'Modalidad de pago', fr: 'Modalité de paiement', en: 'Payment schedule' },
  full: { es: 'Pagar ahora', fr: 'Payer maintenant', en: 'Pay now' },
  plan: { es: 'Pagar a plazos', fr: 'Payer en plusieurs fois', en: 'Pay in instalments' },
  count: { es: 'Número de cuotas', fr: "Nombre d'échéances", en: 'Number of tranches' },
  firstNow: {
    es: 'La primera cuota se paga ahora.',
    fr: 'La première échéance se paie maintenant.',
    en: 'The first tranche is paid now.',
  },
  approx: {
    es: 'Importes indicativos: el plan se recalcula sobre la selección.',
    fr: 'Montants indicatifs : le plan est recalculé sur la sélection.',
    en: 'Indicative amounts: the plan is recalculated on the selection.',
  },
  unavailable: {
    es: 'El pago a plazos no está disponible ahora. Puede pagar ahora.',
    fr: 'Le paiement échelonné est indisponible. Vous pouvez payer maintenant.',
    en: 'Instalments are unavailable right now. You can pay now.',
  },
  method: { es: 'Método de pago', fr: 'Méthode de paiement', en: 'Payment method' },
  cash: { es: 'Efectivo (ventanilla del Tesoro)', fr: 'Espèces (guichet du Trésor)', en: 'Cash (Treasury counter)' },
  phone: { es: 'Número de teléfono', fr: 'Numéro de téléphone', en: 'Phone number' },
  phoneInvalid: {
    es: 'Número inválido: 9 cifras que empiezan por 222, 333, 551 o 555, con o sin +240',
    fr: 'Numéro invalide : 9 chiffres commençant par 222, 333, 551 ou 555, avec ou sans +240',
    en: 'Invalid number: 9 digits starting with 222, 333, 551 or 555, with or without +240',
  },
  toPay: { es: 'A pagar ahora', fr: 'À payer maintenant', en: 'To pay now' },
} as const;

export function BundlePaymentStep({ wizard, lang: rawLang }: { wizard: Wizard; lang: string }) {
  const { colors } = useAppTheme();
  const lang = toLang(rawLang);

  if (wizard.isPaymentProcessing) {
    return (
      <View style={s.center} accessibilityRole="progressbar">
        <ActivityIndicator size="large" color={colors.primary} />
        <Text variant="bodyMedium" style={{ color: colors.outline }}>{L.processing[lang]}</Text>
      </View>
    );
  }

  const plan = wizard.activePlan;
  const installments = wizard.paymentOptions?.installments;
  const showPicker = !plan && !!installments?.eligible;
  const preview = installments?.previews.find((p) => p.installments_count === wizard.installmentsCount);
  const coversAll = wizard.selectedObligationIds.size === (wizard.paymentOptions?.payable_obligations.length ?? -1);
  const schedule = preview
    ? (coversAll
        ? preview.installments
        : splitEqual(wizard.selectedRemaining, preview.installments.length)
            .map((amount, i) => ({ ...preview.installments[i], amount })))
    : [];
  const next = plan?.installments.find((i) => i.seq === plan.next_installment_seq);
  const amountNow = next?.amount
    ?? (wizard.paymentSchedule === 'installments' && schedule.length ? schedule[0].amount : wizard.selectedRemaining);
  // F6b: electronic methods = those with a ready provider (backend list).
  const electronic = electronicMethods(wizard.paymentOptions?.payment_methods);
  const routed = findElectronicMethod(wizard.paymentOptions?.payment_methods, wizard.paymentMethod);
  const chooseWallet = needsProviderChoice(routed);
  const needsPhone = phoneRequiredFor(routed, wizard.providerCode);
  const phoneError = needsPhone && wizard.phoneNumber.length > 0 && !isValidGqPhone(wizard.phoneNumber);

  return (
    <View style={s.root}>
      {wizard.selectedCompany && <CompanyCard company={wizard.selectedCompany} />}

      {plan ? (
        <InstallmentPlanSummary plan={plan} lang={lang} compact />
      ) : (
        <View style={[s.card, { backgroundColor: colors.surfaceVariant }]}>
          <Text variant="titleSmall" style={s.bold}>{L.summary[lang]}</Text>
          <Text variant="bodySmall" style={{ color: colors.outline, marginTop: 4 }}>
            {wizard.selectedObligationIds.size} {L.obligations[lang]} · {wizard.selectedMode}
          </Text>
          <Text variant="headlineSmall" style={[s.amount, { color: colors.primary }]}>
            {formatXAF(wizard.selectedRemaining)}
          </Text>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginTop: 4 }}>
            {L.collector[lang]}
          </Text>
        </View>
      )}

      {showPicker && installments && (
        <View style={{ gap: 8 }}>
          <Text variant="titleSmall" style={s.bold}>{L.schedule[lang]}</Text>
          <RadioButton.Group
            onValueChange={(v) => wizard.setPaymentSchedule(v as PaymentSchedule)}
            value={wizard.paymentSchedule}
          >
            <RadioButton.Item label={L.full[lang]} value="full" style={s.radioItem} />
            <RadioButton.Item label={L.plan[lang]} value="installments" style={s.radioItem} />
          </RadioButton.Group>
          {wizard.paymentSchedule === 'installments' && (
            <View style={{ gap: 8 }}>
              <Text variant="bodySmall">{L.count[lang]}</Text>
              <View style={s.chips} accessibilityRole="radiogroup">
                {installments.allowed_counts.map((n) => (
                  <Chip
                    key={n}
                    selected={wizard.installmentsCount === n}
                    onPress={() => wizard.setInstallmentsCount(n)}
                    accessibilityRole="radio"
                    accessibilityState={{ checked: wizard.installmentsCount === n }}
                    style={s.chip}
                  >
                    {String(n)}
                  </Chip>
                ))}
              </View>
              {schedule.map((i) => (
                <View key={i.seq} style={s.row}>
                  <Text variant="bodySmall">#{i.seq} · {formatDay(i.due_date)}</Text>
                  <Text variant="bodySmall" style={s.bold}>{formatXAF(i.amount)}</Text>
                </View>
              ))}
              <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                {L.firstNow[lang]}{!coversAll ? ` ${L.approx[lang]}` : ''}
              </Text>
            </View>
          )}
        </View>
      )}
      {!plan && wizard.paymentOptionsUnavailable && (
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{L.unavailable[lang]}</Text>
      )}

      <Text variant="titleSmall" style={s.bold}>{L.method[lang]}</Text>
      <RadioButton.Group
        onValueChange={(v) => wizard.setPaymentMethod(v as PaymentMethod)}
        value={wizard.paymentMethod || ''}
      >
        {electronic.map((m) => (
          <RadioButton.Item key={m.code} label={methodLabel(m, lang)} value={m.code} style={s.radioItem} />
        ))}
        <RadioButton.Item label={L.cash[lang]} value={COUNTER_METHOD} style={s.radioItem} />
      </RadioButton.Group>

      {chooseWallet && routed?.providers && (
        <WalletChooser
          providers={routed.providers}
          value={wizard.providerCode}
          onChange={wizard.setProviderCode}
          showRequiredHint
        />
      )}

      {needsPhone && (
        <View>
          <TextInput
            label={L.phone[lang]}
            value={wizard.phoneNumber}
            onChangeText={wizard.setPhoneNumber}
            mode="outlined"
            keyboardType="phone-pad"
            autoComplete="tel"
            placeholder="+240 222 XXX XXX"
            maxLength={GQ_PHONE_INPUT_MAX_LENGTH}
            error={phoneError}
            left={<TextInput.Icon icon="phone" />}
            accessibilityLabel={L.phone[lang]}
          />
          <HelperText type="error" visible={phoneError}>{L.phoneInvalid[lang]}</HelperText>
        </View>
      )}

      <View style={s.row}>
        <Text variant="titleSmall">{L.toPay[lang]}</Text>
        <Text variant="titleMedium" style={[s.bold, { color: colors.primary }]}>{formatXAF(amountNow)}</Text>
      </View>

      {wizard.error && (
        <Text variant="bodySmall" style={{ color: colors.error }} accessibilityRole="alert">{wizard.error}</Text>
      )}
    </View>
  );
}

const s = StyleSheet.create({
  root: { flex: 1, padding: 16, gap: 14 },
  center: { flex: 1, justifyContent: 'center', alignItems: 'center', gap: 12 },
  card: { padding: 16, borderRadius: 12 },
  amount: { fontWeight: '800', marginTop: 8 },
  bold: { fontWeight: '600' },
  radioItem: { minHeight: 48, paddingVertical: 4 },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  chip: { minHeight: 44, justifyContent: 'center' },
  row: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
});
