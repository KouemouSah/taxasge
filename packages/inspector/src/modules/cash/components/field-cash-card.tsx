/**
 * FieldCashCard — the inspector's field cash on the home screen (phase E):
 * cash held today, what is still to hand over, block banner, and a shortcut
 * to the remittance screen.
 */

import React from 'react';
import { StyleSheet, View } from 'react-native';
import { Button, Text } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';
import MaterialCommunityIcons from '@expo/vector-icons/MaterialCommunityIcons';

import { useAppTheme } from '@core/theme';
import { formatCurrency } from '@core/utils/format';
import { useFieldCash } from '../services/cash-hooks';

export function FieldCashCard() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const { data, isError } = useFieldCash();
  if (isError || !data) return null;

  const field = data.sessions.filter((s) => s.kind === 'field');
  if (field.length === 0 && !data.blocks.field.blocked) return null;
  const held = (s: (typeof field)[number]) => (s.opening_float || 0) + (s.expected_cash || 0);
  const today = data.open.field ? held(data.open.field) : 0;
  const toRemit = field.filter((s) => s.status === 'open' || s.status === 'closed').reduce((a, s) => a + held(s), 0);
  const block = data.blocks.field;

  return (
    <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.outlineVariant }]}>
      <View style={styles.header}>
        <MaterialCommunityIcons name="cash-register" size={20} color={colors.primary} />
        <Text variant="titleSmall" style={{ color: colors.onSurface, marginLeft: 8 }}>{t('cash.title')}</Text>
      </View>
      {block.blocked && (
        <View style={[styles.banner, { backgroundColor: colors.errorContainer }]} accessibilityRole="alert">
          <Text variant="bodySmall" style={{ color: colors.onErrorContainer, fontWeight: '700' }}>
            {t(block.reason === 'CASH_BLOCKED_CEILING' ? 'cash.blockedCeiling' : 'cash.blockedUnremitted', {
              hours: block.max_hours,
            })}
          </Text>
          <Text variant="bodySmall" style={{ color: colors.onErrorContainer }}>{t('cash.contactSupervisor')}</Text>
        </View>
      )}
      <View style={styles.figures}>
        <View>
          <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.today')}</Text>
          <Text variant="titleMedium" style={{ color: colors.onSurface }}>{formatCurrency(today)}</Text>
        </View>
        <View>
          <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.toRemit')}</Text>
          <Text variant="titleMedium" style={{ color: toRemit > 0 ? colors.error : colors.onSurface }}>
            {formatCurrency(toRemit)}
          </Text>
        </View>
      </View>
      <Button mode="contained-tonal" icon="hand-coin" onPress={() => router.push('/cash/remit' as never)}>
        {t('cash.remitAction')}
      </Button>
    </View>
  );
}

const styles = StyleSheet.create({
  card: { marginHorizontal: 16, marginVertical: 8, padding: 12, borderRadius: 12, borderWidth: 1, gap: 8 },
  header: { flexDirection: 'row', alignItems: 'center' },
  banner: { padding: 8, borderRadius: 8, gap: 2 },
  figures: { flexDirection: 'row', justifyContent: 'space-between' },
});
