/**
 * WalletChooser — the payer picks the mobile wallet serving a method when the
 * backend offers several (`requires_provider_choice`, phase F6b).
 *
 * The list comes from the backend (`providers` of the method), never from the
 * app. Each option says how the payment completes (approve on the phone vs.
 * pay from the wallet) so the payer knows what to expect before paying.
 */
import { StyleSheet, View } from 'react-native';
import { HelperText, RadioButton, Text } from 'react-native-paper';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import type { PaymentProviderOption } from '../types/payments.types';

interface Props {
  providers: PaymentProviderOption[];
  value: string | null;
  onChange: (providerCode: string) => void;
  disabled?: boolean;
  /** Shown under the list (e.g. "choose a wallet" after a submit attempt). */
  showRequiredHint?: boolean;
}

export function WalletChooser({ providers, value, onChange, disabled, showRequiredHint }: Props) {
  const { t } = useTranslation();
  const { colors, spacing } = useAppTheme();

  return (
    <View style={{ marginTop: spacing.sm }} accessibilityRole="radiogroup" accessibilityLabel={t('payments.provider.title')}>
      <Text variant="titleSmall" style={[styles.title, { color: colors.onSurface }]}>
        {t('payments.provider.title')}
      </Text>
      <RadioButton.Group onValueChange={onChange} value={value ?? ''}>
        {providers.map((p) => {
          const hint = p.flow === 'push_request'
            ? t('payments.provider.flowPush')
            : p.flow === 'payer_initiated'
              ? t('payments.provider.flowPayer')
              : t('payments.provider.flowRedirect');
          return (
            <RadioButton.Item
              key={p.code}
              value={p.code}
              label={`${p.name}\n${hint}`}
              labelVariant="bodyMedium"
              labelStyle={{ color: colors.onSurface }}
              position="trailing"
              disabled={disabled}
              style={styles.item}
              accessibilityLabel={t('payments.provider.a11yOption', { name: p.name, hint })}
            />
          );
        })}
      </RadioButton.Group>
      {showRequiredHint && !value ? (
        <HelperText type="info" visible>
          {t('payments.provider.required')}
        </HelperText>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  title: { fontWeight: '600' },
  item: { minHeight: 48, paddingVertical: 4 },
});
