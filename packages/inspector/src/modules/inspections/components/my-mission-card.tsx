/**
 * MyMissionCard — the agent's mission of the day on the home screen (M2).
 *
 * Shows zones, own target/progress, team progress and lets the agent start
 * (assigned → active) or finish (active → completed) their own day. Ending
 * is refused by the backend while one of their inspections is still open.
 */

import React, { useCallback, useState } from 'react';
import { Alert, StyleSheet, View } from 'react-native';
import { Button, ProgressBar, Text } from 'react-native-paper';
import { useTranslation } from 'react-i18next';
import { router } from 'expo-router';
import MaterialCommunityIcons from '@expo/vector-icons/MaterialCommunityIcons';

import { useAppTheme } from '@core/theme';
import { apiErrorMessage } from '@core/api/errors';
import {
  useMyMissions,
  useUpdateMyMissionStatus,
} from '@modules/inspections/services/inspections-hooks';
import type { MyMission } from '@modules/inspections/types/inspection.types';

/** Today's mission first (running before planned), else the next one. */
export function pickCurrentMission(items: MyMission[] | undefined): MyMission | undefined {
  if (!items?.length) return undefined;
  const today = items.filter((m) => m.usable_today);
  return (
    today.find((m) => m.status === 'in_progress') ??
    today[0] ??
    items.find((m) => m.status === 'in_progress') ??
    items[0]
  );
}

export function MyMissionCard() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const missions = useMyMissions();
  const updateStatus = useUpdateMyMissionStatus();
  const [error, setError] = useState('');

  const mission = pickCurrentMission(missions.data?.items);

  const onChange = useCallback(
    (status: 'active' | 'completed') => {
      if (!mission) return;
      const run = async () => {
        setError('');
        try {
          await updateStatus.mutateAsync({ missionId: mission.mission_id, status });
        } catch (err) {
          setError(apiErrorMessage(err, t));
        }
      };
      if (status === 'completed') {
        Alert.alert(t('mission.finish'), '', [
          { text: t('common.cancel'), style: 'cancel' },
          { text: t('common.confirm'), onPress: run },
        ]);
      } else {
        void run();
      }
    },
    [mission, updateStatus, t],
  );

  if (missions.isLoading) return null;
  if (!mission) {
    return (
      <View style={[styles.card, { backgroundColor: colors.surface }]}>
        <MaterialCommunityIcons name="map-marker-off" size={20} color={colors.onSurfaceVariant} />
        <Text variant="bodyMedium" style={{ color: colors.onSurfaceVariant, marginLeft: 8 }}>
          {t('mission.noMission')}
        </Text>
      </View>
    );
  }

  const target = mission.my_target || 0;
  const ratio = target > 0 ? Math.min(mission.my_done / target, 1) : 0;
  const zones = mission.zones.map((z) => z.name).filter(Boolean).join(', ');

  return (
    <View
      style={[styles.card, styles.column, { backgroundColor: colors.surface }]}
      accessibilityRole="summary"
    >
      <View style={styles.row}>
        <MaterialCommunityIcons name="map-marker-path" size={22} color={colors.primary} />
        <View style={{ flex: 1, marginLeft: 8 }}>
          <Text variant="titleSmall" style={{ color: colors.onSurface, fontWeight: '700' }}>
            {t('mission.myMission')} — {mission.title}
          </Text>
          <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }} numberOfLines={1}>
            {mission.is_today
              ? mission.site_name ?? ''
              : t('mission.upcoming', { date: mission.mission_date })}
            {mission.supervisor_name
              ? ` · ${t('mission.supervisor', { name: mission.supervisor_name })}`
              : ''}
          </Text>
        </View>
      </View>

      {zones ? (
        <Text variant="bodySmall" style={{ color: colors.onSurface, marginTop: 6 }} numberOfLines={2}>
          {t('mission.zones')}: {zones}
        </Text>
      ) : null}

      <Text variant="bodySmall" style={{ color: colors.onSurface, marginTop: 6 }}>
        {t('mission.progress', { done: mission.my_done, target })}
      </Text>
      <ProgressBar progress={ratio} color={colors.primary} style={styles.progress} />
      <Text variant="labelSmall" style={{ color: colors.onSurfaceVariant }}>
        {t('mission.teamProgress', {
          done: mission.team_done,
          target: mission.team_target,
          count: mission.team.length,
        })}
        {mission.my_open > 0 ? ` · ${t('mission.openCount', { count: mission.my_open })}` : ''}
      </Text>

      {error ? (
        <Text variant="bodySmall" style={{ color: colors.error, marginTop: 6 }}>
          {error}
        </Text>
      ) : null}

      <Button
        mode="text"
        icon="format-list-numbered"
        style={styles.action}
        onPress={() => router.push(`/mission/${mission.mission_id}` as never)}
        accessibilityHint={t('itinerary.openHint')}
      >
        {t('itinerary.open')}
      </Button>

      {mission.is_today && mission.my_status === 'assigned' ? (
        <Button
          mode="contained"
          icon="play"
          style={styles.action}
          loading={updateStatus.isPending}
          disabled={updateStatus.isPending}
          onPress={() => onChange('active')}
        >
          {t('mission.start')}
        </Button>
      ) : null}
      {mission.my_status === 'active' ? (
        <Button
          mode="outlined"
          icon="flag-checkered"
          style={styles.action}
          loading={updateStatus.isPending}
          disabled={updateStatus.isPending}
          onPress={() => onChange('completed')}
        >
          {t('mission.finish')}
        </Button>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  card: {
    flexDirection: 'row',
    alignItems: 'center',
    marginHorizontal: 16,
    marginBottom: 12,
    padding: 12,
    borderRadius: 8,
  },
  column: { flexDirection: 'column', alignItems: 'stretch' },
  row: { flexDirection: 'row', alignItems: 'center' },
  progress: { height: 6, borderRadius: 3, marginVertical: 4 },
  action: { marginTop: 8, borderRadius: 8 },
});
