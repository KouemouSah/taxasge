/**
 * Inspection Detail Screen — Full workflow view
 * Android native: sections with dividers, no elevated cards
 */

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { ScrollView, StyleSheet, View } from 'react-native';
import { Button, Divider, Switch, Text, TextInput } from 'react-native-paper';
import { router, useLocalSearchParams } from 'expo-router';
import { useTranslation } from 'react-i18next';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import MaterialCommunityIcons from '@expo/vector-icons/MaterialCommunityIcons';

import { useAppTheme } from '@core/theme';
import { useLocation } from '@core/hooks/use-location';
import { GPS_MAX_ACCURACY_M, gpsQuality } from '@modules/inspections/services/evidence-utils';
import { formatDate, formatCurrency } from '@core/utils/format';
import { StatusBadge } from '@components/ui/status-badge';
import { SkeletonInspectionDetail } from '@components/ui/skeleton';
import { useDeletePhoto, useInspectionDetail, useUpdateInspection, useUploadPhoto } from '@modules/inspections/services/inspections-hooks';
import { ActionButtons } from '@modules/inspections/components/action-buttons';
import { CancelInspectionPanel } from '@modules/inspections/components/cancel-inspection-panel';
import { PhotoGallery } from '@modules/camera/components/photo-gallery';
import type { PhotoCapture } from '@modules/camera/services/photo-service';

export default function InspectionDetailScreen() {
  const { t } = useTranslation();
  const { colors, custom } = useAppTheme();
  const insets = useSafeAreaInsets();
  const { id } = useLocalSearchParams<{ id: string }>();

  const { data: inspection, isLoading } = useInspectionDetail(id ?? '');
  const updateMutation = useUpdateInspection(id ?? '');
  const uploadPhotoMutation = useUploadPhoto(id ?? '');
  const deletePhotoMutation = useDeletePhoto(id ?? '');
  const [removeError, setRemoveError] = useState(false);
  const removePhoto = useCallback(async (evidenceId: string) => {
    setRemoveError(false);
    try {
      await deletePhotoMutation.mutateAsync(evidenceId);
    } catch {
      setRemoveError(true);
    }
  }, [deletePhotoMutation]);

  const [localPhotos, setLocalPhotos] = useState<PhotoCapture[]>([]);
  const [isUploading, setIsUploading] = useState(false);
  const [uploadError, setUploadError] = useState(false);
  const { requestLocation, isLoading: gpsLoading } = useLocation();

  // M3: recapture the position (accuracy shown; the server computes the
  // distance to the company and flags an off-site visit).
  const recaptureGps = useCallback(async () => {
    const fix = await requestLocation();
    if (!fix) return;
    await updateMutation.mutateAsync({
      gps_latitude: fix.latitude,
      gps_longitude: fix.longitude,
      gps_accuracy: fix.accuracy ?? undefined,
      gps_captured_at: fix.timestamp,
    });
  }, [requestLocation, updateMutation]);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, []);

  // Upload photos immediately after capture (prevent data loss in field)
  const handleLocalPhotosChange = useCallback(async (newPhotos: PhotoCapture[]) => {
    // Find newly added photos (diff between new and current)
    const added = newPhotos.filter(
      (p) => !localPhotos.some((lp) => lp.uri === p.uri),
    );

    setLocalPhotos(newPhotos);

    // Upload each new photo immediately
    for (const photo of added) {
      setIsUploading(true);
      try {
        const formData = new FormData();
        const filename = `inspection-${Date.now()}.jpg`;
        formData.append('file', {
          uri: photo.uri,
          type: 'image/jpeg',
          name: filename,
        } as unknown as Blob);
        // Device capture time: the server keeps its own reception time too.
        if (photo.capturedAt) formData.append('captured_at', String(photo.capturedAt));

        setUploadError(false);
        await uploadPhotoMutation.mutateAsync({ formData });
        // Remove from local after successful upload
        setLocalPhotos((prev) => prev.filter((p) => p.uri !== photo.uri));
      } catch {
        // Keep in localPhotos so user can retry — never silently lost
        setUploadError(true);
      } finally {
        setIsUploading(false);
      }
    }
  }, [localPhotos, uploadPhotoMutation]);

  const isEditable = inspection?.status === 'in_progress';

  // Auto-save on blur with debounce
  const handleFieldUpdate = useCallback(
    (field: string, value: unknown) => {
      if (!id) return;
      if (debounceRef.current) clearTimeout(debounceRef.current);
      debounceRef.current = setTimeout(() => {
        updateMutation.mutate({ [field]: value });
      }, 1500);
    },
    [id, updateMutation],
  );

  if (isLoading || !inspection) return <SkeletonInspectionDetail />;

  const sealColor =
    inspection.status === 'seal_rejected'
      ? custom.status.sealRejected
      : inspection.status === 'seal_proposed'
        ? custom.status.sealProposed
        : custom.status.sealApproved;

  return (
    <View style={[styles.container, { backgroundColor: colors.background }]}>
      {/* Header */}
      <View style={[styles.header, { paddingTop: insets.top + 4 }]}>
        <View style={styles.headerRow}>
          <Button icon="arrow-left" onPress={() => router.back()} textColor={colors.primary} compact>
            {t('inspection.back')}
          </Button>
          <StatusBadge
            status={inspection.result ?? inspection.status}
            label={t(`${inspection.result ? 'result' : 'status'}.${inspection.result ?? inspection.status}`)}
            size="medium"
          />
        </View>
      </View>

      <ScrollView contentContainerStyle={styles.scrollContent}>
        {/* Company Section */}
        <View style={styles.section}>
          <View style={styles.companyRow}>
            <MaterialCommunityIcons name="domain" size={20} color={colors.primary} />
            <View style={{ flex: 1, marginLeft: 10 }}>
              <Text variant="titleMedium" style={{ color: colors.onSurface }}>
                {inspection.company_name ?? '—'}
              </Text>
              <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                {inspection.company_nif ?? '—'} • {formatDate(inspection.inspection_date)} • {inspection.entity_code}
              </Text>
            </View>
          </View>
        </View>
        <Divider />

        {/* Activity Section */}
        <View style={styles.section}>
          <Text variant="labelLarge" style={[styles.sectionTitle, { color: colors.onSurfaceVariant }]}>
            {t('inspection.activity')}
          </Text>
          <View style={styles.switchRow}>
            <Text variant="bodyMedium" style={{ flex: 1, color: colors.onSurface }}>
              {t('inspection.activityConforme')}
            </Text>
            <Switch
              value={inspection.activity_conforme ?? false}
              onValueChange={(v) => {
                if (isEditable) handleFieldUpdate('activity_conforme', v);
              }}
              disabled={!isEditable}
              color={custom.status.conforme}
            />
          </View>
          {isEditable ? (
            <>
              <TextInput
                mode="flat"
                label={t('inspection.activityDeclared')}
                defaultValue={inspection.activity_declared ?? ''}
                onEndEditing={(e) => handleFieldUpdate('activity_declared', e.nativeEvent.text)}
                maxLength={200}
                dense
                style={styles.flatInput}
              />
              <TextInput
                mode="flat"
                label={t('inspection.activityObserved')}
                defaultValue={inspection.activity_observed ?? ''}
                onEndEditing={(e) => handleFieldUpdate('activity_observed', e.nativeEvent.text)}
                maxLength={200}
                dense
                style={styles.flatInput}
              />
            </>
          ) : (
            <>
              {inspection.activity_declared && (
                <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, paddingVertical: 4 }}>
                  {t('inspection.declared')}: {inspection.activity_declared}
                </Text>
              )}
              {inspection.activity_observed && (
                <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, paddingVertical: 4 }}>
                  {t('inspection.observed')}: {inspection.activity_observed}
                </Text>
              )}
            </>
          )}
        </View>
        <Divider />

        {/* Photos Section */}
        <View style={styles.section}>
          <PhotoGallery
            photos={inspection.photos}
            remotePhotos={inspection.evidence
              ?.filter((e) => e.kind === 'photo' && e.url)
              .map((e) => ({ id: e.id, url: e.url as string }))}
            onRemoveRemote={removePhoto}
            localPhotos={localPhotos}
            onLocalPhotosChange={handleLocalPhotosChange}
            readonly={!isEditable}
          />
          {isUploading && (
            <Text variant="bodySmall" style={{ color: colors.primary, paddingHorizontal: 16 }}>
              {t('common.loading')}
            </Text>
          )}
          {removeError && (
            <Text variant="bodySmall" accessibilityRole="alert" style={{ color: colors.error, paddingHorizontal: 16 }}>
              {t('evidence.removeFailed')}
            </Text>
          )}
          {uploadError && !isUploading && (
            <Text variant="bodySmall" accessibilityRole="alert" style={{ color: colors.error, paddingHorizontal: 16 }}>
              {t('evidence.uploadFailed')}
            </Text>
          )}
        </View>
        <Divider />

        {/* GPS Section */}
        <View style={styles.section}>
          <View style={styles.gpsRow}>
            <MaterialCommunityIcons
              name={inspection.gps_latitude ? 'map-marker-check' : 'map-marker-off'}
              size={18}
              color={inspection.gps_latitude ? colors.primary : colors.onSurfaceVariant}
            />
            <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginLeft: 6 }}>
              {inspection.gps_latitude
                ? `${Number(inspection.gps_latitude).toFixed(5)}, ${Number(inspection.gps_longitude).toFixed(5)} (±${Math.round(Number(inspection.gps_accuracy ?? 0))}m)`
                : t('inspection.gpsNotRecorded')}
            </Text>
          </View>
          {(() => {
            const q = gpsQuality(inspection.gps_accuracy, inspection.gps_latitude != null);
            return (
              <>
                {q === 'imprecise' && (
                  <Text variant="bodySmall" style={{ color: colors.error, marginTop: 4 }}>
                    {t('evidence.gpsImprecise', { max: GPS_MAX_ACCURACY_M })}
                  </Text>
                )}
                {inspection.distance_m != null && !inspection.off_site && (
                  <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant, marginTop: 4 }}>
                    {t('evidence.distance', { distance: Math.round(Number(inspection.distance_m)) })}
                  </Text>
                )}
                {inspection.off_site && (
                  <Text variant="bodySmall" accessibilityRole="alert" style={{ color: colors.error, marginTop: 4 }}>
                    {t('evidence.offSite', { distance: Math.round(Number(inspection.distance_m ?? 0)) })}
                  </Text>
                )}
                {isEditable && q !== 'precise' && (
                  <Button
                    mode="outlined"
                    icon="crosshairs-gps"
                    compact
                    onPress={recaptureGps}
                    loading={gpsLoading || updateMutation.isPending}
                    disabled={gpsLoading || updateMutation.isPending}
                    style={{ marginTop: 8, alignSelf: 'flex-start' }}
                    contentStyle={{ minHeight: 44 }}
                  >
                    {t('evidence.gpsRecapture')}
                  </Button>
                )}
              </>
            );
          })()}
        </View>
        <Divider />

        {/* Notes Section */}
        <View style={styles.section}>
          <Text variant="labelLarge" style={[styles.sectionTitle, { color: colors.onSurfaceVariant }]}>
            {t('inspection.notes')}
          </Text>
          {isEditable ? (
            <TextInput
              mode="flat"
              defaultValue={inspection.notes ?? ''}
              onEndEditing={(e) => handleFieldUpdate('notes', e.nativeEvent.text)}
              multiline
              numberOfLines={3}
              maxLength={2000}
              placeholder={t('inspection.addNotesPlaceholder')}
              style={styles.flatInput}
            />
          ) : (
            <Text variant="bodyMedium" style={{ color: colors.onSurface }}>
              {inspection.notes ?? '—'}
            </Text>
          )}
        </View>
        <Divider />

        {/* Obligations Summary */}
        <View style={styles.section}>
          <View style={styles.obligRow}>
            <Text variant="labelLarge" style={{ color: colors.onSurfaceVariant }}>
              {t('inspection.obligations')}
            </Text>
            <Text variant="titleSmall" style={{ color: inspection.unpaid_obligations_count > 0 ? custom.status.nonConforme : custom.status.conforme }}>
              {inspection.unpaid_obligations_count} • {formatCurrency(inspection.unpaid_obligations_amount)}
            </Text>
          </View>
        </View>
        <Divider />

        {/* MED info if applicable */}
        {inspection.mise_en_demeure_issued && (
          <>
            <View style={[styles.section, { backgroundColor: `${custom.status.miseEnDemeure}08` }]}>
              <View style={styles.medRow}>
                <MaterialCommunityIcons name="alert-circle" size={18} color={custom.status.miseEnDemeure} />
                <View style={{ flex: 1, marginLeft: 8 }}>
                  <Text variant="labelMedium" style={{ color: custom.status.miseEnDemeure }}>
                    {t('med.title')}
                  </Text>
                  {inspection.mise_en_demeure_deadline && (
                    <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                      {t('med.deadlineLabel')}: {formatDate(inspection.mise_en_demeure_deadline, 'dd/MM/yyyy HH:mm')}
                    </Text>
                  )}
                  {inspection.med_settled_at && (
                    <Text variant="bodySmall" style={{ color: custom.status.conforme, fontWeight: '600' }}>
                      {t('med.settled')} — {formatDate(inspection.med_settled_at, 'dd/MM/yyyy HH:mm')}
                    </Text>
                  )}
                </View>
              </View>
            </View>
            <Divider />
          </>
        )}

        {/* Seal info: proposed, approved (seal applied) or rejected */}
        {inspection.seal_reason && (
          <>
            <View style={[styles.section, { backgroundColor: `${sealColor}08` }]}>
              <View style={styles.medRow}>
                <MaterialCommunityIcons
                  name={inspection.status === 'seal_rejected' ? 'lock-open-variant' : 'lock'}
                  size={18}
                  color={sealColor}
                />
                <View style={{ flex: 1, marginLeft: 8 }}>
                  <Text variant="labelMedium" style={{ color: sealColor }}>
                    {t('inspection.sealLabel')}: {t(`seal.reasons.${inspection.seal_reason}`)}
                    {' — '}
                    {t(`status.${inspection.status}`)}
                  </Text>
                  {inspection.seal_notes ? (
                    <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                      {inspection.seal_notes}
                    </Text>
                  ) : null}
                  {inspection.status === 'seal_rejected' && inspection.seal_rejection_reason ? (
                    <Text variant="bodySmall" style={{ color: colors.onSurface, marginTop: 2 }}>
                      {t('seal.rejectionReason')}: {inspection.seal_rejection_reason}
                    </Text>
                  ) : null}
                </View>
              </View>
            </View>
            <Divider />
          </>
        )}

        {/* Cancelled / lifted / left open too long (M2) */}
        {inspection.status === 'cancelled' ? (
          <View style={styles.section}>
            <Text variant="labelMedium" style={{ color: colors.error }}>
              {inspection.cancellation_reason === 'stale_auto'
                ? t('cancelInspection.staleAuto')
                : t('cancelInspection.cancelled')}
            </Text>
            {inspection.cancellation_reason && inspection.cancellation_reason !== 'stale_auto' ? (
              <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                {t('cancelInspection.cancelledReason', { reason: inspection.cancellation_reason })}
              </Text>
            ) : null}
          </View>
        ) : null}
        {inspection.seal_lifted_at ? (
          <View style={styles.section}>
            <Text variant="labelMedium" style={{ color: colors.primary }}>
              {t('sealLift.lifted', { date: formatDate(inspection.seal_lifted_at, 'dd/MM/yyyy HH:mm') })}
            </Text>
            {inspection.seal_lift_reason ? (
              <Text variant="bodySmall" style={{ color: colors.onSurfaceVariant }}>
                {inspection.seal_lift_reason}
              </Text>
            ) : null}
          </View>
        ) : null}
        {inspection.stale_flagged_at && inspection.status === 'in_progress' ? (
          <View style={styles.section}>
            <Text variant="labelMedium" style={{ color: colors.error }}>
              {t('cancelInspection.staleFlagged')}
            </Text>
          </View>
        ) : null}

        {/* Action Buttons */}
        <ActionButtons inspection={inspection} />
        <CancelInspectionPanel inspection={inspection} />
      </ScrollView>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  header: { paddingHorizontal: 8, paddingBottom: 4 },
  headerRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingHorizontal: 8 },
  scrollContent: { paddingBottom: 32 },
  section: { paddingHorizontal: 16, paddingVertical: 12 },
  sectionTitle: { fontWeight: '600', marginBottom: 8 },
  companyRow: { flexDirection: 'row', alignItems: 'center' },
  switchRow: { flexDirection: 'row', alignItems: 'center', marginBottom: 8 },
  flatInput: { backgroundColor: 'transparent', marginBottom: 4 },
  gpsRow: { flexDirection: 'row', alignItems: 'center' },
  obligRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  medRow: { flexDirection: 'row', alignItems: 'center' },
});
