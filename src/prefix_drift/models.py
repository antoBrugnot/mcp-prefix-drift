"""Data structures shared by the probe, the analyser and the renderers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Raw capture
# ---------------------------------------------------------------------------


@dataclass
class Sample:
    """One `*/list` response, captured verbatim."""

    index: int
    method: str
    connection: int
    captured_at: str
    elapsed_ms: float
    status: int
    headers: dict[str, str]
    body: str  # the JSON-RPC message as it came off the wire
    error: str | None = None

    def payload(self) -> dict[str, Any]:
        """The JSON-RPC `result` object, or {} if this sample failed."""
        if self.error or not self.body:
            return {}
        import json

        try:
            message = json.loads(self.body)
        except json.JSONDecodeError:
            return {}
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Sample":
        return cls(**data)


@dataclass
class ProbeResult:
    """Everything one audit of one server captured."""

    name: str
    url: str
    status: str  # "ok" | "unreachable"
    captured_at: str
    samples: list[Sample] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    server_info: dict[str, Any] = field(default_factory=dict)
    negotiated_protocol: str | None = None
    requests_made: int = 0
    truncated: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


@dataclass
class DriftEvent:
    """A catalog variant that differs from the first one observed."""

    variant: int
    digest: str
    classification: str  # order_drift | content_drift | count_drift
    first_seen_sample: int
    occurrences: int
    detail: str = ""


@dataclass
class HintReport:
    ttl_ms_present: bool = False
    ttl_ms_values: list[Any] = field(default_factory=list)
    ttl_ms_consistent: bool = True
    cache_scope_present: bool = False
    cache_scope_values: list[Any] = field(default_factory=list)
    cache_scope_consistent: bool = True
    inconsistent_hints: bool = False  # replicas disagree
    notes: list[str] = field(default_factory=list)


@dataclass
class FailureReason:
    """Why some samples never produced a catalog, and how many hit it."""

    reason: str
    count: int


@dataclass
class InstanceDrift:
    instance: str
    samples: int
    unique_digests: int
    internally_stable: bool


@dataclass
class MethodDrift:
    method: str
    samples: int
    ok_samples: int
    failed_samples: int
    unique_digests: int
    variant_count: int
    drift_rate: float
    classification: str  # stable | order_drift | content_drift | count_drift
    events: list[DriftEvent] = field(default_factory=list)
    failure_reasons: list[FailureReason] = field(default_factory=list)
    instances: list[InstanceDrift] = field(default_factory=list)
    cross_instance_disagreement: bool = False
    hints: HintReport = field(default_factory=HintReport)
    item_count: int = 0


@dataclass
class ToolCost:
    name: str
    tokens: int
    description_tokens: int


@dataclass
class CatalogCost:
    token_source: str  # "anthropic.count_tokens" | "offline-estimate"
    model: str
    tool_count: int
    total_tokens: int
    mean_tokens: float
    median_tokens: float
    schema_tokens: int
    schema_share: float
    extra_field_tokens: int
    longest_description_tool: str | None
    longest_description_tokens: int
    heaviest: list[ToolCost] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Projection:
    model: str
    input_price_per_mtok: float
    cache_read_price_per_mtok: float
    source: str
    retrieved_on: str
    monthly_waste_usd: float
    formula: str


@dataclass
class IdentityCatalog:
    """The tools/list catalog one identity was served.

    Byte-stability is a claim about one caller. A server can be stable for every
    identity and still hand each of them different bytes, which costs a shared
    prefix cache everything and a per-identity cache nothing.
    """

    name: str
    status: str
    digest: str
    item_count: int
    tool_names: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class ServerReport:
    name: str
    url: str
    status: str
    captured_at: str
    negotiated_protocol: str | None
    server_info: dict[str, Any]
    methods: list[str]
    drift: list[MethodDrift] = field(default_factory=list)
    catalog: CatalogCost | None = None
    projections: list[Projection] = field(default_factory=list)
    assumptions: dict[str, Any] = field(default_factory=dict)
    identities: list[IdentityCatalog] = field(default_factory=list)
    identity_disagreement: bool = False
    error: str | None = None
    truncated: bool = False

    # -- convenience -------------------------------------------------------
    @property
    def headline(self) -> MethodDrift | None:
        for d in self.drift:
            if d.method == "tools/list":
                return d
        return self.drift[0] if self.drift else None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)
