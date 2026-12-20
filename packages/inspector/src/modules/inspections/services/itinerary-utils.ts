/**
 * Mission itinerary helpers (phase M7) — pure, unit-tested.
 */
import type { MissionTarget } from '@modules/inspections/types/inspection.types';

/** Planned companies first (in order), then visited, then missed. */
export function orderTargets(items: MissionTarget[]): MissionTarget[] {
  const rank: Record<string, number> = { planned: 0, visited: 1, missed: 2, replanned: 2 };
  return [...items].sort(
    (a, b) => (rank[a.status] ?? 3) - (rank[b.status] ?? 3) || a.planned_order - b.planned_order,
  );
}

/** The next company to control: first planned one by planned order. */
export function nextTarget(items: MissionTarget[]): MissionTarget | undefined {
  return items
    .filter((t) => t.status === 'planned')
    .sort((a, b) => a.planned_order - b.planned_order)[0];
}

/**
 * Where tapping a company leads: its inspection once one exists (open or
 * done), else a new inspection pre-filled with the licence and the mission.
 */
export function targetRoute(target: MissionTarget, missionId: string): string {
  if (target.inspection_id) return `/inspection/${target.inspection_id}`;
  const q = new URLSearchParams({
    license_id: target.license_id,
    company_id: target.company_id,
    company_name: target.company_name,
    mission_id: missionId,
  });
  return `/inspection/create?${q.toString()}`;
}

/** Visited share of the itinerary, 0..1. */
export function itineraryProgress(items: MissionTarget[]): number {
  if (!items.length) return 0;
  return items.filter((t) => t.status === 'visited').length / items.length;
}
