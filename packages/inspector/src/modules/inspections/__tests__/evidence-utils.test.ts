/**
 * M3 field evidence rules mirrored in the app (the server stays authoritative).
 */
import { gpsQuality, livePhotoCount, photoRequired, GPS_MAX_ACCURACY_M } from '../services/evidence-utils';
import { FIELD_ERROR_CODES } from '@core/api/errors';
import es from '@core/i18n/locales/es.json';
import fr from '@core/i18n/locales/fr.json';
import en from '@core/i18n/locales/en.json';

describe('evidence utils', () => {
  it('requires a photo for non-compliant, formal notice and seal only', () => {
    expect(photoRequired('non_conforme', 0)).toBe(true);
    expect(photoRequired('mise_en_demeure', 0)).toBe(true);
    expect(photoRequired('seal', 0)).toBe(true);
    expect(photoRequired('seal', 1)).toBe(false);
    expect(photoRequired('conforme', 0)).toBe(false);
    expect(photoRequired(null, 0)).toBe(false);
  });

  it('grades the GPS fix against the capture threshold', () => {
    expect(gpsQuality(null, false)).toBe('missing');
    expect(gpsQuality(GPS_MAX_ACCURACY_M, true)).toBe('precise');
    expect(gpsQuality(GPS_MAX_ACCURACY_M + 1, true)).toBe('imprecise');
    expect(gpsQuality(null, true)).toBe('imprecise');
  });

  it('counts live photos only (signature file excluded)', () => {
    expect(livePhotoCount([{ kind: 'photo' }, { kind: 'signature' }], 9)).toBe(1);
    expect(livePhotoCount(undefined, 2)).toBe(2);
  });

  it('translates every M3 error code and the evidence strings in es/fr/en', () => {
    const m3 = ['PHOTO_REQUIRED', 'EVIDENCE_URL_NOT_ALLOWED', 'STORAGE_UNAVAILABLE', 'EVIDENCE_NOT_AN_IMAGE'];
    for (const code of m3) expect(FIELD_ERROR_CODES).toContain(code);
    for (const loc of [es, fr, en] as unknown as Record<string, Record<string, string>>[]) {
      for (const code of FIELD_ERROR_CODES) expect(loc.fieldErrors[code]).toBeTruthy();
      for (const k of ['photoRequired', 'takePhoto', 'gpsRecapture', 'gpsImprecise', 'offSite', 'distance', 'uploadFailed']) {
        expect(loc.evidence[k]).toBeTruthy();
      }
    }
  });
});
