/**
 * Field evidence rules shown in the app (M3). The server enforces them —
 * these helpers only let the agent fix things before submitting.
 */

/** Outcomes that need at least one photo (FIELD_PHOTO_REQUIRED_RESULTS). */
export type PhotoTrigger = 'non_conforme' | 'mise_en_demeure' | 'seal';

export const PHOTO_REQUIRED_TRIGGERS: readonly PhotoTrigger[] = ['non_conforme', 'mise_en_demeure', 'seal'];

/** Accuracy needed for the fix to become the company position (FIELD_GPS_MAX_ACCURACY_M). */
export const GPS_MAX_ACCURACY_M = 50;

export function photoRequired(trigger: string | null | undefined, photoCount: number): boolean {
  return !!trigger && (PHOTO_REQUIRED_TRIGGERS as readonly string[]).includes(trigger) && photoCount < 1;
}

export type GpsQuality = 'missing' | 'precise' | 'imprecise';

export function gpsQuality(accuracy: number | null | undefined, hasFix: boolean): GpsQuality {
  if (!hasFix) return 'missing';
  if (accuracy == null || accuracy > GPS_MAX_ACCURACY_M) return 'imprecise';
  return 'precise';
}

/** Live photos of the evidence ledger (signature file excluded). */
export function livePhotoCount(evidence: { kind: string }[] | undefined, fallback: number): number {
  if (!evidence) return fallback;
  return evidence.filter((e) => e.kind === 'photo').length;
}
