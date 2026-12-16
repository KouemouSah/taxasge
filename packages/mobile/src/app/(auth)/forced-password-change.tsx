/**
 * Mandatory Password Change Screen (backend migration 338)
 *
 * Reached when sign-in / 2FA answered `password_change_required`. The
 * restricted change token lives only in AuthProvider memory; this screen asks
 * for the e-mailed code + the new password, then the provider signs in.
 */

import { useEffect, useRef, useState } from 'react';
import { StyleSheet, View, KeyboardAvoidingView, Platform, ScrollView } from 'react-native';
import { Text, TextInput, Button, Surface, HelperText } from 'react-native-paper';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useRouter } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { useForm, Controller } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';

import { useAppTheme } from '@core/theme';
import { useAuth } from '@core/hooks/use-auth';
import { extractApiError } from '@core/api/errors';
import {
  forcedPasswordChangeSchema,
  type ForcedPasswordChangeInput,
} from '@modules/auth/validations';
import { PasswordStrengthIndicator } from '@modules/auth/components/password-strength-indicator';
import { forcedChangeErrorKey } from '@modules/auth/utils/forced-change-errors';

export default function ForcedPasswordChangeScreen() {
  const router = useRouter();
  const { t } = useTranslation();
  const { colors, spacing, borderRadius } = useAppTheme();
  const {
    pendingPasswordChangeEmail,
    requestForcedPasswordChange,
    completeForcedPasswordChange,
    cancelForcedPasswordChange,
  } = useAuth();

  const [codeSent, setCodeSent] = useState(false);
  const [sending, setSending] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const autoSent = useRef(false);

  const {
    control,
    handleSubmit,
    formState: { errors, isSubmitting },
    watch,
  } = useForm<ForcedPasswordChangeInput>({
    resolver: zodResolver(forcedPasswordChangeSchema),
    defaultValues: { verification_code: '', new_password: '', confirm_password: '' },
  });
  const watchPassword = watch('new_password');

  const backToSignIn = () => {
    cancelForcedPasswordChange();
    router.replace('/(auth)/sign-in');
  };

  const handleError = (error: unknown) => {
    const apiError = extractApiError(error);
    if (apiError.code === 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED') {
      backToSignIn();
      return;
    }
    setErrorMessage(t(forcedChangeErrorKey(apiError.code, apiError.i18nKey)));
  };

  const sendCode = async () => {
    setSending(true);
    setErrorMessage(null);
    try {
      await requestForcedPasswordChange();
      setCodeSent(true);
    } catch (error) {
      handleError(error);
    } finally {
      setSending(false);
    }
  };

  useEffect(() => {
    // No pending change (e.g. app resumed after the token was dropped)
    if (!pendingPasswordChangeEmail) {
      router.replace('/(auth)/sign-in');
      return;
    }
    if (!autoSent.current) {
      autoSent.current = true;
      void sendCode();
    }
    // Runs once per pending change: re-running on sendCode identity changes
    // would e-mail a new code on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingPasswordChangeEmail]);

  const onSubmit = async (data: ForcedPasswordChangeInput) => {
    setErrorMessage(null);
    try {
      await completeForcedPasswordChange(data.verification_code, data.new_password);
      router.replace('/(tabs)');
    } catch (error) {
      handleError(error);
    }
  };

  return (
    <SafeAreaView style={[styles.container, { backgroundColor: colors.background }]}>
      <KeyboardAvoidingView
        style={styles.keyboardView}
        behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
      >
        <ScrollView
          contentContainerStyle={[styles.scrollContent, { padding: spacing.lg }]}
          keyboardShouldPersistTaps="handled"
        >
          <View style={[styles.iconContainer, { marginBottom: spacing.md }]}>
            <MaterialCommunityIcons name="lock-reset" size={56} color={colors.primary} />
          </View>

          <Text variant="headlineSmall" style={[styles.title, { color: colors.onBackground }]}>
            {t('auth.forcedChange.title')}
          </Text>
          <Text
            variant="bodyMedium"
            style={{ color: colors.onSurfaceVariant, textAlign: 'center', marginTop: spacing.xs }}
          >
            {t('auth.forcedChange.subtitle')}
          </Text>

          <Surface
            style={[
              styles.formCard,
              {
                padding: spacing.lg,
                borderRadius: borderRadius.lg,
                backgroundColor: colors.surface,
                marginTop: spacing.md,
              },
            ]}
            elevation={1}
          >
            <Text
              variant="bodySmall"
              accessibilityLiveRegion="polite"
              style={{ color: colors.onSurfaceVariant, marginBottom: spacing.sm }}
            >
              {codeSent
                ? t('auth.forcedChange.codeSentTo', { email: pendingPasswordChangeEmail ?? '' })
                : t('auth.forcedChange.sending')}
            </Text>

            <Controller
              control={control}
              name="verification_code"
              render={({ field: { onChange, onBlur, value } }) => (
                <View style={{ marginBottom: spacing.sm }}>
                  <TextInput
                    label={t('auth.forcedChange.code')}
                    value={value}
                    onChangeText={(v) => onChange(v.replace(/\D/g, '').slice(0, 6))}
                    onBlur={onBlur}
                    mode="outlined"
                    keyboardType="number-pad"
                    textContentType="oneTimeCode"
                    autoComplete="one-time-code"
                    maxLength={6}
                    error={!!errors.verification_code}
                    left={<TextInput.Icon icon="email-lock-outline" />}
                  />
                  {errors.verification_code && (
                    <HelperText type="error" visible>
                      {t(errors.verification_code.message ?? '')}
                    </HelperText>
                  )}
                  <Button mode="text" compact onPress={sendCode} loading={sending} disabled={sending}>
                    {t('auth.forcedChange.resend')}
                  </Button>
                </View>
              )}
            />

            <Controller
              control={control}
              name="new_password"
              render={({ field: { onChange, onBlur, value } }) => (
                <View style={{ marginBottom: spacing.sm }}>
                  <TextInput
                    label={t('auth.newPassword')}
                    value={value}
                    onChangeText={onChange}
                    onBlur={onBlur}
                    mode="outlined"
                    secureTextEntry={!showPassword}
                    autoCapitalize="none"
                    textContentType="newPassword"
                    error={!!errors.new_password}
                    left={<TextInput.Icon icon="lock-outline" />}
                    right={
                      <TextInput.Icon
                        icon={showPassword ? 'eye-off' : 'eye'}
                        onPress={() => setShowPassword(!showPassword)}
                      />
                    }
                  />
                  <PasswordStrengthIndicator password={watchPassword} />
                </View>
              )}
            />

            <Controller
              control={control}
              name="confirm_password"
              render={({ field: { onChange, onBlur, value } }) => (
                <View style={{ marginBottom: spacing.md }}>
                  <TextInput
                    label={t('auth.confirmPassword')}
                    value={value}
                    onChangeText={onChange}
                    onBlur={onBlur}
                    mode="outlined"
                    secureTextEntry={!showPassword}
                    autoCapitalize="none"
                    error={!!errors.confirm_password}
                    left={<TextInput.Icon icon="lock-check-outline" />}
                  />
                  {errors.confirm_password && (
                    <HelperText type="error" visible>
                      {t(errors.confirm_password.message ?? '')}
                    </HelperText>
                  )}
                </View>
              )}
            />

            {errorMessage && (
              <Text
                variant="bodySmall"
                accessibilityRole="alert"
                style={{ color: colors.error, marginBottom: spacing.md, textAlign: 'center' }}
              >
                {errorMessage}
              </Text>
            )}

            <Button
              mode="contained"
              onPress={handleSubmit(onSubmit)}
              loading={isSubmitting}
              disabled={isSubmitting || !codeSent}
              contentStyle={styles.buttonContent}
              style={{ borderRadius: borderRadius.sm }}
            >
              {t('auth.forcedChange.submit')}
            </Button>
            <Button mode="text" onPress={backToSignIn} style={{ marginTop: spacing.xs }}>
              {t('auth.backToSignIn')}
            </Button>
          </Surface>
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  keyboardView: { flex: 1 },
  scrollContent: { flexGrow: 1, justifyContent: 'center' },
  iconContainer: { alignItems: 'center' },
  title: { fontWeight: '700', textAlign: 'center' },
  formCard: { width: '100%' },
  buttonContent: { paddingVertical: 6 },
});
