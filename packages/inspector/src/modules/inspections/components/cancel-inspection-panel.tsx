/**
 * CancelInspectionPanel — cancel an open inspection (M2).
 *
 * The owning agent cancels a fresh inspection without a reason; a
 * supervisor (or any cancel after a formal notice) must give one
 * (>= 10 chars, enforced server-side too). The (agent, company, day) slot
 * is freed, so the agent can start a new inspection on the same site.
 */

import React, { useCallback, useState } from 'react';
import { Alert, StyleSheet, View } from 'react-native';
import { Button, Text, TextInput } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import { useAuth } from '@core/hooks/use-auth';
import { apiErrorMessage } from '@core/api/errors';
import { useCancelInspection } from '@modules/inspections/services/inspections-hooks';
import type { InspectionDetail } from '@modules/inspections/types/inspection.types';

const MIN_REASON = 10;

interface Props {
  inspection: InspectionDetail;
}

export function CancelInspectionPanel({ inspection }: Props) {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const { user, isSupervisor } = useAuth();
  const cancelMutation = useCancelInspection(inspection.id);
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');

  const isOwner = !!user && user.id === inspection.agent_id;
  const cancellableStatus =
    inspection.status === 'in_progress' || inspection.status === 'mise_en_demeure';
  const needsReason = !isOwner || inspection.mise_en_demeure_issued;
  const allowed =
    cancellableStatus &&
    !inspection.payment_collected &&
    (isSupervisor || (isOwner && !inspection.mise_en_demeure_issued));

  const submit = useCallback(() => {
    const trimmed = reason.trim();
    if (needsReason && trimmed.length < MIN_REASON) {
      setError(t('cancelInspection.reasonRequired'));
      return;
    }
    Alert.alert(t('cancelInspection.title'), t('cancelInspection.confirm'), [
      { text: t('common.cancel'), style: 'cancel' },
      {
        text: t('common.confirm'),
        style: 'destructive',
        onPress: async () => {
          try {
            setError('');
            await cancelMutation.mutateAsync({ reason: trimmed || undefined });
            router.back();
          } catch (err) {
            setError(apiErrorMessage(err, t));
          }
        },
      },
    ]);
  }, [reason, needsReason, cancelMutation, t]);

  if (!allowed) return null;

  if (!open) {
    return (
      <View style={styles.container}>
        <Button
          mode="text"
          icon="close-circle-outline"
          textColor={colors.error}
          onPress={() => setOpen(true)}
        >
          {t('cancelInspection.action')}
        </Button>
      </View>
    );
  }

  return (
    <View style={styles.container}>
      <TextInput
        mode="outlined"
        label={
          needsReason
            ? `${t('cancelInspection.reason')} *`
            : t('cancelInspection.reason')
        }
        value={reason}
        onChangeText={setReason}
        maxLength={500}
        multiline
      />
      {error ? (
        <Text variant="bodySmall" style={{ color: colors.error, marginTop: 4 }}>
          {error}
        </Text>
      ) : null}
      <View style={styles.row}>
        <Button mode="outlined" style={styles.flex} onPress={() => setOpen(false)}>
          {t('common.cancel')}
        </Button>
        <Button
          mode="contained"
          buttonColor={colors.error}
          style={styles.flex}
          loading={cancelMutation.isPending}
          disabled={cancelMutation.isPending}
          onPress={submit}
        >
          {t('cancelInspection.action')}
        </Button>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { paddingHorizontal: 16, paddingBottom: 12 },
  row: { flexDirection: 'row', gap: 8, marginTop: 8 },
  flex: { flex: 1, borderRadius: 8 },
});
