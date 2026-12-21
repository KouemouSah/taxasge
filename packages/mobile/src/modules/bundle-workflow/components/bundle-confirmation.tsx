import { useState } from 'react';
import { View, StyleSheet } from 'react-native';
import { Text, Button } from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useRouter } from 'expo-router';
import { useAppTheme } from '@core/theme';
import { downloadPaymentSlip } from '@modules/companies/services/company-pdf';
import { PaymentAwaitingPanel } from '@modules/payments/components/payment-awaiting-panel';
import { nextStepAfterInitiation } from '@modules/payments/utils/payment-flow';
import type { useBundleWizard } from '../services/bundle-hooks';
import { formatXAF, toLang } from '../utils/payment';

type Wizard = ReturnType<typeof useBundleWizard>;

const L = {
  title: { es: 'Pago registrado', fr: 'Paiement enregistré', en: 'Payment registered' },
  reference: { es: 'Referencia', fr: 'Référence', en: 'Reference' },
  amount: { es: 'Monto', fr: 'Montant', en: 'Amount' },
  tranche: { es: 'Cuota', fr: 'Échéance', en: 'Tranche' },
  obligations: { es: 'Obligaciones', fr: 'Obligations', en: 'Obligations' },
  collector: { es: 'Cobrado por', fr: 'Encaissé par', en: 'Collected by' },
  allocation: { es: 'Reparto por entidad', fr: 'Répartition par entité', en: 'Allocation per entity' },
  slip: { es: 'Comprobante con QR (PDF)', fr: 'Justificatif avec QR (PDF)', en: 'QR slip (PDF)' },
  slipError: {
    es: 'No se pudo descargar el comprobante.',
    fr: 'Impossible de télécharger le justificatif.',
    en: 'Could not download the slip.',
  },
  next: { es: 'Próximos pasos', fr: 'Prochaines étapes', en: 'Next steps' },
  cash1: {
    es: '1. Presente el comprobante con QR en la ventanilla del Tesoro.',
    fr: '1. Présentez le justificatif avec QR au guichet du Trésor.',
    en: '1. Present the QR slip at the Treasury counter.',
  },
  online1: {
    es: '1. El pago se confirma automáticamente con la respuesta del operador.',
    fr: "1. Le paiement est confirmé automatiquement à la réponse de l'opérateur.",
    en: '1. The payment is confirmed automatically once the operator answers.',
  },
  step2: {
    es: '2. Recibo único; el importe se reparte entre las entidades.',
    fr: '2. Reçu unique ; le montant est réparti entre les entités.',
    en: '2. Single receipt; the amount is allocated to each entity.',
  },
  tranche3: {
    es: '3. Pague las cuotas siguientes desde la ficha de la empresa.',
    fr: '3. Payez les échéances suivantes depuis la fiche entreprise.',
    en: '3. Pay the next tranches from the company page.',
  },
  attest: {
    es: 'Pagado todo: atestación de pago; la licencia se emite tras el trámite de cada ministerio.',
    fr: 'Tout payé : attestation de paiement ; la licence est délivrée après traitement par chaque ministère.',
    en: 'Fully paid: payment attestation; the licence is issued once each ministry has processed it.',
  },
  viewCompany: { es: 'Ver mi empresa', fr: 'Voir mon entreprise', en: 'View my company' },
  requests: { es: 'Ver mis solicitudes', fr: 'Voir mes demandes', en: 'View my requests' },
  home: { es: 'Volver al inicio', fr: "Retour à l'accueil", en: 'Back to home' },
} as const;

export function BundleConfirmationStep({ wizard, lang: rawLang }: { wizard: Wizard; lang: string }) {
  const { colors } = useAppTheme();
  const router = useRouter();
  const lang = toLang(rawLang);
  const [slipBusy, setSlipBusy] = useState(false);
  const [slipFailed, setSlipFailed] = useState(false);
  const result = wizard.paymentResult;

  if (!result) return null;

  const message = lang === 'fr' ? result.message_fr : lang === 'en' ? result.message_en : result.message_es;
  const manual = !!result.slip_url;
  const isTranche = !!result.installment_seq;
  const companyId = wizard.selectedCompany?.id;
  // F6b — mobile money without checkout page: approve on the phone or pay
  // with the merchant code, then this step waits for the verdict.
  const next = nextStepAfterInitiation(result);
  const awaiting = next.kind === 'await' && !!result.service_request_id ? next : null;

  const onSlip = async () => {
    setSlipBusy(true);
    setSlipFailed(false);
    try {
      await downloadPaymentSlip(result.payment_id, result.payment_reference);
    } catch {
      setSlipFailed(true);
    } finally {
      setSlipBusy(false);
    }
  };

  return (
    <View style={s.root}>
      {awaiting ? (
        <PaymentAwaitingPanel
          serviceRequestId={result.service_request_id}
          flow={awaiting.flow}
          expiresAt={awaiting.expiresAt}
          initialInstructions={awaiting.instructions}
          phoneMasked={awaiting.instructions?.payer_phone_masked}
          onRetry={() => { void wizard.retryPayment(); }}
        />
      ) : (
        <View style={s.header}>
          <MaterialCommunityIcons name="check-circle" size={40} color={colors.primary} />
          <View style={{ flex: 1 }}>
            <Text variant="titleLarge" style={s.bold}>{L.title[lang]}</Text>
            {message ? <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{message}</Text> : null}
          </View>
        </View>
      )}

      <View style={[s.card, { backgroundColor: colors.surface, borderColor: colors.outlineVariant }]}>
        <Row label={L.reference[lang]} value={result.payment_reference} mono />
        <Row label={L.amount[lang]} value={formatXAF(result.total_amount)} strong />
        {isTranche
          ? <Row label={L.tranche[lang]} value={`${result.installment_seq}${wizard.activePlan ? `/${wizard.activePlan.installments_count}` : ''}`} />
          : <Row label={L.obligations[lang]} value={String(result.obligations_count)} />}
        {result.collector_entity_code ? <Row label={L.collector[lang]} value={result.collector_entity_code} /> : null}
        {result.beneficiaries?.length ? (
          <View style={{ gap: 4 }}>
            <Text variant="labelSmall" style={{ color: colors.outline }}>{L.allocation[lang]}</Text>
            {result.beneficiaries.map((b) => (
              <Row key={b.entity_code} label={`${b.entity_code} (${b.count})`} value={formatXAF(b.subtotal)} />
            ))}
          </View>
        ) : null}
        {manual && (
          <>
            <Button mode="contained" icon="qrcode" onPress={onSlip} loading={slipBusy} disabled={slipBusy}>
              {L.slip[lang]}
            </Button>
            {slipFailed && (
              <Text variant="bodySmall" style={{ color: colors.error }} accessibilityRole="alert">
                {L.slipError[lang]}
              </Text>
            )}
          </>
        )}
      </View>

      <View style={{ gap: 4 }}>
        <Text variant="titleSmall" style={s.bold}>{L.next[lang]}</Text>
        {[manual ? L.cash1[lang] : L.online1[lang], L.step2[lang], ...(isTranche ? [L.tranche3[lang]] : []), L.attest[lang]]
          .map((step) => (
            <Text key={step} variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{step}</Text>
          ))}
      </View>

      <View style={{ gap: 6 }}>
        {companyId ? (
          <Button mode="outlined" onPress={() => router.push(`/companies/${companyId}` as never)}>
            {L.viewCompany[lang]}
          </Button>
        ) : null}
        <Button mode="text" onPress={() => router.push('/(tabs)/requests' as never)}>{L.requests[lang]}</Button>
        <Button mode="text" onPress={() => router.push('/(tabs)' as never)}>{L.home[lang]}</Button>
      </View>
    </View>
  );
}

function Row({ label, value, mono, strong }: { label: string; value: string; mono?: boolean; strong?: boolean }) {
  const { colors } = useAppTheme();
  return (
    <View style={s.row}>
      <Text variant="labelMedium" style={{ color: colors.outline }}>{label}</Text>
      <Text
        variant="bodyMedium"
        style={[mono && s.mono, strong && { fontWeight: '700', color: colors.primary }]}
      >
        {value}
      </Text>
    </View>
  );
}

const s = StyleSheet.create({
  root: { flex: 1, padding: 16, gap: 14 },
  header: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  card: { padding: 14, borderRadius: 12, borderWidth: 1, gap: 8 },
  row: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', gap: 8 },
  bold: { fontWeight: '700' },
  mono: { fontWeight: '700', fontFamily: 'monospace' },
});
