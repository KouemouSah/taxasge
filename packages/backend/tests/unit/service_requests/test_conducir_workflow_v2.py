"""
Unit tests for ConducirWorkflow v2 (Option C - Dynamic Form Review Architecture)

Tests the migration from BaseWorkflow to PredefinedWorkflow architecture:
1. Workflow initialization and properties
2. form_review_1 and form_review_2 configuration
3. Conditional sections based on sub_type
4. Document requirements by type
5. Cross-validation rules
6. Tariff calculation

@date 2026-02-05
@migration Phase 5 - Conducir Workflow
"""
import pytest
from datetime import date, timedelta

from app.modules.service_requests.workflows.conducir_workflow import (
    ConducirWorkflow,
    LicenseClass,
    ApplicantType,
    DuplicadoMotivo,
    get_conducir_workflow
)
from uuid import uuid4

from app.modules.service_requests.workflows.workflow_interface import (
    DocumentConditionType,
    RenovacionMotivo,
    WorkflowContext,
    StepType,
)
from app.modules.service_requests.models.enums import (
    SolicitudType,
    WorkflowCode,
    WorkflowCategory,
    EntityCode,
)


def _ctx(sub_type=None, form_data=None, motivo=None, extracted=None):
    """WorkflowContext as the engine builds it (sub_type -> solicitud_type)."""
    solicitud_type, _ = ConducirWorkflow.SUBTYPE_TO_SOLICITUD_MOTIVO.get(
        sub_type, (SolicitudType.EXPEDICION, None)
    )
    return WorkflowContext(
        service_request_id=uuid4(),
        user_id=uuid4(),
        workflow_code=WorkflowCode.CONDUCIR_NUEVO,
        solicitud_type=solicitud_type,
        sub_type=sub_type,
        motivo=motivo,
        form_data=form_data or {},
        extracted_data=extracted or {},
    )


def _codes(reqs):
    return {r.document_code: r for r in reqs}


def _section(workflow, step_id, section_id):
    step = workflow.get_step_by_id(step_id)
    return next(s for s in step.config.get("sections", []) if s["id"] == section_id)


class TestConducirWorkflowV2Properties:
    """Test workflow properties are correctly defined."""

    def test_workflow_code(self):
        workflow = ConducirWorkflow()
        assert workflow.workflow_code == WorkflowCode.CONDUCIR_NUEVO

    def test_category(self):
        workflow = ConducirWorkflow()
        assert workflow.category == WorkflowCategory.CONDUCCION

    def test_entity_code(self):
        workflow = ConducirWorkflow()
        assert workflow.entity_code == EntityCode.DGT

    def test_service_name_es(self):
        workflow = ConducirWorkflow()
        assert workflow.service_name_es == "Solicitud de Certificado para Conducir"

    def test_allowed_solicitud_types(self):
        workflow = ConducirWorkflow()
        types = workflow.allowed_solicitud_types
        assert SolicitudType.EXPEDICION in types
        assert SolicitudType.RENOVACION in types
        assert SolicitudType.DUPLICADO in types

    def test_requires_appointment(self):
        workflow = ConducirWorkflow()
        assert workflow.requires_appointment is True

    def test_requires_agent_review(self):
        workflow = ConducirWorkflow()
        assert workflow.requires_agent_review is True

    def test_requires_nota_ingreso(self):
        workflow = ConducirWorkflow()
        assert workflow.requires_nota_ingreso is False


class TestConducirWorkflowV2Steps:
    """Test workflow steps are correctly defined."""

    EXPECTED_ORDER = [
        "select_type",
        "select_applicant_type",
        "select_classes",
        "select_motivo",
        "upload_documents",
        "form_review_1",
        "form_review_2",
        "form_review_3",
        "appointment",
        "payment",
        "confirmation",
    ]

    def test_total_steps(self):
        assert ConducirWorkflow().get_total_steps() == len(self.EXPECTED_ORDER)

    def test_form_review_steps_exist(self):
        workflow = ConducirWorkflow()
        for step_id in ("form_review_1", "form_review_2", "form_review_3"):
            step = workflow.get_step_by_id(step_id)
            assert step is not None, step_id
            assert step.step_type == StepType.FORM_REVIEW

    def test_step_order(self):
        """Appointment is booked before payment (slot confirmed first)."""
        step_ids = [s.step_id for s in ConducirWorkflow().get_steps()]
        assert step_ids == self.EXPECTED_ORDER


class TestFormReview1Config:
    """form_review_1: single 'datos_personales' section (merged in 8ea98bf17,
    aligned with the Pasaporte pattern)."""

    def test_single_personal_data_section(self):
        step = ConducirWorkflow().get_step_by_id("form_review_1")
        assert [s["id"] for s in step.config.get("sections", [])] == ["datos_personales"]

    def test_datos_personales_fields(self):
        section = _section(ConducirWorkflow(), "form_review_1", "datos_personales")
        field_keys = {f["key"] for f in section["fields"]}
        assert field_keys == {
            "tipo_identificacion", "numero_identificacion", "apellidos",
            "nombres", "fecha_nacimiento", "nacionalidad", "domicilio",
        }


class TestFormReview2Config:
    """form_review_2: request data (wizard selections)."""

    def test_single_request_section(self):
        step = ConducirWorkflow().get_step_by_id("form_review_2")
        assert [s["id"] for s in step.config.get("sections", [])] == ["solicitud"]

    def test_solicitud_fields(self):
        section = _section(ConducirWorkflow(), "form_review_2", "solicitud")
        field_keys = {f["key"] for f in section["fields"]}
        assert {"tipo_solicitud", "clases_solicitadas", "motivo_duplicado"} <= field_keys


class TestFormReview3Config:
    """form_review_3: sub-type specific sections, each shown conditionally."""

    def test_section_ids(self):
        step = ConducirWorkflow().get_step_by_id("form_review_3")
        assert [s["id"] for s in step.config.get("sections", [])] == [
            "certificado_actual", "permiso_extranjero", "aptitud_medica",
        ]

    def test_certificado_actual_condition(self):
        """certificado_actual only for RENOVACION/EXTENSION."""
        condition = _section(ConducirWorkflow(), "form_review_3", "certificado_actual")["condition"]
        assert {c["sub_type"] for c in condition["OR"]} == {"RENOVACION", "EXTENSION"}

    def test_permiso_extranjero_condition(self):
        """permiso_extranjero only for CANJE."""
        condition = _section(ConducirWorkflow(), "form_review_3", "permiso_extranjero")["condition"]
        assert condition == {"sub_type": "CANJE"}

    def test_aptitud_medica_condition(self):
        """aptitud_medica only for NUEVO/EXTENSION."""
        condition = _section(ConducirWorkflow(), "form_review_3", "aptitud_medica")["condition"]
        assert {c["sub_type"] for c in condition["OR"]} == {"NUEVO", "EXTENSION"}


class TestDocumentRequirements:
    """Document requirements by request type."""

    def _reqs(self, sub_type, motivo=None):
        workflow = ConducirWorkflow()
        ctx = _ctx(sub_type, form_data={"sub_type": sub_type}, motivo=motivo)
        return _codes(workflow.get_document_requirements(ctx.solicitud_type, context=ctx))

    def test_identity_document_depends_on_nationality(self):
        """DIP for nationals, residence permit for foreigners (filtered by
        condition_type downstream), plus the ID photo."""
        reqs = self._reqs("NUEVO")
        assert reqs["dip"].condition_type == DocumentConditionType.IS_NATIONAL
        assert reqs["permiso_residencia"].condition_type == DocumentConditionType.IS_FOREIGN
        assert reqs["photo_carnet"].is_required is True

    @pytest.mark.parametrize("sub_type", ["NUEVO", "EXTENSION"])
    def test_medical_certificate_optional(self, sub_type):
        """Listed but optional (78de191a5): the agent may request it later."""
        reqs = self._reqs(sub_type)
        assert reqs["certificado_medico"].is_required is False

    @pytest.mark.parametrize("sub_type", ["CANJE", "RENOVACION", "DUPLICADO"])
    def test_no_medical_certificate(self, sub_type):
        assert "certificado_medico" not in self._reqs(sub_type)

    def test_canje_requires_foreign_permit(self):
        reqs = self._reqs("CANJE")
        assert reqs["permiso_extranjero"].is_required is True
        assert "certificado_actual" not in reqs

    @pytest.mark.parametrize("sub_type", ["RENOVACION", "EXTENSION"])
    def test_current_certificate_required(self, sub_type):
        assert self._reqs(sub_type)["certificado_actual"].is_required is True

    @pytest.mark.parametrize("motivo", [RenovacionMotivo.PERDIDA, RenovacionMotivo.ROBO])
    def test_duplicado_lost_or_stolen_requires_denuncia(self, motivo):
        assert self._reqs("DUPLICADO", motivo=motivo)["denuncia"].is_required is True

    def test_duplicado_deterioro_no_denuncia(self):
        assert "denuncia" not in self._reqs("DUPLICADO", motivo=RenovacionMotivo.DETERIORO)


class TestTariffCalculation:
    """Tariff calculation (XAF)."""

    @pytest.mark.parametrize(
        "sub_type, amount",
        [("NUEVO", 30000), ("CANJE", 35000), ("RENOVACION", 25000), ("DUPLICADO", 20000)],
    )
    def test_fixed_tariffs(self, sub_type, amount):
        assert ConducirWorkflow().calculate_tariff(_ctx(sub_type)) == amount

    def test_extension_charges_each_requested_class(self):
        ctx = _ctx("EXTENSION", form_data={"select_classes": ["C", "D"]})
        assert ConducirWorkflow().calculate_tariff(ctx) == 30000

    def test_extension_price_not_lowered_by_declared_held_classes(self):
        """The current-certificate data is citizen-editable (confirm_document):
        declaring classes as already held must never reduce the price."""
        ctx = _ctx(
            "EXTENSION",
            form_data={"select_classes": "B, C, D"},
            extracted={"certificado_actual": {"permiso": {"clases_permiso": ["B", "C", "D"]}}},
        )
        assert ConducirWorkflow().calculate_tariff(ctx) == 45000

    def test_extension_duplicate_selection_charged_once(self):
        ctx = _ctx("EXTENSION", form_data={"select_classes": ["C", "C", "D"]})
        assert ConducirWorkflow().calculate_tariff(ctx) == 30000

    def test_extension_requesting_held_class_is_blocked(self):
        workflow = ConducirWorkflow()
        ctx = _ctx(
            "EXTENSION",
            form_data={"select_classes": ["B", "C"]},
            extracted={"certificado_actual": {"permiso": {"clases_permiso": ["B"]}}},
        )
        results = workflow.validate_step(workflow.get_step_by_id("form_review_3").step_number, ctx)
        assert any(r.rule_id == "extension_clase_nueva" and r.is_error for r in results)


class TestRequestTypeEligibility:
    """Test request type eligibility by applicant type."""

    def test_canje_not_allowed_for_citizen(self):
        """CANJE should not be allowed for CITIZEN_GQ."""
        workflow = ConducirWorkflow()
        assert workflow.validate_request_type_eligibility(
            "CANJE",
            ApplicantType.CITIZEN_GQ.value
        ) is False

    def test_canje_allowed_for_resident(self):
        """CANJE should be allowed for RESIDENT."""
        workflow = ConducirWorkflow()
        assert workflow.validate_request_type_eligibility(
            "CANJE",
            ApplicantType.RESIDENT.value
        ) is True

    def test_nuevo_allowed_for_both(self):
        """NUEVO should be allowed for both CITIZEN_GQ and RESIDENT."""
        workflow = ConducirWorkflow()
        assert workflow.validate_request_type_eligibility(
            "NUEVO",
            ApplicantType.CITIZEN_GQ.value
        ) is True
        assert workflow.validate_request_type_eligibility(
            "NUEVO",
            ApplicantType.RESIDENT.value
        ) is True


class TestAgeValidation:
    """Test age validation for license classes."""

    def test_class_b_requires_18(self):
        """Class B should require age 18."""
        workflow = ConducirWorkflow()
        birth_17_years_ago = (date.today() - timedelta(days=17*365)).strftime("%Y-%m-%d")
        errors = workflow.validate_class_eligibility(["B"], birth_17_years_ago)
        assert len(errors) == 1
        assert errors[0]["class"] == "B"

    def test_class_c_requires_21(self):
        """Class C should require age 21."""
        workflow = ConducirWorkflow()
        birth_20_years_ago = (date.today() - timedelta(days=20*365)).strftime("%Y-%m-%d")
        errors = workflow.validate_class_eligibility(["C"], birth_20_years_ago)
        assert len(errors) == 1
        assert errors[0]["class"] == "C"
        assert errors[0]["min_age"] == 21

    def test_valid_age_for_class_b(self):
        """Person 18+ should be eligible for class B."""
        workflow = ConducirWorkflow()
        birth_25_years_ago = (date.today() - timedelta(days=25*365)).strftime("%Y-%m-%d")
        errors = workflow.validate_class_eligibility(["B"], birth_25_years_ago)
        assert len(errors) == 0


class TestValidateStepAgeBlocking:
    """validate_step integrates the blocking age check."""

    @staticmethod
    def _age_ctx(years, classes):
        birth = (date.today() - timedelta(days=years * 365)).strftime("%Y-%m-%d")
        return _ctx("NUEVO", form_data={"fecha_nacimiento": birth, "select_classes": classes})

    @pytest.mark.parametrize("step_id", ["form_review_1", "form_review_2", "form_review_3"])
    def test_blocks_underage_for_class_c(self, step_id):
        workflow = ConducirWorkflow()
        step_number = workflow.get_step_by_id(step_id).step_number
        results = workflow.validate_step(step_number, self._age_ctx(20, ["C", "D"]))
        errors = [r for r in results if r.is_error]
        assert any("edad_minima" in e.rule_id for e in errors)

    def test_allows_eligible_age(self):
        workflow = ConducirWorkflow()
        step_number = workflow.get_step_by_id("form_review_1").step_number
        results = workflow.validate_step(step_number, self._age_ctx(25, ["B"]))
        assert not [r for r in results if r.is_error and "edad_minima" in r.rule_id]


class TestSingleton:
    """Test singleton pattern."""

    def test_get_conducir_workflow_returns_same_instance(self):
        """get_conducir_workflow should return the same instance."""
        w1 = get_conducir_workflow()
        w2 = get_conducir_workflow()
        assert w1 is w2

    def test_singleton_is_conducir_workflow(self):
        """Singleton should be a ConducirWorkflow instance."""
        workflow = get_conducir_workflow()
        assert isinstance(workflow, ConducirWorkflow)
