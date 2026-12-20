/**
 * Mission itinerary (M7) and push deep links aligned with the backend types.
 */
import { itineraryProgress, nextTarget, orderTargets, targetRoute } from '../services/itinerary-utils';
import type { MissionTarget } from '../types/inspection.types';

jest.mock('expo-notifications', () => ({ setNotificationHandler: jest.fn() }), { virtual: true });
jest.mock('expo-device', () => ({}), { virtual: true });
jest.mock('expo-constants', () => ({}), { virtual: true });
jest.mock('@core/api/client', () => ({ apiPost: jest.fn() }));

const t = (over: Partial<MissionTarget>): MissionTarget => ({
  id: 'x', license_id: 'L', company_id: 'C', company_name: 'Bar & Co', company_nif: null,
  address: null, city_name: null, zone_code: null, license_status: 'open', agent_id: 'a',
  agent_name: null, planned_order: 1, status: 'planned', inspection_id: null, risk_score: 40,
  risk_level: 'medium', risk_reasons: [], carried_over: false, visited_at: null, ...over,
});

describe('itinerary utils', () => {
  const items = [
    t({ id: '1', planned_order: 3 }),
    t({ id: '2', planned_order: 1, status: 'visited', inspection_id: 'i2' }),
    t({ id: '3', planned_order: 2 }),
    t({ id: '4', planned_order: 4, status: 'missed' }),
  ];

  it('orders planned first by planned order, then visited, then missed', () => {
    expect(orderTargets(items).map((i) => i.id)).toEqual(['3', '1', '2', '4']);
  });

  it('next target is the first planned one', () => {
    expect(nextTarget(items)?.id).toBe('3');
    expect(nextTarget([t({ status: 'visited' })])).toBeUndefined();
  });

  it('routes to the inspection, or to a pre-filled creation with the mission', () => {
    expect(targetRoute(items[1], 'm1')).toBe('/inspection/i2');
    const route = targetRoute(items[0], 'm1');
    expect(route.startsWith('/inspection/create?')).toBe(true);
    const q = new URLSearchParams(route.split('?')[1]);
    expect(q.get('license_id')).toBe('L');
    expect(q.get('mission_id')).toBe('m1');
    expect(q.get('company_name')).toBe('Bar & Co'); // encoded, not split on '&'
  });

  it('progress is the visited share', () => {
    expect(itineraryProgress(items)).toBe(0.25);
    expect(itineraryProgress([])).toBe(0);
  });
});

describe('push deep links follow the backend push types', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { parseNotificationDeepLink } = require('@modules/notifications/services/push-service');

  it.each(['MISSION_AGENT_ASSIGNED', 'MISSION_STARTED', 'MISSION_REMINDER'])(
    '%s opens the agent itinerary',
    (type) => {
      expect(parseNotificationDeepLink({ type, mission_id: 'm1' })).toBe('/mission/m1');
    },
  );

  it('supervisor events', () => {
    expect(parseNotificationDeepLink({ type: 'MISSION_COMPLETED', mission_id: 'm1' })).toBe(
      '/supervisor/missions/m1',
    );
    expect(parseNotificationDeepLink({ type: 'FIELD_PLAN_DRAFT_READY' })).toBe('/supervisor/missions');
    expect(parseNotificationDeepLink({ type: 'MISSION_CANCELLED', mission_id: 'm1' })).toBe('/');
  });
});
