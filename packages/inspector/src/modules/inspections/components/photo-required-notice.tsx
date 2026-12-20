/**
 * Mandatory photo notice (M3): shown before a non-compliant completion, a
 * formal notice or a seal proposal when no photo is stored yet. The submit
 * button stays disabled; the agent goes back to the inspection to take one.
 */
import React from 'react';
import { StyleSheet, View } from 'react-native';
import { Button, Text, useTheme } from 'react-native-paper';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';

export function PhotoRequiredNotice({ inspectionId }: { inspectionId: string }) {
  const { colors } = useTheme();
  const { t } = useTranslation();
  return (
    <View
      accessibilityRole="alert"
      style={[styles.box, { borderColor: colors.error, backgroundColor: colors.errorContainer }]}
    >
      <View style={styles.row}>
        <MaterialCommunityIcons name="camera-off" size={20} color={colors.onErrorContainer} />
        <Text variant="bodyMedium" style={[styles.text, { color: colors.onErrorContainer }]}>
          {t('evidence.photoRequired')}
        </Text>
      </View>
      <Button
        mode="outlined"
        icon="camera"
        compact
        onPress={() => router.replace(`/inspection/${inspectionId}`)}
        style={styles.button}
        contentStyle={styles.buttonContent}
      >
        {t('evidence.takePhoto')}
      </Button>
    </View>
  );
}

const styles = StyleSheet.create({
  box: { margin: 16, padding: 12, borderRadius: 8, borderWidth: 1 },
  row: { flexDirection: 'row', alignItems: 'center' },
  text: { flex: 1, marginLeft: 8 },
  button: { marginTop: 8, alignSelf: 'flex-start' },
  buttonContent: { minHeight: 44 },
});
