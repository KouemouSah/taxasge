/**
 * Field cash remittance (phase E) — the inspector closes the day's drawer,
 * counts the notes and coins and hands them to the supervisor, who scans
 * the QR shown here to load the drawer and count it.
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Image, ScrollView, StyleSheet, View } from 'react-native';
import { Button, Chip, Text } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { useAppTheme } from '@core/theme';
import { apiErrorMessage } from '@core/api/errors';
import { generateIdempotencyKey } from '@core/api/idempotency';
import { formatCurrency, formatDate } from '@core/utils/format';
import { LoadingScreen } from '@components/ui/loading-screen';
import { EmptyState } from '@components/ui/empty-state';
import { BilletageForm } from '@modules/cash/components/billetage-form';
import {
  useCloseFieldCash,
  useFieldCash,
  useRemitFieldCash,
  useRemitQr,
} from '@modules/cash/services/cash-hooks';
import { emptyBilletage, parseDenominations, type Billetage } from '@modules/cash/services/cash-utils';

const QR_STATUSES = new Set(['open', 'closed', 'remitted', 'discrepancy']);

export default function FieldCashRemitScreen() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const insets = useSafeAreaInsets();
  const current = useFieldCash();
  const close = useCloseFieldCash();
  const remit = useRemitFieldCash();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [billetage, setBilletage] = useState<Billetage>(emptyBilletage);
  const [error, setError] = useState('');
  const remitKey = useRef(generateIdempotencyKey());

  const sessions = useMemo(
    () => (current.data?.sessions ?? []).filter((s) => s.kind === 'field' && s.status !== 'booked'),
    [current.data],
  );
  const denominations = useMemo(() => parseDenominations(current.data?.denominations), [current.data]);
  const selected = sessions.find((s) => s.id === selectedId) ?? sessions[0] ?? null;
  const qr = useRemitQr(selected && QR_STATUSES.has(selected.status) ? selected.id : null);

  useEffect(() => {
    setBilletage(emptyBilletage());
    setError('');
    remitKey.current = generateIdempotencyKey();
  }, [selected?.id]);

  if (current.isLoading) return <LoadingScreen />;

  const expected = selected ? (selected.opening_float || 0) + (selected.expected_cash || 0) : 0;

  return (
    <View style={[styles.container, { backgroundColor: colors.background, paddingTop: insets.top + 4 }]}>
      <View style={styles.headerRow}>
        <Button icon="arrow-left" onPress={() => router.back()} textColor={colors.primary} compact>
          {t('inspection.back')}
        </Button>
        <Text variant="titleMedium" style={{ color: colors.onBackground, fontWeight: '700' }}>{t('cash.title')}</Text>
        <View style={{ width: 60 }} />
      </View>

      {sessions.length === 0 ? (
        <EmptyState icon="check-circle-outline" title={t('cash.nothingToRemit')} description={t('cash.nothingToRemitHint')} />
      ) : (
        <ScrollView contentContainerStyle={styles.content}>
          {sessions.length > 1 && (
            <View style={styles.chips}>
              {sessions.map((s) => (
                <Chip key={s.id} selected={s.id === selected?.id} onPress={() => setSelectedId(s.id)}>
                  {formatDate(s.business_date)}
                </Chip>
              ))}
            </View>
          )}

          {selected && (
            <>
              <Text variant="titleSmall" style={{ color: colors.onSurface }}>
                {selected.session_number} · {t(`cash.status.${selected.status}`)}
              </Text>
              <Text variant="bodyMedium" style={{ color: colors.onSurfaceVariant }}>
                {t('cash.held', { amount: formatCurrency(expected), count: selected.payments_count })}
              </Text>

              {error ? <Text variant="bodySmall" style={{ color: colors.error }} accessibilityRole="alert">{error}</Text> : null}

              {selected.status === 'open' && (
                <Button
                  mode="outlined"
                  icon="lock-outline"
                  loading={close.isPending}
                  disabled={close.isPending}
                  onPress={() => close.mutate(undefined, { onError: (e) => setError(apiErrorMessage(e, t)) })}
                >
                  {t('cash.closeDay')}
                </Button>
              )}

              {selected.status === 'closed' && (
                <>
                  <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.countHint')}</Text>
                  <BilletageForm
                    denominations={denominations}
                    value={billetage}
                    onChange={setBilletage}
                    expected={expected}
                    disabled={remit.isPending}
                  />
                  <Button
                    mode="contained"
                    icon="hand-coin"
                    loading={remit.isPending}
                    disabled={remit.isPending}
                    onPress={() =>
                      remit.mutate(
                        { sessionId: selected.id, billetage, key: remitKey.current },
                        { onError: (e) => setError(apiErrorMessage(e, t)) },
                      )
                    }
                  >
                    {t('cash.declareRemit')}
                  </Button>
                </>
              )}

              {(selected.status === 'remitted' || selected.status === 'discrepancy') && (
                <Text variant="bodyMedium" style={{ color: colors.onSurface }}>
                  {t(selected.status === 'remitted' ? 'cash.awaitingCount' : 'cash.inDiscrepancy')}
                </Text>
              )}

              {QR_STATUSES.has(selected.status) && (
                <View style={[styles.qrBox, { backgroundColor: colors.surface, borderColor: colors.outlineVariant }]}>
                  <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, textAlign: 'center' }}>
                    {t('cash.qrHint')}
                  </Text>
                  {qr.data?.qr_png_base64 ? (
                    <Image
                      source={{ uri: `data:image/png;base64,${qr.data.qr_png_base64}` }}
                      style={styles.qr}
                      accessibilityLabel={t('cash.qrAlt')}
                    />
                  ) : qr.isError ? (
                    <Text variant="bodySmall" style={{ color: colors.error }}>{apiErrorMessage(qr.error, t)}</Text>
                  ) : null}
                </View>
              )}
            </>
          )}
        </ScrollView>
      )}
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  headerRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingHorizontal: 8 },
  content: { padding: 16, gap: 12, paddingBottom: 32 },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  qrBox: { alignItems: 'center', padding: 12, borderRadius: 12, borderWidth: 1, gap: 8 },
  qr: { width: 220, height: 220 },
});
