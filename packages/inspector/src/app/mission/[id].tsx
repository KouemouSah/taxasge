/**
 * Mission itinerary (phase M7) — the agent's ordered companies of the day.
 *
 * Planned by the supervisor's weekly plan (risk, coverage, neighbourhood).
 * Tap a company: open its inspection, or create one pre-filled with the
 * licence and the mission. Works offline from the last fetched copy.
 */

import React, { useMemo } from 'react';
import { FlatList, Pressable, StyleSheet, View } from 'react-native';
import { Button, Chip, ProgressBar, Text } from 'react-native-paper';
import { router, useLocalSearchParams } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import MaterialCommunityIcons from '@expo/vector-icons/MaterialCommunityIcons';

import { useAppTheme } from '@core/theme';
import { useNetwork } from '@core/hooks/use-network';
import { apiErrorMessage } from '@core/api/errors';
import { LoadingScreen } from '@components/ui/loading-screen';
import { useMissionTargets } from '@modules/inspections/services/inspections-hooks';
import {
  itineraryProgress,
  nextTarget,
  orderTargets,
  targetRoute,
} from '@modules/inspections/services/itinerary-utils';
import type { MissionTarget } from '@modules/inspections/types/inspection.types';

const STATUS_ICON: Record<string, keyof typeof MaterialCommunityIcons.glyphMap> = {
  planned: 'map-marker-outline',
  visited: 'check-circle',
  missed: 'alert-circle-outline',
  replanned: 'calendar-arrow-right',
};

export default function MissionItineraryScreen() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const insets = useSafeAreaInsets();
  const { id } = useLocalSearchParams<{ id: string }>();
  const { isConnected } = useNetwork();
  const query = useMissionTargets(id);

  const items = useMemo(() => orderTargets(query.data?.items ?? []), [query.data]);
  const next = nextTarget(items);
  const riskColor = (level: MissionTarget['risk_level']) =>
    level === 'high' ? colors.error : level === 'medium' ? colors.tertiary : colors.onSurfaceVariant;

  if (query.isLoading && !query.data) return <LoadingScreen />;

  const renderItem = ({ item }: { item: MissionTarget }) => {
    const done = item.status !== 'planned';
    return (
      <Pressable
        onPress={() => router.push(targetRoute(item, id) as never)}
        accessibilityRole="button"
        accessibilityLabel={`${item.planned_order}. ${item.company_name}`}
        style={[
          styles.row,
          { backgroundColor: colors.surface, opacity: done && !item.inspection_id ? 0.6 : 1 },
          next?.id === item.id && { borderColor: colors.primary, borderWidth: 2 },
        ]}
      >
        <Text variant="titleMedium" style={[styles.order, { color: colors.primary }]}>
          {item.planned_order}
        </Text>
        <View style={{ flex: 1 }}>
          <Text variant="titleSmall" style={{ color: colors.onSurface }} numberOfLines={1}>
            {item.company_name}
          </Text>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }} numberOfLines={1}>
            {[item.address, item.zone_code, item.city_name].filter(Boolean).join(' · ') || '-'}
          </Text>
          <View style={styles.chips}>
            <Chip compact textStyle={{ fontSize: 11, color: riskColor(item.risk_level) }}>
              {t(`itinerary.risk.${item.risk_level}`)} · {Math.round(item.risk_score)}
            </Chip>
            {item.carried_over ? (
              <Chip compact textStyle={{ fontSize: 11 }}>{t('itinerary.carried')}</Chip>
            ) : null}
            {item.risk_reasons.slice(0, 2).map((r) => (
              <Chip key={r.code} compact textStyle={{ fontSize: 11 }}>
                {t(`itinerary.reason.${r.code}`, { defaultValue: r.code })}
              </Chip>
            ))}
          </View>
        </View>
        <MaterialCommunityIcons
          name={STATUS_ICON[item.status] ?? 'map-marker-outline'}
          size={22}
          color={item.status === 'visited' ? colors.primary : colors.onSurfaceVariant}
          accessibilityLabel={t(`itinerary.status.${item.status}`)}
        />
      </Pressable>
    );
  };

  return (
    <View style={[styles.container, { backgroundColor: colors.background }]}>
      <View style={[styles.header, { paddingTop: insets.top + 8 }]}>
        <Button icon="arrow-left" onPress={() => router.back()} textColor={colors.primary}>
          {t('itinerary.back')}
        </Button>
        <Text variant="titleMedium" style={{ color: colors.onBackground, fontWeight: '700' }}>
          {t('itinerary.title')}
        </Text>
        <View style={{ width: 80 }} />
      </View>

      <View style={styles.summary}>
        <Text variant="bodyMedium" style={{ color: colors.onSurface }}>
          {t('itinerary.progress', { done: query.data?.visited ?? 0, total: query.data?.total ?? 0 })}
        </Text>
        <ProgressBar progress={itineraryProgress(items)} color={colors.primary} style={styles.progress} />
        {isConnected === false ? (
          <Text variant="labelSmall" style={{ color: colors.tertiary }}>
            {t('itinerary.offline')}
          </Text>
        ) : null}
        {query.error && !query.data ? (
          <Text variant="bodySmall" style={{ color: colors.error }}>
            {apiErrorMessage(query.error, t)}
          </Text>
        ) : null}
      </View>

      <FlatList
        data={items}
        keyExtractor={(i) => i.id}
        renderItem={renderItem}
        contentContainerStyle={{ paddingHorizontal: 16, paddingBottom: insets.bottom + 16 }}
        refreshing={query.isFetching}
        onRefresh={() => query.refetch()}
        ListEmptyComponent={
          <Text variant="bodyMedium" style={{ color: colors.onSurfaceVariant, textAlign: 'center', marginTop: 32 }}>
            {t('itinerary.empty')}
          </Text>
        }
      />
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 8,
    paddingBottom: 8,
  },
  summary: { paddingHorizontal: 16, paddingBottom: 8 },
  progress: { height: 6, borderRadius: 3, marginVertical: 6 },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    padding: 12,
    borderRadius: 8,
    marginBottom: 8,
    minHeight: 64,
  },
  order: { width: 32, fontWeight: '700' },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 4, marginTop: 4 },
});
