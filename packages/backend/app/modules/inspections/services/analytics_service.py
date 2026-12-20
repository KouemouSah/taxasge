"""Analytics Service — Business logic for inspection analytics.

Enforces supervisor authorization, default date ranges, and IDOR protection.
Delegates all data access to AnalyticsRepository.

Scope (M6): entity AND site — field_scope.location_filter. A site-bound
supervisor only sees their own site (asking for another site is refused);
a main-office supervisor of a national entity sees every site or filters
one. It used to filter by the site's CITY (queue_city_id), which leaked the
other sites of the same city and ignored the site entirely in the zone,
comparison and priority views.
"""

import logging
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from app.modules.inspections.repositories.analytics_repository import (
    AnalyticsRepository,
)
from app.modules.inspections.services.field_scope import (
    FieldScopeError,
    ensure_in_scope,
    location_filter,
)
from app.modules.inspections.services.inspection_service import (
    InspectionService,
)

logger = logging.getLogger(__name__)

# Default analytics window: last 30 days
DEFAULT_LOOKBACK_DAYS = 30


class AnalyticsService:
    """Business logic for inspection analytics (supervisor-only)."""

    # ============================================================
    # HELPERS
    # ============================================================

    @staticmethod
    def _default_dates(
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> Tuple[date, date]:
        """Apply default date range: last 30 days if not specified."""
        dt_to = date_to or date.today()
        dt_from = date_from or (dt_to - timedelta(days=DEFAULT_LOOKBACK_DAYS))
        return dt_from, dt_to

    @staticmethod
    async def _resolve_supervisor_context(conn, user_id: UUID) -> Dict:
        """Resolve and enforce supervisor role (403 SUPERVISOR_ONLY)."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)
        if not ctx["is_supervisor"]:
            raise FieldScopeError("SUPERVISOR_ONLY")
        return ctx

    @staticmethod
    async def _ensure_agent_in_scope(conn, ctx: Dict, agent_id: UUID) -> None:
        """IDOR: the agent belongs to the caller's entity and, for a
        site-bound caller, to the caller's site."""
        row = await conn.fetchrow("""
            SELECT ap.entity_id, ap.entity_location_id
            FROM agent_profiles ap
            WHERE ap.user_id = $1 AND ap.is_active = true
        """, agent_id)
        if not row:
            raise ValueError(f"Agent {agent_id} not found or inactive")
        ensure_in_scope(ctx, row["entity_id"], row["entity_location_id"])

    # ============================================================
    # AGENT PERFORMANCE
    # ============================================================

    @staticmethod
    async def get_agent_performance(
        conn, user_id: UUID,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        page: int = 1, page_size: int = 50,
        location_id: Optional[UUID] = None,
    ) -> Dict:
        """Get paginated agent performance metrics for supervisor's scope.

        Returns: {items, total, period_start, period_end}
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx, location_id)
        dt_from, dt_to = AnalyticsService._default_dates(date_from, date_to)

        items, total = await AnalyticsRepository.get_agent_performance(
            conn, ctx["entity_id"], dt_from, dt_to, page, page_size,
            location_id=loc,
        )

        return {
            "items": items,
            "total": total,
            "period_start": dt_from,
            "period_end": dt_to,
        }

    # ============================================================
    # AGENT DETAIL
    # ============================================================

    @staticmethod
    async def get_agent_detail(
        conn, user_id: UUID, agent_id: UUID,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> Dict:
        """Get detailed performance for a single agent.

        IDOR protection: the agent is in the caller's entity and site.
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx)
        dt_from, dt_to = AnalyticsService._default_dates(date_from, date_to)

        await AnalyticsService._ensure_agent_in_scope(conn, ctx, agent_id)

        result = await AnalyticsRepository.get_agent_detail(
            conn, agent_id, ctx["entity_id"], dt_from, dt_to, location_id=loc,
        )

        return result

    # ============================================================
    # ZONE ANALYTICS
    # ============================================================

    @staticmethod
    async def get_zone_analytics(
        conn, user_id: UUID,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        location_id: Optional[UUID] = None,
    ) -> Dict:
        """Get zone-level analytics with coverage summary.

        Returns: {items, total_zones, covered_zones, stale_zones}
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx, location_id)
        dt_from, dt_to = AnalyticsService._default_dates(date_from, date_to)

        items = await AnalyticsRepository.get_zone_analytics(
            conn, ctx["entity_id"], dt_from, dt_to, location_id=loc,
        )

        # Compute summary totals
        total_zones = len(items)
        covered_zones = sum(
            1 for z in items if z.get("coverage_status") == "ok"
        )
        stale_zones = sum(
            1 for z in items
            if z.get("coverage_status") in ("warning", "critical")
        )

        return {
            "items": items,
            "total_zones": total_zones,
            "covered_zones": covered_zones,
            "stale_zones": stale_zones,
        }

    # ============================================================
    # TRENDS
    # ============================================================

    @staticmethod
    async def get_trends(
        conn, user_id: UUID,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        granularity: str = "weekly",
        location_id: Optional[UUID] = None,
    ) -> Dict:
        """Get time series trend data for supervisor's scope.

        Returns: {data, granularity, date_from, date_to}
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx, location_id)
        dt_from, dt_to = AnalyticsService._default_dates(date_from, date_to)

        valid_granularities = ("daily", "weekly", "monthly")
        if granularity not in valid_granularities:
            raise ValueError(
                f"Invalid granularity '{granularity}'. "
                f"Must be one of: {', '.join(valid_granularities)}"
            )

        data = await AnalyticsRepository.get_trends(
            conn, ctx["entity_id"], dt_from, dt_to, granularity,
            location_id=loc,
        )

        return {
            "data": data,
            "granularity": granularity,
            "date_from": dt_from,
            "date_to": dt_to,
        }

    # ============================================================
    # COMPARISON
    # ============================================================

    @staticmethod
    async def get_comparison(
        conn, user_id: UUID,
        compare_type: str, ids: List[str],
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> Dict:
        """Compare two agents, zones, or time periods side by side.

        Returns: {compare_type, items, date_from, date_to}
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx)
        dt_from, dt_to = AnalyticsService._default_dates(date_from, date_to)

        valid_types = ("agents", "zones", "periods")
        if compare_type not in valid_types:
            raise ValueError(
                f"Invalid compare_type '{compare_type}'. "
                f"Must be one of: {', '.join(valid_types)}"
            )

        if len(ids) != 2:
            raise ValueError("Exactly 2 IDs are required for comparison")

        # A01/IDOR: for an agent comparison both agents are in the caller's
        # entity and site; every comparison is restricted to the site.
        if compare_type == "agents":
            for agent_id_str in ids:
                try:
                    aid = UUID(agent_id_str)
                except ValueError:
                    raise ValueError(f"Invalid agent UUID: {agent_id_str}")
                await AnalyticsService._ensure_agent_in_scope(conn, ctx, aid)
        elif compare_type == "zones":
            for zone_id_str in ids:
                try:
                    UUID(zone_id_str)
                except ValueError:
                    raise ValueError(f"Invalid zone UUID: {zone_id_str}")
        else:
            for d in ids:
                try:
                    date.fromisoformat(d)
                except ValueError:
                    raise ValueError(f"Invalid date: {d}")

        items = await AnalyticsRepository.get_comparison(
            conn, ctx["entity_id"], compare_type, ids, dt_from, dt_to,
            location_id=loc,
        )

        return {
            "compare_type": compare_type,
            "items": items,
            "date_from": dt_from,
            "date_to": dt_to,
        }

    # ============================================================
    # PRIORITY ZONES
    # ============================================================

    @staticmethod
    async def get_priority_zones(
        conn, user_id: UUID, limit: int = 20,
        location_id: Optional[UUID] = None,
    ) -> Dict:
        """Get zones ranked by inspection priority score.

        Returns: {items, total}
        """
        ctx = await AnalyticsService._resolve_supervisor_context(conn, user_id)
        loc = location_filter(ctx, location_id)

        # Clamp limit to reasonable range
        limit = max(1, min(limit, 100))

        from app.modules.inspections.services.field_planning_service import (
            FieldPlanningService,
        )
        fee_types = await FieldPlanningService.entity_fee_types(
            conn, ctx.get("entity_code") or "",
        )

        items = await AnalyticsRepository.get_priority_zones(
            conn, ctx["entity_id"], limit, location_id=loc, fee_types=fee_types,
        )

        return {
            "items": items,
            "total": len(items),
        }
