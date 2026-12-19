/**
 * BilletageForm — pieces per XAF denomination (notes and coins apart, 500
 * exists as both) with the live total against the expected amount.
 * Field drawers never hold checks (decision E-4), so there is no check input.
 */

import React from 'react';
import { StyleSheet, View } from 'react-native';
import { Text, TextInput } from 'react-native-paper';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import { formatCurrency } from '@core/utils/format';
import {
  billetageTotal,
  parsePieces,
  setPieces,
  variance,
  type Billetage,
  type CashDenominations,
} from '../services/cash-utils';

interface Props {
  denominations: CashDenominations;
  value: Billetage;
  onChange: (next: Billetage) => void;
  expected: number;
  disabled?: boolean;
}

export function BilletageForm({ denominations, value, onChange, expected, disabled }: Props) {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const total = billetageTotal(value);
  const gap = variance(total, expected);

  const column = (kind: 'notes' | 'coins', list: number[]) => (
    <View style={styles.column}>
      <Text variant="labelMedium" style={{ color: colors.onSurfaceVariant }}>
        {t(`cash.${kind}`)}
      </Text>
      {list.map((d) => {
        const pieces = value[kind][String(d)] ?? 0;
        return (
          <View key={d} style={styles.row}>
            <Text variant="bodySmall" style={[styles.denom, { color: colors.onSurface }]}>
              {formatCurrency(d)}
            </Text>
            <TextInput
              dense
              mode="outlined"
              keyboardType="number-pad"
              value={pieces ? String(pieces) : ''}
              placeholder="0"
              disabled={disabled}
              accessibilityLabel={t('cash.piecesOf', { amount: formatCurrency(d) })}
              onChangeText={(txt) => onChange(setPieces(value, kind, d, parsePieces(txt)))}
              style={styles.input}
            />
          </View>
        );
      })}
    </View>
  );

  return (
    <View style={styles.container}>
      <View style={styles.columns}>
        {column('notes', denominations.notes)}
        {column('coins', denominations.coins)}
      </View>
      <View style={[styles.summary, { backgroundColor: colors.surfaceVariant }]} accessibilityLiveRegion="polite">
        <View>
          <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.total')}</Text>
          <Text variant="titleSmall" style={{ color: colors.onSurface }}>{formatCurrency(total)}</Text>
        </View>
        <View>
          <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.expected')}</Text>
          <Text variant="titleSmall" style={{ color: colors.onSurface }}>{formatCurrency(expected)}</Text>
        </View>
        <View>
          <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.gap')}</Text>
          <Text variant="titleSmall" style={{ color: gap.state === 'exact' ? colors.primary : colors.error }}>
            {gap.amount > 0 ? '+' : ''}
            {formatCurrency(gap.amount)}
          </Text>
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { gap: 8 },
  columns: { flexDirection: 'row', gap: 12 },
  column: { flex: 1, gap: 4 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  denom: { width: 84 },
  input: { flex: 1, minHeight: 44 },
  summary: { flexDirection: 'row', justifyContent: 'space-between', padding: 12, borderRadius: 8 },
});
