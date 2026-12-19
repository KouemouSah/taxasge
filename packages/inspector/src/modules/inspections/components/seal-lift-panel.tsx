/**
 * SealLiftPanel — supervisor lifts an applied seal (M2).
 *
 * The backend restores the licence's pre-seal status, logs the event and
 * notifies the owner. A justification is required unless the formal notice
 * debt has been settled (the server decides and returns
 * SEAL_LIFT_REASON_REQUIRED otherwise).
 */

import React, { useCallback, useState } from 'react';
import { Alert, StyleSheet, View } from 'react-native';
import { Button, Text, TextInput } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import { apiErrorMessage } from '@core/api/errors';
import { useLiftSeal } from '@modules/inspections/services/inspections-hooks';

interface Props {
  inspectionId: string;
}

export function SealLiftPanel({ inspectionId }: Props) {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const liftMutation = useLiftSeal(inspectionId);
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');

  const submit = useCallback(() => {
    Alert.alert(t('sealLift.title'), t('sealLift.confirm'), [
      { text: t('common.cancel'), style: 'cancel' },
      {
        text: t('sealLift.action'),
        onPress: async () => {
          try {
            setError('');
            await liftMutation.mutateAsync({ reason: reason.trim() || undefined });
            router.back();
          } catch (err) {
            setError(apiErrorMessage(err, t));
          }
        },
      },
    ]);
  }, [reason, liftMutation, t]);

  return (
    <View style={styles.section}>
      <Text variant="labelLarge" style={{ color: colors.onSurfaceVariant, fontWeight: '600' }}>
        {t('sealLift.title')}
      </Text>
      <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginVertical: 6 }}>
        {t('sealLift.hint')}
      </Text>
      <TextInput
        mode="outlined"
        label={t('sealLift.reason')}
        value={reason}
        onChangeText={setReason}
        maxLength={1000}
        multiline
      />
      {error ? (
        <Text variant="bodySmall" style={{ color: colors.error, marginTop: 4 }}>
          {error}
        </Text>
      ) : null}
      <Button
        mode="contained"
        icon="lock-open-variant"
        style={styles.button}
        loading={liftMutation.isPending}
        disabled={liftMutation.isPending}
        onPress={submit}
      >
        {t('sealLift.action')}
      </Button>
    </View>
  );
}

const styles = StyleSheet.create({
  section: { paddingHorizontal: 16, paddingVertical: 12 },
  button: { marginTop: 10, borderRadius: 8 },
});
