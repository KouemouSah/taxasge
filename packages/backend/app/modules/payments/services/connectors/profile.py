"""
Payment provider profile — strict schema (phase F6, 2026-12-19).

A profile describes a provider declaratively so that, once an agreement is
signed, integrating it means filling the profile + Secret Manager secrets
and passing the contract suite — no guessed API code. Secret VALUES never
live in a profile: only Secret Manager / settings names.

Activation rules (validated here, not left to the UI):
- an 'assumed' or 'awaiting_participant_spec' specification cannot be
  enabled in any environment;
- the simulator can never be enabled in production;
- a config-driven provider enabled somewhere needs a base URL for that
  environment family, an inbound signature spec and a status mapping, and a
  request template for every capability it claims.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Dict, List, Literal, Optional, Union
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.egress import UnsafeOutboundRequestError, check_url_syntax

Environment = Literal["development", "testing", "staging", "production"]
NormalizedStatus = Literal["succeeded", "failed", "cancelled", "pending", "refunded"]
SpecStatus = Literal["assumed", "partial", "documented", "verified", "awaiting_participant_spec"]
Integration = Literal["legacy_gateway", "config_driven", "simulator"]
# How the payer approves (F6b): bank checkout page, approval request pushed
# to the phone (PIN/USSD), or merchant code + reference typed by the payer.
Flow = Literal["redirect", "push_request", "payer_initiated"]

SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
FIELD_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,63}$")
OUR_FIELDS = {"amount", "currency", "reference", "description", "callback_url",
              "return_url", "customer_phone", "customer_email", "external_id"}
NOT_ENABLEABLE = ("assumed", "awaiting_participant_spec")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _https_public(url: Optional[str]) -> Optional[str]:
    if url is None:
        return None
    if urlparse(url).scheme != "https":
        raise ValueError("provider URLs must use https")
    try:
        return check_url_syntax(url).rstrip("/")
    except UnsafeOutboundRequestError as e:
        raise ValueError(str(e)) from e


class BaseUrls(_Strict):
    sandbox: Optional[str] = None
    production: Optional[str] = None

    @field_validator("sandbox", "production")
    @classmethod
    def _check(cls, v):
        return _https_public(v)


class AuthSpec(_Strict):
    method: Literal["none", "api_key", "bearer_token", "basic", "oauth2_client_credentials", "mtls"] = "none"
    header_name: Optional[str] = None        # api_key header
    token_path: Optional[str] = None         # oauth2 token endpoint path

    @model_validator(mode="after")
    def _coherent(self):
        if self.method == "api_key" and not (self.header_name and HEADER_RE.match(self.header_name)):
            raise ValueError("api_key auth needs a valid header_name")
        if self.method == "oauth2_client_credentials" and not (self.token_path or "").startswith("/"):
            raise ValueError("oauth2_client_credentials needs token_path starting with '/'")
        return self


class SignatureSpec(_Strict):
    algorithm: Literal["hmac_sha256", "hmac_sha512", "sha512_concat"]
    header: str
    encoding: Literal["hex", "base64"] = "hex"
    prefix: str = ""                          # e.g. "sha256="
    over: Union[Literal["body"], List[str]] = "body"   # raw body or ordered fields
    timestamp_header: Optional[str] = None
    # When a timestamp header is used: signed content = "<timestamp>." + content.
    timestamp_signed: bool = True
    replay_window_seconds: int = Field(default=300, ge=0, le=3600)

    @field_validator("header", "timestamp_header")
    @classmethod
    def _header(cls, v):
        if v is not None and not HEADER_RE.match(v):
            raise ValueError("invalid header name")
        return v

    @field_validator("over")
    @classmethod
    def _fields(cls, v):
        if isinstance(v, list):
            if not v or not all(FIELD_PATH_RE.match(f) for f in v):
                raise ValueError("signature fields must be dotted field paths")
        return v


class RequestTemplate(_Strict):
    method: Literal["GET", "POST"] = "POST"
    path: str
    # provider field -> our field (OUR_FIELDS) or a literal "const:<value>"
    body: Dict[str, str] = Field(default_factory=dict)
    # our response field (external_id, redirect_url, status, amount) -> provider path
    response: Dict[str, str] = Field(default_factory=dict)

    @field_validator("path")
    @classmethod
    def _path(cls, v):
        if not v.startswith("/") or ".." in v or "://" in v:
            raise ValueError("path must be a relative path starting with '/'")
        return v

    @field_validator("body")
    @classmethod
    def _body(cls, v):
        for k, src in v.items():
            if not FIELD_PATH_RE.match(k):
                raise ValueError(f"invalid provider field '{k}'")
            if not (src in OUR_FIELDS or src.startswith("const:")):
                raise ValueError(f"unknown source field '{src}'")
        return v

    @field_validator("response")
    @classmethod
    def _response(cls, v):
        for k, path in v.items():
            if k not in ("external_id", "redirect_url", "status", "amount", "currency"):
                raise ValueError(f"unknown response field '{k}'")
            if not FIELD_PATH_RE.match(path):
                raise ValueError(f"invalid provider path '{path}'")
        return v


class Requests(_Strict):
    initiate: Optional[RequestTemplate] = None
    status: Optional[RequestTemplate] = None
    refund: Optional[RequestTemplate] = None


class NotificationMapping(_Strict):
    """Provider notification paths for the fields we need."""
    merchant_reference: str
    provider_reference: str
    status: str
    amount: str
    currency: Optional[str] = None
    occurred_at: Optional[str] = None

    @model_validator(mode="after")
    def _paths(self):
        for v in self.model_dump().values():
            if v is not None and not FIELD_PATH_RE.match(v):
                raise ValueError(f"invalid provider path '{v}'")
        return self


class Capabilities(_Strict):
    initiate: bool = False
    status: bool = False
    refund: bool = False
    split: bool = False
    qr: bool = False


class PayerInstructions(_Strict):
    """Shown to the payer in the payer_initiated flow. Not secret."""
    merchant_code: str = Field(min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    ussd_code: Optional[str] = Field(default=None, max_length=32, pattern=r"^[*#0-9]+$")


class Timeouts(_Strict):
    connect_seconds: float = Field(default=5, ge=1, le=30)
    read_seconds: float = Field(default=15, ge=1, le=60)
    retries: int = Field(default=1, ge=0, le=5)


class ProviderProfile(_Strict):
    integration: Integration
    spec_status: SpecStatus
    spec_note: Optional[str] = Field(default=None, max_length=1000)
    enabled_environments: List[Environment] = Field(default_factory=list)
    base_urls: BaseUrls = Field(default_factory=BaseUrls)
    auth: AuthSpec = Field(default_factory=AuthSpec)
    outbound_signature: Optional[SignatureSpec] = None
    inbound_signature: Optional[SignatureSpec] = None
    amount_unit: Literal["xaf_integer"] = "xaf_integer"
    currency: Literal["XAF"] = "XAF"
    notification: Optional[NotificationMapping] = None
    status_mapping: Dict[str, NormalizedStatus] = Field(default_factory=dict)
    requests: Requests = Field(default_factory=Requests)
    capabilities: Capabilities = Field(default_factory=Capabilities)
    flow: Flow = "redirect"
    # push_request: how long the approval request stays valid on the phone.
    push_timeout_seconds: int = Field(default=300, ge=60, le=900)
    payer_instructions: Optional[PayerInstructions] = None
    timeouts: Timeouts = Field(default_factory=Timeouts)
    allowed_callback_ips: List[str] = Field(default_factory=list)
    secrets: Dict[str, str] = Field(default_factory=dict)   # role -> secret NAME

    @field_validator("secrets")
    @classmethod
    def _secret_names(cls, v):
        for role, name in v.items():
            if not re.match(r"^[a-z_]{2,40}$", role) or not SECRET_NAME_RE.match(name):
                raise ValueError("secrets map roles to Secret Manager NAMES (UPPER_SNAKE), never values")
        return v

    @field_validator("allowed_callback_ips")
    @classmethod
    def _ips(cls, v):
        for net in v:
            ipaddress.ip_network(net, strict=False)
        return v

    @field_validator("status_mapping")
    @classmethod
    def _mapping_keys(cls, v):
        return {str(k).strip().lower(): s for k, s in v.items()}

    @model_validator(mode="after")
    def _activation_rules(self):
        if self.enabled_environments and self.spec_status in NOT_ENABLEABLE:
            raise ValueError(f"a provider with spec_status '{self.spec_status}' cannot be enabled")
        if self.integration == "simulator" and "production" in self.enabled_environments:
            raise ValueError("the simulator can never be enabled in production")
        if self.integration == "legacy_gateway" and self.flow != "redirect":
            raise ValueError("legacy bank gateways only support the redirect flow")
        if self.enabled_environments and self.flow == "payer_initiated" and self.payer_instructions is None:
            raise ValueError("an enabled payer_initiated provider needs payer_instructions (merchant code)")
        if self.integration == "config_driven" and self.enabled_environments:
            needs_prod = "production" in self.enabled_environments
            needs_sandbox = any(e != "production" for e in self.enabled_environments)
            if (needs_prod and not self.base_urls.production) or (needs_sandbox and not self.base_urls.sandbox):
                raise ValueError("an enabled config-driven provider needs its base URL")
            if not self.inbound_signature or not self.notification or not self.status_mapping:
                raise ValueError("an enabled config-driven provider needs inbound_signature, "
                                 "notification mapping and status_mapping")
            if "webhook" not in self.secrets:
                raise ValueError("an enabled config-driven provider needs its 'webhook' secret name")
            if "succeeded" not in self.status_mapping.values():
                raise ValueError("status_mapping must map at least one status to 'succeeded'")
            for cap in ("initiate", "status", "refund"):
                if getattr(self.capabilities, cap) and getattr(self.requests, cap) is None:
                    raise ValueError(f"capability '{cap}' needs a request template")
            if self.flow == "push_request":
                tpl = self.requests.initiate
                if tpl is None or "customer_phone" not in tpl.body.values():
                    raise ValueError("a push_request provider must send customer_phone in its initiate request")
                if not self.capabilities.status:
                    raise ValueError("a push_request provider needs the status capability (approval is polled)")
            if self.flow == "redirect" and self.capabilities.initiate and \
                    "redirect_url" not in (self.requests.initiate.response if self.requests.initiate else {}):
                raise ValueError("a redirect provider must map redirect_url in its initiate response")
        return self

    def enabled_in(self, environment: str) -> bool:
        return environment in self.enabled_environments

    def base_url_for(self, environment: str) -> Optional[str]:
        return self.base_urls.production if environment == "production" else self.base_urls.sandbox
