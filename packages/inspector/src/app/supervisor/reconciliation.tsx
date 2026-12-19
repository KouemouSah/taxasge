/**
 * Field cash remittances (phase E) — the supervisor counts the drawers that
 * inspectors hand over. Scan the inspector's QR (or pick a drawer in the
 * queue), count the notes and coins, then book it. A discrepancy is either
 * recounted or accepted with a justification by a second person (4-eyes,
 * enforced by the API: CASH_SELF_COUNT, CASH_RESOLVER_IS_COUNTER).
 *
 * Replaces the per-payment validation (410 CASH_FIELD_RECONCILE_MOVED);
 * the route name is kept so dashboard alerts keep working.
 */

import React, { useEffect, useRef, useState } from 'react';
import { FlatList, Modal, RefreshControl, ScrollView, StyleSheet, View } from 'react-native';
import { Button, Divider, Snackbar, Text, TextInput } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { useAppTheme } from '@core/theme';
import { apiErrorMessage } from '@core/api/errors';
import { generateIdempotencyKey } from '@core/api/idempotency';
import { formatCurrency, formatDate } from '@core/utils/format';
import { EmptyState } from '@components/ui/empty-state';
import { LoadingScreen } from '@components/ui/loading-screen';
import { QRScanner } from '@modules/scanner/components/qr-scanner';
import { BilletageForm } from '@modules/cash/components/billetage-form';
import {
  useCashQueue,
  useCashSession,
  useCountRemittance,
  useFieldCash,
  useLookupRemittance,
  useResolveRemittance,
} from '@modules/cash/services/cash-hooks';
import type { CashQueueItem } from '@modules/cash/services/cash-api';
import { emptyBilletage, parseCashQr, parseDenominations, type Billetage } from '@modules/cash/services/cash-utils';

const MIN_REASON = 10;
const DEFAULT_DENOMINATIONS = { notes: [10000, 5000, 2000, 1000, 500], coins: [500, 100, 50, 25, 10, 5, 2, 1] };

export default function FieldRemittancesScreen() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const insets = useSafeAreaInsets();
  const queue = useCashQueue();
  // Supervisors who also collect get the configured denominations here;
  // others fall back to the platform default (same as the backend default).
  const own = useFieldCash();
  const lookup = useLookupRemittance();
  const count = useCountRemittance();
  const resolve = useResolveRemittance();
  const [scanning, setScanning] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const detail = useCashSession(selectedId);
  const [billetage, setBilletage] = useState<Billetage>(emptyBilletage);
  const [justification, setJustification] = useState('');
  const [error, setError] = useState('');
  const [snack, setSnack] = useState('');
  const countKey = useRef(generateIdempotencyKey());

  const parsed = parseDenominations(own.data?.denominations);
  const denominations = parsed.notes.length || parsed.coins.length ? parsed : DEFAULT_DENOMINATIONS;

  useEffect(() => {
    setBilletage(emptyBilletage());
    setJustification('');
    setError('');
    countKey.current = generateIdempotencyKey();
  }, [selectedId]);

  const onScan = (raw: string) => {
    setScanning(false);
    const payload = parseCashQr(raw);
    if (!payload) {
      setError(t('cash.qrInvalid'));
      return;
    }
    lookup.mutate(payload, {
      onSuccess: (s) => setSelectedId(s.id),
      onError: (e) => setError(apiErrorMessage(e, t)),
    });
  };

  const announce = (booked: boolean) => setSnack(t(booked ? 'cash.booked' : 'cash.discrepancyFound'));

  if (queue.isLoading) return <LoadingScreen />;
  const d = detail.data;

  return (
    <View style={[styles.container, { backgroundColor: colors.background, paddingTop: insets.top + 4 }]}>
      <View style={styles.headerRow}>
        <Button
          icon="arrow-left"
          compact
          textColor={colors.primary}
          onPress={() => (selectedId ? setSelectedId(null) : router.back())}
        >
          {t('inspection.back')}
        </Button>
        <Text variant="titleMedium" style={{ color: colors.onBackground, fontWeight: '700' }}>
          {t('cash.remittances')}
        </Text>
        <Button icon="qrcode-scan" compact onPress={() => setScanning(true)} accessibilityLabel={t('cash.scan')}>
          {t('cash.scan')}
        </Button>
      </View>

      {error ? (
        <Text variant="bodySmall" style={[styles.error, { color: colors.error }]} accessibilityRole="alert">
          {error}
        </Text>
      ) : null}

      {!selectedId ? (
        <FlatList
          data={queue.data?.items ?? []}
          keyExtractor={(i) => i.id}
          ItemSeparatorComponent={() => <Divider style={{ marginLeft: 16 }} />}
          refreshControl={<RefreshControl refreshing={queue.isRefetching} onRefresh={queue.refetch} colors={[colors.primary]} />}
          renderItem={({ item }: { item: CashQueueItem }) => (
            <View style={styles.item}>
              <View style={{ flex: 1 }}>
                <Text variant="bodyMedium" style={{ color: colors.onSurface, fontWeight: '600' }} numberOfLines={1}>
                  {item.agent_name ?? '—'}
                </Text>
                <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                  {item.session_number} · {t(`cash.status.${item.status}`)}
                  {item.remitted_at ? ` · ${formatDate(item.remitted_at)}` : ''}
                </Text>
              </View>
              <Text variant="titleSmall" style={{ color: colors.primary, marginRight: 8 }}>
                {formatCurrency(item.expected_total)}
              </Text>
              <Button mode="contained-tonal" compact onPress={() => setSelectedId(item.id)}>
                {t('cash.count')}
              </Button>
            </View>
          )}
          ListEmptyComponent={
            <EmptyState icon="check-circle-outline" title={t('common.noData')} description={t('cash.queueEmpty')} />
          }
          contentContainerStyle={(queue.data?.items ?? []).length === 0 ? styles.emptyContainer : styles.listContent}
        />
      ) : detail.isLoading || !d ? (
        <LoadingScreen />
      ) : (
        <ScrollView contentContainerStyle={styles.content}>
          <Text variant="titleSmall" style={{ color: colors.onSurface }}>
            {d.agent_name ?? '—'} · {d.session_number}
          </Text>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
            {t(`cash.status.${d.status}`)} · {t('cash.declared')}:{' '}
            {d.declared_cash === null ? '—' : formatCurrency(d.declared_cash)}
          </Text>

          {(d.status === 'remitted' || d.status === 'discrepancy') && (
            <>
              <BilletageForm
                denominations={denominations}
                value={billetage}
                onChange={setBilletage}
                expected={d.expected_cash_total}
                disabled={count.isPending}
              />
              <TextInput
                mode="outlined"
                multiline
                label={t(d.status === 'discrepancy' ? 'cash.justification' : 'cash.note')}
                value={justification}
                onChangeText={setJustification}
                maxLength={2000}
              />
              <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>{t('cash.segregation')}</Text>
              <Button
                mode="contained"
                icon="calculator"
                loading={count.isPending}
                disabled={count.isPending}
                onPress={() =>
                  count.mutate(
                    { sessionId: d.id, billetage, justification, key: countKey.current },
                    {
                      onSuccess: (r) => {
                        announce(r.booked);
                        if (r.booked) setSelectedId(null);
                      },
                      onError: (e) => setError(apiErrorMessage(e, t)),
                      onSettled: () => {
                        countKey.current = generateIdempotencyKey();
                      },
                    },
                  )
                }
              >
                {t(d.status === 'discrepancy' ? 'cash.recount' : 'cash.count')}
              </Button>
            </>
          )}

          {d.status === 'discrepancy' && (
            <Button
              mode="outlined"
              textColor={colors.error}
              icon="check-decagram"
              loading={resolve.isPending}
              disabled={resolve.isPending || justification.trim().length < MIN_REASON}
              onPress={() =>
                resolve.mutate(
                  { sessionId: d.id, justification: justification.trim() },
                  {
                    onSuccess: (r) => {
                      announce(r.booked);
                      setSelectedId(null);
                    },
                    onError: (e) => setError(apiErrorMessage(e, t)),
                  },
                )
              }
            >
              {t('cash.resolve')}
            </Button>
          )}

          {d.counts.map((c) => (
            <Text key={`${c.role}-${c.count_no}`} variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
              {t(c.role === 'declared' ? 'cash.declaredLine' : 'cash.countLine', { n: c.count_no })} ·{' '}
              {formatCurrency(c.cash_total)}
              {c.variance ? ` (${formatCurrency(c.variance)})` : ''}
              {c.counted_by_name ? ` · ${c.counted_by_name}` : ''}
            </Text>
          ))}
        </ScrollView>
      )}

      <Modal visible={scanning} animationType="slide" onRequestClose={() => setScanning(false)}>
        <QRScanner onScan={onScan} onClose={() => setScanning(false)} />
      </Modal>

      <Snackbar visible={!!snack} onDismiss={() => setSnack('')} duration={3000}>
        {snack}
      </Snackbar>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  headerRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingHorizontal: 8 },
  error: { paddingHorizontal: 16, paddingVertical: 4 },
  listContent: { paddingBottom: 32 },
  emptyContainer: { flexGrow: 1 },
  item: { flexDirection: 'row', alignItems: 'center', paddingVertical: 12, paddingHorizontal: 16 },
  content: { padding: 16, gap: 12, paddingBottom: 32 },
});
