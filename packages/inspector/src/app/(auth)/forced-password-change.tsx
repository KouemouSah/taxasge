/**
 * Mandatory Password Change Screen - Facil Inspeccion (backend migration 338)
 *
 * Reached when sign-in / 2FA answered `password_change_required`. The
 * restricted change token lives only in AuthProvider memory; the agent enters
 * the e-mailed code + a new password, then the provider opens the session
 * (inspection-permission gate included).
 */

import React, { useEffect, useRef, useState } from 'react';
import { KeyboardAvoidingView, Platform, ScrollView, StyleSheet, View } from 'react-native';
import { Button, HelperText, Text, TextInput } from 'react-native-paper';
import { router } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { useForm, Controller } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';

import { useAuth } from '@core/hooks/use-auth';
import { useAppTheme } from '@core/theme';
import { extractApiError } from '@core/api/errors';
import {
  PASSWORD_RULES,
  forcedPasswordChangeSchema,
  type ForcedPasswordChangeInput,
} from '@modules/auth/validations/auth-schemas';

const ERROR_KEYS: Record<string, string> = {
  ERR_INVALID_VERIFICATION: 'auth.forcedChange.invalidCode',
  ERR_WEAK_PASSWORD: 'auth.forcedChange.weakPassword',
  ERR_PASSWORD_REUSED: 'auth.forcedChange.reusedPassword',
  ERR_TOO_MANY_ATTEMPTS: 'auth.forcedChange.tooManyAttempts',
};

export default function ForcedPasswordChangeScreen() {
  const { t } = useTranslation();
  const { colors } = useAppTheme();
  const {
    pendingPasswordChangeEmail,
    requestForcedPasswordChange,
    completeForcedPasswordChange,
    cancelForcedPasswordChange,
  } = useAuth();

  const [codeSent, setCodeSent] = useState(false);
  const [sending, setSending] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const autoSent = useRef(false);

  const {
    control,
    handleSubmit,
    watch,
    formState: { errors, isSubmitting },
  } = useForm<ForcedPasswordChangeInput>({
    resolver: zodResolver(forcedPasswordChangeSchema),
    defaultValues: { verification_code: '', new_password: '', confirm_password: '' },
  });
  const password = watch('new_password');

  const backToSignIn = () => {
    cancelForcedPasswordChange();
    router.replace('/(auth)/sign-in');
  };

  const handleError = (err: unknown) => {
    const apiError = extractApiError(err);
    if (apiError.code === 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED') {
      backToSignIn();
      return;
    }
    const key = apiError.code ? ERROR_KEYS[apiError.code] : undefined;
    setError(key ? t(key) : apiError.message);
  };

  const sendCode = async () => {
    setSending(true);
    setError('');
    try {
      await requestForcedPasswordChange();
      setCodeSent(true);
    } catch (err) {
      handleError(err);
    } finally {
      setSending(false);
    }
  };

  useEffect(() => {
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
    setError('');
    try {
      await completeForcedPasswordChange(data.verification_code, data.new_password);
      router.replace('/(tabs)');
    } catch (err) {
      handleError(err);
    }
  };

  return (
    <KeyboardAvoidingView
      behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
      style={[styles.container, { backgroundColor: colors.background }]}
    >
      <ScrollView contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled">
        <Text variant="headlineSmall" style={[styles.title, { color: colors.primary }]}>
          {t('auth.forcedChange.title')}
        </Text>
        <Text variant="bodyMedium" style={[styles.center, { color: colors.onSurfaceVariant }]}>
          {t('auth.forcedChange.subtitle')}
        </Text>

        <View style={styles.form}>
          <Text variant="bodySmall" accessibilityLiveRegion="polite" style={{ color: colors.onSurfaceVariant }}>
            {codeSent
              ? t('auth.forcedChange.codeSentTo', { email: pendingPasswordChangeEmail ?? '' })
              : t('auth.forcedChange.sending')}
          </Text>

          <Controller
            control={control}
            name="verification_code"
            render={({ field: { onChange, onBlur, value } }) => (
              <View>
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
                  style={styles.input}
                />
                {errors.verification_code && (
                  <HelperText type="error" visible>{t(errors.verification_code.message ?? '')}</HelperText>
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
              <TextInput
                label={t('auth.forcedChange.newPassword')}
                value={value}
                onChangeText={onChange}
                onBlur={onBlur}
                mode="outlined"
                secureTextEntry={!showPassword}
                autoCapitalize="none"
                textContentType="newPassword"
                error={!!errors.new_password}
                style={styles.input}
                right={
                  <TextInput.Icon
                    icon={showPassword ? 'eye-off' : 'eye'}
                    onPress={() => setShowPassword(!showPassword)}
                  />
                }
              />
            )}
          />

          <View style={styles.rules} accessibilityLabel={t('auth.forcedChange.rulesLabel')}>
            {PASSWORD_RULES.map((r) => {
              const ok = r.test(password);
              return (
                <Text
                  key={r.key}
                  variant="labelSmall"
                  style={[styles.rule, { color: ok ? colors.primary : colors.onSurfaceVariant }]}
                >
                  {ok ? '✓' : '•'} {t(`auth.forcedChange.${r.key}`)}
                </Text>
              );
            })}
          </View>

          <Controller
            control={control}
            name="confirm_password"
            render={({ field: { onChange, onBlur, value } }) => (
              <View>
                <TextInput
                  label={t('auth.forcedChange.confirmPassword')}
                  value={value}
                  onChangeText={onChange}
                  onBlur={onBlur}
                  mode="outlined"
                  secureTextEntry={!showPassword}
                  autoCapitalize="none"
                  error={!!errors.confirm_password}
                  style={styles.input}
                />
                {errors.confirm_password && (
                  <HelperText type="error" visible>{t(errors.confirm_password.message ?? '')}</HelperText>
                )}
              </View>
            )}
          />

          {error ? (
            <HelperText type="error" visible accessibilityRole="alert">{error}</HelperText>
          ) : null}

          <Button
            mode="contained"
            onPress={handleSubmit(onSubmit)}
            loading={isSubmitting}
            disabled={isSubmitting || !codeSent}
            style={styles.button}
          >
            {t('auth.forcedChange.submit')}
          </Button>
          <Button mode="text" onPress={backToSignIn}>
            {t('auth.forcedChange.back')}
          </Button>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { flexGrow: 1, justifyContent: 'center', padding: 24 },
  title: { fontWeight: '900', textAlign: 'center', marginBottom: 4 },
  center: { textAlign: 'center' },
  form: { gap: 10, marginTop: 20 },
  input: { backgroundColor: 'transparent' },
  rules: { flexDirection: 'row', flexWrap: 'wrap', columnGap: 12, rowGap: 2 },
  rule: { minWidth: '45%' },
  button: { marginTop: 8, paddingVertical: 4 },
});
