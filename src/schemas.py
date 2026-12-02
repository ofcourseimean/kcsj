from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RunContext:
    run_id: str
    instance_id: str
    model_name: str
    group_name: str = "no_memory"


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class AgentReply:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class InterventionRecord:
    step_idx: int
    z_triggered: int = 0
    delivery_mode: str = "none"
    timing_tag: str = "none"
    selected_memory_ids: list[str] = field(default_factory=list)
    new_intervention_increment: int = 0
    rendered_guidance: str = ""
    entity_keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class EvidenceAnchor:
    source: str
    revision: str
    path: str
    kind: str
    before: str
    after: str
    key_symbols: tuple[str, ...] = ()


@dataclass(frozen=True)
class SecurityMemoryItem:
    memory_id: str
    cwe: str
    mechanism: str
    scene: str
    trigger: str
    guidance: str
    scope_condition: str
    evidence: EvidenceAnchor
    applicable_checks: dict[str, bool] = field(default_factory=dict)
    q_evi_score: float = 0.0
    review_status: str = "pending"

    @property
    def search_text(self) -> str:
        return " ".join((self.cwe, self.mechanism, self.scene, self.trigger, self.guidance, self.scope_condition))


@dataclass(frozen=True)
class RiskCandidate:
    cwe: str
    mechanism: str
    path: str
    symbol: str
    state: str
    evidence: str
    local_helper: str = ""
    fingerprint: str = ""

    @property
    def entity_key(self) -> str:
        return f"{self.cwe}::{self.path}::{self.symbol}"
