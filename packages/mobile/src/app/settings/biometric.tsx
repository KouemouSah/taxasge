/**
 * Settings — Biometric login toggle.
 *
 * Enabling asks for the current password, which only goes to the backend
 * (POST /auth/device-credentials re-checks it, lockout included) and comes
 * back as a revocable device credential stored behind the OS biometric gate.
 * No password is ever stored on the device (MobSF fix, backend migration 365).
 * Disabling revokes the credential server side and wipes the local copy.
 */

import { useCallback, useEffect, useState } from 'react';
import { ScrollView, StyleSheet, View } from 'react-native';
import {
  ActivityIndicator,
  Button,
  Dialog,
  HelperText,
  IconButton,
  List,
  Portal,
  Snackbar,
  Surface,
  Switch,
  Text,
  TextInput,
} from 'react-native-paper';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useRouter } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { MaterialCommunityIcons } from '@expo/vector-icons';

import { useAppTheme } from '@core/theme';
import { AuthGuard } from '@core/auth/auth-guard';
import { useAuth } from '@core/hooks/use-auth';
import { extractApiError } from '@core/api/errors';
import { hasBiometricCredentials, isBiometricAvailable } from '@core/security/biometric-login';

function BiometricSettingsContent() {
  const router = useRouter();
  const { t } = useTranslation();
  const { user, enableBiometricLogin, disableBiometricLogin } = useAuth();
  const { colors, spacing, borderRadius } = useAppTheme();

  const [hardwareReady, setHardwareReady] = useState<boolean | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [snackbar, setSnackbar] = useState<string | null>(null);

  // Re-auth dialog (asks for the password to re-enable biometrics)
  const [pwDialog, setPwDialog] = useState(false);
  const [pwInput, setPwInput] = useState('');
  const [pwError, setPwError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    const [hw, has] = await Promise.all([isBiometricAvailable(), hasBiometricCredentials()]);
    setHardwareReady(hw);
    setEnabled(has);
    setLoading(false);
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const handleToggle = (next: boolean) => {
    if (busy) return;
    if (next) setPwDialog(true);
    else void disableBiometric();
  };

  const disableBiometric = useCallback(async () => {
    setBusy(true);
    try {
      await disableBiometricLogin();
      setEnabled(false);
      setSnackbar(t('settings.biometric.disabled', { defaultValue: 'Biometric disabled' }));
    } finally {
      setBusy(false);
    }
  }, [t, disableBiometricLogin]);

  const enableBiometric = useCallback(async () => {
    if (!user?.email || pwInput.length === 0) return;
    setPwError(null);
    setBusy(true);
    try {
      // The backend re-checks the password (rate limit + lockout) and issues
      // the device credential; the password is not kept anywhere.
      await enableBiometricLogin(pwInput, t('auth.biometricPrompt'));
      setEnabled(true);
      setPwDialog(false);
      setPwInput('');
      setSnackbar(t('settings.biometric.enabled', { defaultValue: 'Biometric enabled' }));
    } catch (e) {
      setPwError(t(extractApiError(e).i18nKey));
    } finally {
      setBusy(false);
    }
  }, [user, pwInput, enableBiometricLogin, t]);

  return (
    <SafeAreaView
      style={[styles.container, { backgroundColor: colors.background }]}
      edges={['top']}
    >
      <View
        style={[
          styles.topBar,
          { backgroundColor: colors.surface, borderBottomColor: colors.outlineVariant },
        ]}
      >
        <IconButton icon="arrow-left" size={22} onPress={() => router.back()} />
        <Text
          variant="titleMedium"
          style={{ color: colors.onSurface, fontWeight: '600', flex: 1 }}
          numberOfLines={1}
        >
          {t('settings.biometric.title', { defaultValue: 'Biometric login' })}
        </Text>
      </View>

      <ScrollView contentContainerStyle={{ padding: spacing.md, gap: spacing.md }}>
        <Surface
          style={[
            styles.card,
            { borderRadius: borderRadius.md, backgroundColor: colors.surface },
          ]}
          elevation={0}
        >
          {loading ? (
            <View style={styles.centered}>
              <ActivityIndicator color={colors.primary} />
            </View>
          ) : !hardwareReady ? (
            <View style={[styles.centered, { padding: spacing.lg }]}>
              <MaterialCommunityIcons
                name="fingerprint-off"
                size={48}
                color={colors.outline}
              />
              <Text
                variant="bodyMedium"
                style={{ color: colors.onSurfaceVariant, marginTop: 12, textAlign: 'center' }}
              >
                {t('settings.biometric.unavailable', {
                  defaultValue:
                    'Biometric authentication is not available or not enrolled on this device.',
                })}
              </Text>
            </View>
          ) : (
            <List.Item
              title={t('settings.biometric.toggle', { defaultValue: 'Use biometric login' })}
              description={t('settings.biometric.description', {
                defaultValue:
                  'Sign in with your fingerprint or face after entering your password once.',
              })}
              left={(props) => <List.Icon {...props} icon="fingerprint" />}
              right={() => (
                <Switch
                  value={enabled}
                  onValueChange={handleToggle}
                  disabled={busy}
                />
              )}
            />
          )}
        </Surface>

        <HelperText type="info" visible padding="none">
          {t('settings.biometric.note', {
            defaultValue:
              'Stored credentials are wiped on sign-out and on toggle off.',
          })}
        </HelperText>
      </ScrollView>

      <Portal>
        <Dialog visible={pwDialog} onDismiss={() => setPwDialog(false)}>
          <Dialog.Title>
            {t('settings.biometric.confirmTitle', { defaultValue: 'Confirm your identity' })}
          </Dialog.Title>
          <Dialog.Content>
            <Text variant="bodyMedium" style={{ marginBottom: 12 }}>
              {t('settings.biometric.confirmBody', {
                defaultValue: 'Enter your account password to enable biometric login.',
              })}
            </Text>
            <TextInput
              value={pwInput}
              onChangeText={(v) => {
                setPwInput(v);
                if (pwError) setPwError(null);
              }}
              secureTextEntry
              mode="outlined"
              label={t('auth.password')}
              autoCapitalize="none"
              autoCorrect={false}
              autoComplete="current-password"
            />
            {pwError ? (
              <HelperText type="error" visible padding="none">
                {pwError}
              </HelperText>
            ) : null}
          </Dialog.Content>
          <Dialog.Actions>
            <Button onPress={() => setPwDialog(false)} disabled={busy}>
              {t('common.cancel')}
            </Button>
            <Button onPress={enableBiometric} loading={busy} disabled={busy || !pwInput}>
              {t('common.confirm')}
            </Button>
          </Dialog.Actions>
        </Dialog>
      </Portal>

      <Snackbar visible={!!snackbar} onDismiss={() => setSnackbar(null)} duration={3000}>
        {snackbar ?? ''}
      </Snackbar>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  topBar: {
    flexDirection: 'row',
    alignItems: 'center',
    borderBottomWidth: 1,
    paddingRight: 8,
  },
  card: { paddingVertical: 4, overflow: 'hidden' },
  centered: { padding: 24, alignItems: 'center' },
});

export default function BiometricSettingsScreen() {
  return (
    <AuthGuard>
      <BiometricSettingsContent />
    </AuthGuard>
  );
}
