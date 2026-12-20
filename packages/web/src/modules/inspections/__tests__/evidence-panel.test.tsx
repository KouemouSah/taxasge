/**
 * M3 field evidence viewer: ledger rows, off-site flag with justified
 * supervisor actions (note >= 10 chars enforced before any call).
 */
import { it, expect, jest, beforeEach, describe } from '@jest/globals';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { Inspection } from '../types';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
  useLocale: () => 'fr',
}));
const toast = jest.fn();
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast }) }));
const reviewOffSite = jest.fn<(id: string, note: string) => Promise<unknown>>();
const resetCompanyLocation = jest.fn<(id: string, reason: string) => Promise<unknown>>();
jest.mock('@/modules/inspections/services/api', () => ({
  inspectionApi: {
    reviewOffSite: (id: string, note: string) => reviewOffSite(id, note),
    resetCompanyLocation: (id: string, reason: string) => resetCompanyLocation(id, reason),
  },
}));

// Required after the mocks (imports are not hoisted below jest.mock here).
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { InspectionEvidencePanel, shortHash } = require('../components/InspectionEvidencePanel') as
  typeof import('../components/InspectionEvidencePanel');

const H = 'a'.repeat(58) + 'bcdef0';
const base = {
  id: 'insp-1', company_id: 'co-1', status: 'completed', distance_m: 312.4, off_site: true,
  off_site_reviewed_at: null, off_site_review_note: null,
  evidence: [
    { id: 'e1', kind: 'photo', sha256: H, original_sha256: H, mime_type: 'image/jpeg', size_bytes: 1000,
      width: 10, height: 10, exif_taken_at: null, exif_latitude: null, exif_longitude: null,
      exif_distance_m: 20.4, device_captured_at: null, server_received_at: '2026-12-20T09:00:00Z',
      url: 'https://storage.example/signed' },
    { id: 'e2', kind: 'signature', sha256: H, original_sha256: H, mime_type: 'image/png', size_bytes: 300,
      width: 10, height: 10, exif_taken_at: null, exif_latitude: null, exif_longitude: null,
      exif_distance_m: null, device_captured_at: null, server_received_at: '2026-12-20T09:01:00Z', url: null },
  ],
} as unknown as Inspection;

describe('InspectionEvidencePanel', () => {
  beforeEach(() => { reviewOffSite.mockReset(); resetCompanyLocation.mockReset(); toast.mockReset(); });

  it('shortens hashes and shows ledger rows, signature and off-site flag', () => {
    expect(shortHash(H)).toBe(`${H.slice(0, 12)}…${H.slice(-6)}`);
    expect(shortHash(null)).toBe('—');
    render(<InspectionEvidencePanel inspection={base} onChanged={jest.fn()} />);
    expect(screen.getByText('title (1)')).toBeTruthy();
    expect(screen.getAllByText(`SHA-256 ${shortHash(H)}`)).toHaveLength(2);
    expect(screen.getByText('offSite:{"distance":312}')).toBeTruthy();
    expect(screen.getByText('exifDistance:{"distance":20}')).toBeTruthy();
    const link = screen.getByRole('link');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('refuses a short justification without calling the API, then submits', async () => {
    const onChanged = jest.fn();
    reviewOffSite.mockResolvedValue({ id: 'insp-1' });
    render(<InspectionEvidencePanel inspection={base} onChanged={onChanged} />);
    fireEvent.click(screen.getAllByText('reviewAction')[0]);
    fireEvent.change(screen.getByLabelText('reason'), { target: { value: 'court' } });
    fireEvent.click(screen.getAllByText('reviewAction').at(-1)!);
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(reviewOffSite).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('reason'), { target: { value: 'Agent garé devant le marché, GPS dévié' } });
    fireEvent.click(screen.getAllByText('reviewAction').at(-1)!);
    await waitFor(() => expect(reviewOffSite).toHaveBeenCalledWith('insp-1', 'Agent garé devant le marché, GPS dévié'));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('hides the actions once reviewed', () => {
    render(<InspectionEvidencePanel inspection={{ ...base, off_site_reviewed_at: '2026-12-20T10:00:00Z', off_site_review_note: 'ok justifié' } as Inspection} onChanged={jest.fn()} />);
    expect(screen.queryByText('reviewAction')).toBeNull();
    expect(screen.queryByText('resetAction')).toBeNull();
  });

  it('shows a neutral distance badge when on site', () => {
    render(<InspectionEvidencePanel inspection={{ ...base, off_site: false, distance_m: 42 } as Inspection} onChanged={jest.fn()} />);
    expect(screen.getByText('distance:{"distance":42}')).toBeTruthy();
  });
});
