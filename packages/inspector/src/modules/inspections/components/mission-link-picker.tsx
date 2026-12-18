/**
 * MissionLinkPicker — links a new inspection to today's mission (M2).
 *
 * Pre-selects the agent's running (else planned) mission of today; when
 * several missions are usable today the agent picks one; "no mission"
 * stays possible (ad-hoc control).
 */

import React, { useEffect } from 'react';
import { StyleSheet, View } from 'react-native';
import { Chip, Text } from 'react-native-paper';
import { useTranslation } from 'react-i18next';

import { useAppTheme } from '@core/theme';
import { useMyMissions } from '@modules/inspections/services/inspections-hooks';
import type { MyMission } from '@modules/inspections/types/inspection.types';

/** Default mission for a new inspection: today's running one, else planned. */
export function defaultMissionId(items: MyMission[] | undefined): string | undefined {
  const usable = (items ?? []).filter((m) => m.usable_today);
  return (usable.find((m) => m.status === 'in_progress') ?? usable[0])?.mission_id;
}

interface Props {
  value: string | undefined;
  onChange: (missionId: string | undefined) => void;
}

export function MissionLinkPicker({ value, onChange }: Props) {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const missions = useMyMissions();
  const usable = (missions.data?.items ?? []).filter((m) => m.usable_today);

  // Pre-select once the list arrives (only if nothing chosen yet).
  const fallback = defaultMissionId(missions.data?.items);
  useEffect(() => {
    if (value === undefined && fallback) onChange(fallback);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- run when the default appears
  }, [fallback]);

  if (!usable.length) return null;

  return (
    <View style={[styles.card, { backgroundColor: colors.surface }]}>
      <Text variant="labelLarge" style={{ color: colors.onSurfaceVariant, marginBottom: 6 }}>
        {t('mission.linkTitle')}
      </Text>
      <View style={styles.chips}>
        {usable.map((m) => (
          <Chip
            key={m.mission_id}
            selected={value === m.mission_id}
            onPress={() => onChange(m.mission_id)}
            style={styles.chip}
            accessibilityLabel={m.title}
          >
            {m.title}
          </Chip>
        ))}
        <Chip
          selected={value === ''}
          onPress={() => onChange('')}
          style={styles.chip}
        >
          {t('mission.linkNone')}
        </Chip>
      </View>
      {value ? (
        <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginTop: 6 }}>
          {t('mission.linkHint')}
        </Text>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  card: { marginHorizontal: 16, marginBottom: 8, padding: 12, borderRadius: 8 },
  chips: { flexDirection: 'row', flexWrap: 'wrap' },
  chip: { marginRight: 6, marginBottom: 6 },
});
