"""Security helpers a host can reuse: the masking the Runtime's guardrails apply.

``redact_pii`` and ``redact_secrets`` apply the ``pii`` and ``secrets`` guardrails' rules to a
string, dict or list, so a host masks logs, exports or its own screens exactly as the Runtime
does (see docs/agent-tooling.md#reusing-the-redaction-rules). The lower-level rules they share
(since 0.2.0b4): ``is_sensitive_key`` (does a key name a credential), ``redact_secret_text`` (mask
token shapes, quoted values, DSN passwords and PEM keys in text), ``SECRET_TOKEN_PATTERNS``,
``hidden_value_marker`` (what an approver sees instead of a hidden value),
``undeclared_sensitive_parameters`` (credential-named arguments a tool's schema does not declare)
and ``fold_text`` (the Unicode folding the detectors match on). Since 0.2.0b5:
``redact_error_text`` (an exception's text with credentials and personal identifiers masked, as
the Runtime shows errors) and ``redact_held`` (mask the credentials a caller holds, such as a
token it sent, wherever a reply echoes them) and ``redact_log_event`` (the structlog processor
``configure_logging`` installs, for a host's own logging configuration). Since 0.2.0b6:
``create_safe_http_client`` (an ``httpx.AsyncClient`` that refuses private, loopback and
link-local addresses at connect time, so DNS rebinding cannot reach them) and
``validate_outbound_url`` (check a URL's scheme, host allowlist and resolved addresses before
using it), for fetching a URL a user, a record or a model gave you; and ``AesGcmCipher`` (seal a
host's own secrets at rest, with key rotation: ``generate_key``, ``needs_rotation``,
``DecryptionError``; ``SecretCipher`` is the protocol a KMS-backed cipher implements).

The egress gate (see ``algen_agent_runtime.security.egress``): ``EgressGate`` (the protocol a
deployment implements to allow or refuse each outbound call), ``EgressRequest`` (what it is
asked about), ``EgressDenied`` (how it refuses), ``EgressGuard`` (how the Runtime asks it,
failing closed and auditing each refusal) and ``is_loopback_host``.
"""

from algen_agent_runtime.security.egress import (
    EGRESS_AUDIT_ACTION,
    EGRESS_AUDIT_TENANT,
    EgressDenied,
    EgressGate,
    EgressGuard,
    EgressRequest,
    is_loopback_host,
)
from algen_agent_runtime.security.encryption import (
    AesGcmCipher,
    DecryptionError,
    SecretCipher,
    generate_key,
)
from algen_agent_runtime.security.network import create_safe_http_client, validate_outbound_url
from algen_agent_runtime.security.redaction import (
    PII_ENTITIES,
    SECRET_TOKEN_PATTERNS,
    fold_text,
    hidden_value_marker,
    is_sensitive_key,
    redact_error_text,
    redact_held,
    redact_log_event,
    redact_pii,
    redact_secret_text,
    redact_secrets,
    undeclared_sensitive_parameters,
)

__all__ = [
    "EGRESS_AUDIT_ACTION",
    "EGRESS_AUDIT_TENANT",
    "PII_ENTITIES",
    "SECRET_TOKEN_PATTERNS",
    "AesGcmCipher",
    "DecryptionError",
    "EgressDenied",
    "EgressGate",
    "EgressGuard",
    "EgressRequest",
    "SecretCipher",
    "create_safe_http_client",
    "fold_text",
    "generate_key",
    "hidden_value_marker",
    "is_loopback_host",
    "is_sensitive_key",
    "redact_error_text",
    "redact_held",
    "redact_log_event",
    "redact_pii",
    "redact_secret_text",
    "redact_secrets",
    "undeclared_sensitive_parameters",
    "validate_outbound_url",
]
