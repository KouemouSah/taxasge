/**
 * Phase L (L1 + L6): a processing mode locked by the year's first payment is
 * the only one offered; the new backend refusal codes have a recovery path;
 * 'paid' (payment attestation) is a distinct licence status from 'complete'.
 */
import { it, expect, jest } from '@jest/globals';
import { render, screen } from '@testing-library/react';
import { PaymentModeSwitcher } from '../components/PaymentModeSwitcher';
import { BUNDLE_ERROR_CATALOG } from '../constants/error-catalog';
import { LICENSE_STATUS_LABELS } from '@/types/commercial-license';

it('offers both modes while the licence has no payment', () => {
  render(<PaymentModeSwitcher value="per_line" onChange={jest.fn()} locale="fr" available={['per_line', 'consolidated']} />);
  expect(screen.getAllByRole('radio')).toHaveLength(2);
});

it('offers only the locked mode after the first payment of the year', () => {
  render(<PaymentModeSwitcher value="consolidated" onChange={jest.fn()} locale="fr" available={['consolidated']} />);
  const radios = screen.getAllByRole('radio');
  expect(radios).toHaveLength(1);
  expect(screen.getByText(/Mode B/)).toBeTruthy();
  expect(screen.queryByText(/Mode A/)).toBeNull();
});

it('falls back to both modes when the backend sends no list', () => {
  render(<PaymentModeSwitcher value="per_line" onChange={jest.fn()} locale="es" />);
  expect(screen.getAllByRole('radio')).toHaveLength(2);
});

it('maps the new refusal codes to a trilingual recovery path', () => {
  for (const code of ['PROCESSING_MODE_LOCKED', 'CONSOLIDATED_REQUIRES_ALL']) {
    const entry = BUNDLE_ERROR_CATALOG[code];
    expect(entry).toBeDefined();
    for (const lang of ['es', 'fr', 'en'] as const) {
      expect(entry.title[lang]).toBeTruthy();
      expect(entry.hint?.[lang]).toBeTruthy();
    }
  }
  expect(BUNDLE_ERROR_CATALOG.PROCESSING_MODE_LOCKED.cta).toBe('back');
  expect(BUNDLE_ERROR_CATALOG.CONSOLIDATED_REQUIRES_ALL.cta).toBe('inline');
});

it('labels paid (attestation) differently from complete (licence delivered)', () => {
  expect(LICENSE_STATUS_LABELS.paid.fr).not.toBe(LICENSE_STATUS_LABELS.complete.fr);
  expect(LICENSE_STATUS_LABELS.paid.es).toMatch(/tramitación/);
});
