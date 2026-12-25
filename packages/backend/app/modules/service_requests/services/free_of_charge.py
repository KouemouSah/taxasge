"""Is a request free of charge? Positive, fail-closed signal.

A free request skips the payment and goes straight to review (POST /submit
from DRAFT, free batches), so "free" must never be inferred from a computed
total of 0: tariff_service.calculate returns 0 for a missing tariff or a
calculation error, and TariffConfig.get_amount returns 0 for a missing key.
Free means a tariff explicitly configured at 0:

* DB-driven (generic) workflow, or a code no longer in the registry: the
  effective workflow_tariffs row is FIXED with amount 0 and the total with
  supplements is 0 (request_transitions.zero_fixed_tariff).
* Predefined workflow: the code config is FIXED, has no supplements, sets the
  requested solicitud type explicitly to 0 (every amount for a renewal, whose
  key depends on the motive) and the workflow does not override the tariff
  computation (an override may price from the file's data).

Anything else (unknown solicitud type, PERCENTAGE/RBC/NOTA_INGRESO tariffs,
overrides) is "paid": the request goes through prepare-payment and the
payment, which price it properly.
"""
from typing import Optional

import asyncpg

from ..models.enums import SolicitudType, TariffType
from ..workflows.workflow_interface import PredefinedWorkflow


def _predefined_is_free(workflow, solicitud: SolicitudType) -> bool:
    cls = type(workflow)
    if (cls.get_tariff is not PredefinedWorkflow.get_tariff
            or cls.get_tariff_breakdown is not PredefinedWorkflow.get_tariff_breakdown):
        return False
    config = getattr(workflow, "_tariff_config", None)
    if config is None or config.tariff_type != TariffType.FIXED or config.supplements:
        return False
    amounts = config.fixed_amounts or {}
    if amounts.get(solicitud.value.upper()) != 0:
        return False
    if solicitud == SolicitudType.RENOVACION and any(v != 0 for v in amounts.values()):
        return False
    return True


async def is_free_of_charge(
    conn: asyncpg.Connection, workflow_code: Optional[str], solicitud_type: Optional[str]
) -> bool:
    if not workflow_code:
        return False
    try:
        solicitud = SolicitudType((solicitud_type or "expedicion").lower())
    except ValueError:
        return False
    from . import request_transitions as transitions
    from .workflow_engine import workflow_engine

    workflow = workflow_engine.get_workflow_by_string(workflow_code)
    if workflow is None or getattr(workflow, "is_generic", False):
        return await transitions.zero_fixed_tariff(conn, workflow_code, solicitud.value)
    return _predefined_is_free(workflow, solicitud)


__all__ = ["is_free_of_charge"]
