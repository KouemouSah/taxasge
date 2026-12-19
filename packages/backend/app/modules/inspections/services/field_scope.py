"""Field operations scope — one rule for missions, inspections, seals and
field cash (phase M1).

Who sees / acts on what:
- Entity: always the agent's own entity.
- Site: city-scoped entities (AYUNTAMIENTO, CAMARA_COMERCIO) are municipal
  jurisdictions — always bound to their own site. National entities are
  bound to their own site, except main-office supervisors who oversee all
  sites (same rule as resolve_inspector_context.has_global_scope).
- Jurisdiction (licences): municipal agents only act on licences of their
  own city; national agents act anywhere but only on obligations of their
  own entity (fee_type/ministry scope of OmsAgentService).

Errors carry a stable code and es/fr/en messages. Routes turn them into
HTTP responses with ``to_http`` (403 scope, 409 conflict, 422 rule).
"""

from typing import Dict, Optional
from uuid import UUID

from fastapi import HTTPException

CITY_SCOPED_ENTITIES = frozenset({"AYUNTAMIENTO", "CAMARA_COMERCIO"})


# code → (es, fr, en)
FIELD_ERROR_MESSAGES: Dict[str, tuple] = {
    "OTHER_ENTITY": (
        "Este recurso pertenece a otra entidad.",
        "Cette ressource appartient à une autre entité.",
        "This resource belongs to another entity.",
    ),
    "OTHER_SITE": (
        "Este recurso pertenece a otra sede.",
        "Cette ressource appartient à un autre site.",
        "This resource belongs to another site.",
    ),
    "OUT_OF_JURISDICTION": (
        "La licencia no pertenece a la ciudad de su entidad.",
        "La licence ne relève pas de la ville de votre entité.",
        "The licence is outside your entity's city.",
    ),
    "MISSION_NOT_FOUND": (
        "Misión no encontrada.",
        "Mission introuvable.",
        "Mission not found.",
    ),
    "MISSION_NOT_ASSIGNED": (
        "No está asignado a esta misión.",
        "Vous n'êtes pas affecté à cette mission.",
        "You are not assigned to this mission.",
    ),
    "MISSION_NOT_ACTIVE": (
        "La misión no está planificada ni en curso hoy.",
        "La mission n'est ni planifiée ni en cours aujourd'hui.",
        "The mission is not planned or in progress today.",
    ),
    "MISSION_COMPLETE_VIA_ENDPOINT": (
        "Use la acción «Completar misión» para cerrar una misión.",
        "Utilisez l'action « Terminer la mission » pour clôturer une mission.",
        "Use the 'Complete mission' action to close a mission.",
    ),
    "AGENT_PROFILE_MISMATCH": (
        "El perfil indicado no corresponde al agente.",
        "Le profil indiqué ne correspond pas à l'agent.",
        "The given profile does not belong to the agent.",
    ),
    "FIELD_METHOD_NOT_ALLOWED": (
        "En el terreno solo se cobra en efectivo. Para pagar con Mobile Money, "
        "el ciudadano debe pagar en línea desde su cuenta Facil.",
        "Sur le terrain, seul l'encaissement en espèces est autorisé. Pour payer "
        "par Mobile Money, le citoyen doit payer en ligne depuis son compte Facil.",
        "Only cash can be collected in the field. To pay by Mobile Money, the "
        "citizen must pay online from their Facil account.",
    ),
    "PAYMENT_ALREADY_COLLECTED": (
        "Ya se cobró un pago en esta inspección.",
        "Un paiement a déjà été encaissé pour cette inspection.",
        "A payment was already collected for this inspection.",
    ),
    "OBLIGATIONS_CHANGED": (
        "Las obligaciones cambiaron mientras tanto (otro pago en curso). "
        "Actualice la licencia y vuelva a intentarlo.",
        "Les obligations ont changé entre-temps (autre paiement en cours). "
        "Actualisez la licence et réessayez.",
        "The obligations changed meanwhile (another payment in progress). "
        "Refresh the licence and try again.",
    ),
    "OBLIGATIONS_OUT_OF_SCOPE": (
        "Algunas obligaciones no corresponden a su entidad.",
        "Certaines obligations ne relèvent pas de votre entité.",
        "Some obligations do not belong to your entity.",
    ),
    "INSTALMENT_PLAN_ACTIVE": (
        "Estas obligaciones están en un plan de pagos: se pagan por tramos en línea "
        "o en una ventanilla del Tesoro.",
        "Ces obligations sont dans un échéancier : elles se paient par tranches en "
        "ligne ou à un guichet du Trésor.",
        "These obligations are in an instalment plan: they are paid by tranches "
        "online or at a Treasury counter.",
    ),
    "SEAL_NOT_PENDING": (
        "La propuesta de precinto ya fue tratada.",
        "La proposition de scellé a déjà été traitée.",
        "The seal proposal was already handled.",
    ),
    "SEAL_SELF_APPROVAL": (
        "No puede decidir sobre un precinto que usted propuso.",
        "Vous ne pouvez pas statuer sur un scellé que vous avez proposé.",
        "You cannot decide on a seal you proposed.",
    ),
    "SEAL_MED_REQUIRED": (
        "Precinto por impago: se requiere un requerimiento vencido de esta "
        "inspección con obligaciones aún impagas.",
        "Scellé pour non-paiement : une mise en demeure expirée de cette inspection, "
        "avec des obligations toujours impayées, est requise.",
        "Seal for non-payment: an expired formal notice of this inspection with "
        "still unpaid obligations is required.",
    ),
    "INSPECTION_NOT_FOUND": (
        "Inspección no encontrada.",
        "Inspection introuvable.",
        "Inspection not found.",
    ),
    "INSPECTION_NOT_OWNER": (
        "Solo el agente de la inspección o un supervisor puede hacer esto.",
        "Seul l'agent de l'inspection ou un superviseur peut faire cela.",
        "Only the inspection's agent or a supervisor can do this.",
    ),
    "INSPECTION_NOT_CANCELLABLE": (
        "Esta inspección ya no se puede anular (cerrada, anulada o precinto en curso).",
        "Cette inspection ne peut plus être annulée (clôturée, annulée ou scellé en cours).",
        "This inspection can no longer be cancelled (closed, cancelled or seal in progress).",
    ),
    "INSPECTION_HAS_PAYMENT": (
        "Hay un cobro de campo en curso en esta inspección: no se puede anular.",
        "Un encaissement terrain est en cours sur cette inspection : annulation impossible.",
        "A field collection is in progress on this inspection: it cannot be cancelled.",
    ),
    "INSPECTION_CANCEL_SUPERVISOR": (
        "Tras un requerimiento, solo un supervisor puede anular la inspección.",
        "Après une mise en demeure, seul un superviseur peut annuler l'inspection.",
        "After a formal notice, only a supervisor can cancel the inspection.",
    ),
    "REASON_REQUIRED": (
        "Indique un motivo (al menos 10 caracteres).",
        "Indiquez un motif (au moins 10 caractères).",
        "Give a reason (at least 10 characters).",
    ),
    "MISSION_OPEN_INSPECTIONS": (
        "Hay inspecciones aún en curso en esta misión. Ciérrelas o anúlelas, "
        "o fuerce el cierre indicando un motivo.",
        "Des inspections sont encore en cours dans cette mission. Clôturez-les ou "
        "annulez-les, ou forcez la clôture en indiquant un motif.",
        "Inspections are still in progress in this mission. Close or cancel them, "
        "or force the completion with a reason.",
    ),
    "MISSION_NOT_IN_PROGRESS": (
        "La misión no está en curso.",
        "La mission n'est pas en cours.",
        "The mission is not in progress.",
    ),
    "AGENT_STATUS_TRANSITION": (
        "Cambio de estado no permitido para su participación en la misión.",
        "Changement de statut non autorisé pour votre participation à la mission.",
        "Status change not allowed for your participation in the mission.",
    ),
    "SEAL_NOT_APPLIED": (
        "No hay precinto aplicado que levantar en esta inspección.",
        "Aucun scellé appliqué à lever sur cette inspection.",
        "There is no applied seal to lift on this inspection.",
    ),
    "SEAL_LIFT_REASON_REQUIRED": (
        "El requerimiento no está saldado: para levantar el precinto indique la "
        "justificación (al menos 10 caracteres).",
        "La mise en demeure n'est pas soldée : pour lever le scellé, indiquez la "
        "justification (au moins 10 caractères).",
        "The formal notice is not settled: give the justification to lift the "
        "seal (at least 10 characters).",
    ),
    "MISSION_FIELD_CASH_UNREMITTED": (
        "Hay efectivo cobrado en esta misión que aún no se entregó. Los "
        "inspectores deben remitir su caja antes del cierre.",
        "Des espèces encaissées pendant cette mission n'ont pas encore été "
        "remises. Les inspecteurs doivent remettre leur caisse avant la clôture.",
        "Cash collected during this mission has not been handed over yet. "
        "Inspectors must remit their cash before completion.",
    ),
    "MED_SETTLED": (
        "El requerimiento ya fue saldado por el pago de la empresa.",
        "La mise en demeure a déjà été soldée par le paiement de l'entreprise.",
        "The formal notice was already settled by the company's payment.",
    ),
}


class FieldError(ValueError):
    """Business rule refused (422 unless a subclass says otherwise)."""

    status_code = 422

    def __init__(self, code: str, message: Optional[str] = None,
                 extra: Optional[Dict] = None):
        self.code = code
        self.extra = extra or {}
        es = FIELD_ERROR_MESSAGES.get(code, (code,))[0]
        super().__init__(message or es)


class FieldScopeError(FieldError):
    """Caller acts outside its entity / site / jurisdiction."""

    status_code = 403


class FieldConflictError(FieldError):
    """State changed concurrently or the action was already done."""

    status_code = 409


def error_detail(code: str, message: Optional[str] = None, lang: str = "es") -> Dict:
    msgs = FIELD_ERROR_MESSAGES.get(code)
    if not msgs:
        return {"detail": message or code, "error_code": code}
    es, fr, en = msgs
    chosen = {"fr": fr, "en": en}.get((lang or "es")[:2], es)
    return {
        "detail": chosen,
        "error_code": code,
        "message_es": es, "message_fr": fr, "message_en": en,
    }


def to_http(exc: ValueError, lang: str = "es") -> HTTPException:
    """FieldError → coded, translated response; plain ValueError → 422 text."""
    if isinstance(exc, FieldError):
        detail = error_detail(exc.code, str(exc), lang)
        if getattr(exc, "extra", None):
            detail.update(exc.extra)
        return HTTPException(status_code=exc.status_code, detail=detail)
    return HTTPException(status_code=422, detail=str(exc))


def user_lang(current_user) -> str:
    return str(getattr(current_user, "preferred_language", None) or "es")[:2]


# ------------------------------------------------------------------ scope

def is_city_scoped(ctx: Dict) -> bool:
    return (ctx.get("entity_code") or "") in CITY_SCOPED_ENTITIES


def is_site_bound(ctx: Dict) -> bool:
    """True when the caller only sees its own site: everyone except a
    main-office supervisor of a national entity."""
    if is_city_scoped(ctx):
        return True
    return not (ctx.get("is_main_office") and ctx.get("is_supervisor"))


def location_filter(ctx: Dict, requested: Optional[UUID] = None) -> Optional[UUID]:
    """Site filter to apply to a listing. A site-bound caller asking for
    another site is refused (never silently widened)."""
    if is_site_bound(ctx):
        own = ctx.get("entity_location_id")
        if requested and str(requested) != str(own):
            raise FieldScopeError("OTHER_SITE")
        return own
    return requested


def ensure_in_scope(ctx: Dict, entity_id, entity_location_id) -> None:
    """The resource (mission, inspection, payment…) is in the caller's
    entity and, for a site-bound caller, in the caller's site."""
    if str(entity_id) != str(ctx.get("entity_id")):
        raise FieldScopeError("OTHER_ENTITY")
    if is_site_bound(ctx) and str(entity_location_id) != str(ctx.get("entity_location_id")):
        raise FieldScopeError("OTHER_SITE")


def ensure_jurisdiction(ctx: Dict, licence_city_id) -> None:
    """Municipal entities only act on licences of their own city."""
    if is_city_scoped(ctx) and str(licence_city_id) != str(ctx.get("city_id")):
        raise FieldScopeError("OUT_OF_JURISDICTION")
