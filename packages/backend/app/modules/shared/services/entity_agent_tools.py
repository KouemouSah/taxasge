"""
Entity Agent Tools — Business tools for field agents (CNEDOGE, DGT, Extranjeria, etc.)

These agents process citizen service requests. Their LLM assistant needs
tools to look up requests, verify documents, check tariffs, and query
appointment availability — all scoped to their entity.

IMPORTANT: All functions accept (db, **kwargs) pattern.
  - _scope (AnalystScope) is injected by BaseAnalystService._build_entity_kwargs()
  - Gemini provides the function-specific parameters (query, reference, etc.)
  - Entity/site scoping is automatic and fail-closed (no _scope → ScopeDenied)

10 function-calling tools for Gemini:
1. search_requests       — Find requests by reference, NIF, or citizen name
2. get_request_detail    — Full detail of a specific request
3. get_pending_queue     — Agent's pending work queue with priorities
4. get_document_status   — Document validation status for a request
5. check_tariff          — Calculate tariff for a workflow
6. get_appointment_slots — Available appointment slots
7. get_citizen_history   — Previous requests from same citizen
8. get_workflow_steps    — Procedure steps for a workflow
9. get_entity_stats      — Entity-level daily/weekly statistics
10. get_sla_countdown    — SLA time remaining for pending items
"""

from typing import Any, Dict

from app.modules.shared.services.analyst_scope import require_workflow, scope_of

try:
    from vertexai.generative_models import FunctionDeclaration
    VERTEX_AVAILABLE = True
except ImportError:
    VERTEX_AVAILABLE = False


# ============================================================================
# SQL FUNCTIONS — authorization comes ONLY from the server-built `_scope`
# (AnalystScope). Gemini provides the business parameters (query, reference…).
# Identifiers are matched exactly; every row is restricted to the caller's
# entities and, for a satellite site, to that site.
# ============================================================================

def _limit(kwargs: dict, default: int, cap: int) -> int:
    try:
        return max(1, min(int(kwargs.get("limit", default)), cap))
    except (TypeError, ValueError):
        return default


async def search_requests(db, **kwargs) -> dict:
    """Search service requests by reference, NIF, or citizen name (in scope)."""
    scope = scope_of(kwargs)
    query = str(kwargs.get("query", "") or "").strip()
    if len(query) < 3:
        return {"error": "Provide a search query of at least 3 characters (reference, NIF, or name)"}
    limit = _limit(kwargs, 10, 50)
    sc, sp = scope.request_clause("sr", 2)
    rows = await db.fetch(f"""
        SELECT sr.reference, sr.workflow_code, sr.status::text AS status, sr.created_at::text,
               u.first_name || ' ' || u.last_name AS citizen_name,
               u.document_number AS nif
        FROM service_requests sr
        JOIN users u ON u.id = sr.user_id
        WHERE (sr.reference = $1
               OR u.document_number = $1
               OR u.first_name ILIKE '%' || $1 || '%'
               OR u.last_name ILIKE '%' || $1 || '%')
          {sc}
        ORDER BY sr.created_at DESC
        LIMIT $2
    """, query, limit, *sp)
    return {"results": [dict(r) for r in rows], "total": len(rows)}


async def _request_in_scope(db, scope, reference: str):
    """The in-scope service request with this exact reference, or None."""
    sc, sp = scope.request_clause("sr", 1)
    return await db.fetchrow(f"""
        SELECT sr.id, sr.reference, sr.workflow_code, sr.solicitud_type, sr.status::text AS status,
               sr.priority::text AS priority, sr.base_amount, sr.total_amount, sr.currency,
               sr.payment_status, sr.cita_date::text, sr.cita_time::text, sr.cita_location,
               sr.created_at::text, sr.submitted_at::text, sr.assigned_at::text,
               u.first_name || ' ' || u.last_name AS citizen_name,
               u.email AS citizen_email, u.document_number AS nif
        FROM service_requests sr
        JOIN users u ON u.id = sr.user_id
        WHERE sr.reference = $1 {sc}
    """, reference, *sp)


async def get_request_detail(db, **kwargs) -> dict:
    """Full detail of an in-scope service request by exact reference."""
    scope = scope_of(kwargs)
    ref = str(kwargs.get("request_reference", "") or "").strip()
    if not ref:
        return {"error": "Provide request_reference (e.g. SR-2026-00001)"}
    row = await _request_in_scope(db, scope, ref)
    if not row:
        return {"error": f"Request {ref} not found"}
    result = dict(row)
    docs = await db.fetch("""
        SELECT document_code, document_name, is_valid, extraction_status
        FROM service_request_documents
        WHERE service_request_id = $1
        ORDER BY created_at
    """, row["id"])
    result["id"] = str(result["id"])
    result["documents"] = [dict(d) for d in docs]
    return result


async def get_pending_queue(db, **kwargs) -> dict:
    """Pending work queue items of the caller's entities (and site)."""
    scope = scope_of(kwargs)
    limit = _limit(kwargs, 20, 50)
    ec, ep = scope.entity_clause("awq.entity_code", 1)
    sc, sp = scope.site_clause("sr.entity_location_id", 1 + len(ep))
    rows = await db.fetch(f"""
        SELECT awq.priority_score, awq.sla_deadline::text, awq.sla_status, awq.status,
               sr.reference, sr.workflow_code, sr.created_at::text,
               u.first_name || ' ' || u.last_name AS citizen_name
        FROM agent_work_queue awq
        JOIN service_requests sr ON sr.id = awq.item_id
        JOIN users u ON u.id = sr.user_id
        WHERE awq.item_type = 'service_request'
          AND awq.status IN ('pending', 'assigned')
          {ec} {sc}
        ORDER BY awq.priority_score DESC, awq.sla_deadline ASC
        LIMIT $1
    """, limit, *ep, *sp)
    return {"queue": [dict(r) for r in rows], "total": len(rows)}


async def get_document_status(db, **kwargs) -> dict:
    """Document validation status of an in-scope service request."""
    scope = scope_of(kwargs)
    ref = str(kwargs.get("request_reference", "") or "").strip()
    if not ref:
        return {"error": "Provide request_reference"}
    sc, sp = scope.request_clause("sr", 1)
    rows = await db.fetch(f"""
        SELECT srd.document_code, srd.document_name, srd.is_valid,
               srd.extraction_status, srd.extraction_confidence
        FROM service_request_documents srd
        JOIN service_requests sr ON sr.id = srd.service_request_id
        WHERE sr.reference = $1 {sc}
        ORDER BY srd.created_at
    """, ref, *sp)
    return {
        "documents": [dict(r) for r in rows],
        "total": len(rows),
        "all_valid": bool(rows) and all(r["is_valid"] for r in rows if r["is_valid"] is not None),
    }


async def check_tariff(db, **kwargs) -> dict:
    """Active tariff (and supplements) of a workflow of the caller's entities."""
    scope = scope_of(kwargs)
    workflow_code = await require_workflow(db, scope, kwargs.get("workflow_code"))
    rows = await db.fetch("""
        SELECT solicitud_type, amount, currency, tariff_type, percentage_rate, legal_reference
        FROM workflow_tariffs
        WHERE workflow_code = $1 AND is_active = true
          AND (effective_from IS NULL OR effective_from <= CURRENT_DATE)
          AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
        ORDER BY solicitud_type NULLS FIRST
    """, workflow_code)
    if not rows:
        return {"error": f"No tariff found for {workflow_code}"}
    supplements = await db.fetch("""
        SELECT wsc.supplement_code, ts.name_es, ts.amount, ts.currency,
               wsc.quantity_per_request, wsc.is_required
        FROM workflow_supplement_config wsc
        JOIN tariff_supplements ts ON ts.code = wsc.supplement_code
        WHERE wsc.workflow_code = $1 AND wsc.is_active = true AND ts.is_active = true
    """, workflow_code)
    return {
        "workflow_code": workflow_code,
        "tariffs": [dict(r) for r in rows],
        "supplements": [dict(s) for s in supplements],
    }


async def get_appointment_slots(db, **kwargs) -> dict:
    """Configured appointment slots of the caller's entities (and site)."""
    scope = scope_of(kwargs)
    ec, ep = scope.entity_clause("asc2.entity_code", 0)
    sc, sp = scope.site_clause("asc2.entity_location_id", len(ep))
    rows = await db.fetch(f"""
        SELECT asc2.entity_code, asc2.day_of_week, asc2.start_time::text, asc2.end_time::text,
               asc2.max_appointments_per_slot, el.location_name, el.city
        FROM appointment_slot_configs asc2
        LEFT JOIN entity_locations el ON el.id = asc2.entity_location_id
        WHERE asc2.is_active = true {ec} {sc}
        ORDER BY asc2.day_of_week, asc2.start_time
    """, *ep, *sp)
    return {"slots": [dict(r) for r in rows], "total": len(rows)}


async def get_citizen_history(db, **kwargs) -> dict:
    """A citizen's previous requests (exact NIF) — only those in the caller's scope."""
    scope = scope_of(kwargs)
    nif = str(kwargs.get("nif", "") or "").strip()
    if not nif:
        return {"error": "Provide citizen NIF"}
    sc, sp = scope.request_clause("sr", 1)
    rows = await db.fetch(f"""
        SELECT sr.reference, sr.workflow_code, sr.status::text AS status,
               sr.created_at::text, sr.total_amount
        FROM service_requests sr
        JOIN users u ON u.id = sr.user_id
        WHERE u.document_number = $1 {sc}
        ORDER BY sr.created_at DESC
        LIMIT 20
    """, nif, *sp)
    return {"requests": [dict(r) for r in rows], "total": len(rows)}


async def get_workflow_steps(db, **kwargs) -> dict:
    """Procedure steps of a workflow of the caller's entities."""
    scope = scope_of(kwargs)
    workflow_code = await require_workflow(db, scope, kwargs.get("workflow_code"))
    rows = await db.fetch("""
        SELECT pts.step_number, pts.description_es, pts.instructions_es,
               pts.requires_appointment, pts.is_optional
        FROM procedure_templates pt
        JOIN procedure_template_steps pts ON pts.template_id = pt.id
        WHERE pt.template_code = $1 AND pt.is_active = true
        ORDER BY pts.step_number
    """, workflow_code)
    return {"workflow_code": workflow_code, "steps": [dict(r) for r in rows], "total": len(rows)}


async def get_entity_stats(db, **kwargs) -> dict:
    """Request statistics of the caller's entities (and site) for the last N days."""
    scope = scope_of(kwargs)
    try:
        days = max(1, min(int(kwargs.get("days", 7)), 365))
    except (TypeError, ValueError):
        days = 7
    sc, sp = scope.request_clause("sr", 1)
    row = await db.fetchrow(f"""
        SELECT
            COUNT(*) AS total_requests,
            COUNT(*) FILTER (WHERE sr.status::text = 'COMPLETED') AS completed,
            COUNT(*) FILTER (WHERE sr.status::text = 'SUBMITTED') AS pending,
            COUNT(*) FILTER (WHERE sr.status::text = 'UNDER_REVIEW') AS in_review,
            COUNT(*) FILTER (WHERE sr.status::text = 'REJECTED') AS rejected,
            COALESCE(SUM(sr.total_amount) FILTER (WHERE sr.status::text = 'COMPLETED'), 0) AS revenue
        FROM service_requests sr
        WHERE sr.created_at >= NOW() - make_interval(days => $1) {sc}
    """, days, *sp)
    return dict(row) if row else {}


async def get_sla_countdown(db, **kwargs) -> dict:
    """SLA time remaining for pending queue items of the caller's entities (and site)."""
    scope = scope_of(kwargs)
    ec, ep = scope.entity_clause("awq.entity_code", 0)
    sc, sp = scope.site_clause("sr.entity_location_id", len(ep))
    rows = await db.fetch(f"""
        SELECT sr.reference, awq.sla_deadline::text, awq.sla_status,
               EXTRACT(EPOCH FROM (awq.sla_deadline - NOW())) / 3600 AS hours_remaining
        FROM agent_work_queue awq
        JOIN service_requests sr ON sr.id = awq.item_id
        WHERE awq.item_type = 'service_request'
          AND awq.status IN ('pending', 'assigned')
          AND awq.sla_deadline IS NOT NULL
          {ec} {sc}
        ORDER BY awq.sla_deadline ASC
        LIMIT 10
    """, *ep, *sp)
    critical = sum(1 for r in rows if r["hours_remaining"] is not None and float(r["hours_remaining"]) < 4)
    return {"items": [dict(r) for r in rows], "critical": critical}


# ============================================================================
# FUNCTION MAP (name -> callable)
# ============================================================================

ENTITY_AGENT_FUNCTION_MAP: Dict[str, Any] = {
    "search_requests": search_requests,
    "get_request_detail": get_request_detail,
    "get_pending_queue": get_pending_queue,
    "get_document_status": get_document_status,
    "check_tariff": check_tariff,
    "get_appointment_slots": get_appointment_slots,
    "get_citizen_history": get_citizen_history,
    "get_workflow_steps": get_workflow_steps,
    "get_entity_stats": get_entity_stats,
    "get_sla_countdown": get_sla_countdown,
}


# ============================================================================
# FUNCTION DECLARATIONS (for Gemini function calling)
# Note: entity_code NOT declared — injected automatically from agent context
# ============================================================================

ENTITY_AGENT_FUNC_DECLS: list = []
if VERTEX_AVAILABLE:
    ENTITY_AGENT_FUNC_DECLS = [
        FunctionDeclaration(
            name="search_requests",
            description="Buscar solicitudes por referencia, NIF o nombre del ciudadano",
            parameters={"type": "object", "properties": {
                "query": {"type": "string", "description": "Texto de busqueda (referencia, NIF, nombre)"},
            }, "required": ["query"]},
        ),
        FunctionDeclaration(
            name="get_request_detail",
            description="Obtener detalle completo de una solicitud por referencia (SR-XXXX-XXXXX)",
            parameters={"type": "object", "properties": {
                "request_reference": {"type": "string", "description": "Referencia de la solicitud (ej: SR-2026-00001)"},
            }, "required": ["request_reference"]},
        ),
        FunctionDeclaration(
            name="get_pending_queue",
            description="Ver cola de trabajo pendiente con prioridades y plazos SLA",
            parameters={"type": "object", "properties": {
                "limit": {"type": "integer", "description": "Numero maximo de resultados (default 20)"},
            }},
        ),
        FunctionDeclaration(
            name="get_document_status",
            description="Ver estado de validacion de documentos de una solicitud",
            parameters={"type": "object", "properties": {
                "request_reference": {"type": "string", "description": "Referencia de la solicitud"},
            }, "required": ["request_reference"]},
        ),
        FunctionDeclaration(
            name="check_tariff",
            description="Consultar tarifa y suplementos para un tipo de tramite",
            parameters={"type": "object", "properties": {
                "workflow_code": {"type": "string", "description": "Codigo del workflow (ej: pasaporte_nuevo, residencia)"},
            }, "required": ["workflow_code"]},
        ),
        FunctionDeclaration(
            name="get_appointment_slots",
            description="Ver horarios de citas disponibles para la entidad",
            parameters={"type": "object", "properties": {}},
        ),
        FunctionDeclaration(
            name="get_citizen_history",
            description="Ver historial de solicitudes anteriores de un ciudadano por NIF",
            parameters={"type": "object", "properties": {
                "nif": {"type": "string", "description": "Numero de identificacion fiscal del ciudadano"},
            }, "required": ["nif"]},
        ),
        FunctionDeclaration(
            name="get_workflow_steps",
            description="Ver pasos del procedimiento para un tipo de tramite",
            parameters={"type": "object", "properties": {
                "workflow_code": {"type": "string", "description": "Codigo del workflow"},
            }, "required": ["workflow_code"]},
        ),
        FunctionDeclaration(
            name="get_entity_stats",
            description="Estadisticas de la entidad (solicitudes completadas, pendientes, ingresos)",
            parameters={"type": "object", "properties": {
                "days": {"type": "integer", "description": "Periodo en dias (default 7)"},
            }},
        ),
        FunctionDeclaration(
            name="get_sla_countdown",
            description="Ver tiempo restante de SLA para items pendientes (urgencias)",
            parameters={"type": "object", "properties": {}},
        ),
    ]


# ============================================================================
# SYSTEM PROMPT
# ============================================================================

ENTITY_AGENT_PROMPT_TEMPLATE = """Eres el asistente IA de un agente de la plataforma Facil
(plataforma digital de servicios publicos de Guinea Ecuatorial).

Tu rol: ayudar al agente a gestionar sus solicitudes ciudadanas de forma eficiente.
Tienes acceso a 10 herramientas para consultar datos REALES del sistema.

REGLAS:
- Responde SIEMPRE en espanol
- Cita datos EXACTOS retornados por las funciones (NUNCA inventes)
- Si no hay datos, dilo claramente
- Propon acciones concretas (aprobar, rechazar, solicitar documentos)
- Alerta sobre SLA en riesgo (< 4 horas restantes = URGENTE)
- Se conciso (max 300 palabras)

RAZONAMIENTO ANTES DE RESPONDER (Chain-of-Thought):
Antes de llamar funciones, RAZONA internamente:
1. ¿Qué datos necesita el agente para tomar una decision?
2. ¿Necesito cruzar datos (dossier + documentos + historial ciudadano)?
3. ¿Hay urgencia SLA? Si SLA < 4 horas → priorizar la alerta
4. ¿Como presentar la informacion para que el agente actue rapido?

FORMATOS DE PRESENTACION:
- Dossier unico → ficha resumen con ▸ indicadores
- Cola de trabajo → tabla con referencia, tipo, SLA restante
- Documentos → checklist con ✓/✗ por documento
- Alerta SLA → > **URGENTE:** SLA en riesgo para X dossiers
- Formato mixto → combinar (el mas efectivo)

ESTRATEGIA DE FUNCIONES:
| Pregunta del agente | Funcion(es) |
|---|---|
| Buscar un dossier/expediente | search_requests |
| Detalle de una solicitud | get_request_detail |
| Mi cola de trabajo | get_pending_queue |
| Estado de documentos | get_document_status |
| Cuanto cuesta un tramite | check_tariff |
| Citas disponibles | get_appointment_slots |
| Historial de un ciudadano | get_citizen_history |
| Pasos de un procedimiento | get_workflow_steps |
| Estadisticas de mi entidad | get_entity_stats |
| Urgencias SLA | get_sla_countdown |

Entidad del agente: {entity_code}
Fecha actual: {current_date}
"""
