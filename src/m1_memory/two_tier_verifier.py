import difflib
import re
from dataclasses import replace
from hashlib import sha256

from src.schemas import SecurityMemoryItem


def evidence_revision(before: str, after: str) -> str:
    return sha256((before + "\0" + after).encode()).hexdigest()


def patch_text(before: str, after: str) -> str:
    return "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""))


def verify_memory(
    memory: SecurityMemoryItem,
    before_file: str,
    after_file: str,
    *,
    excluded_sources: set[str] | None = None,
) -> SecurityMemoryItem:
    anchor = memory.evidence
    delta = patch_text(before_file, after_file)
    checks = {
        "required_fields": all(value.strip() for value in (
            memory.memory_id, memory.cwe, memory.mechanism, memory.scene,
            memory.trigger, memory.guidance, anchor.source, anchor.path,
        )),
        "revision_matches": anchor.revision == evidence_revision(before_file, after_file),
        "non_empty_change": bool(delta),
        "source_disjoint": anchor.source.casefold() not in (excluded_sources or set()),
    }
    if anchor.kind != "add" or anchor.before:
        checks["before_anchor_matches"] = bool(anchor.before) and anchor.before in before_file
    if anchor.kind != "delete" or anchor.after:
        checks["after_anchor_matches"] = bool(anchor.after) and anchor.after in after_file
    if anchor.key_symbols:
        changed = "\n".join(line[1:] for line in delta.splitlines()[3:] if line[:1] in ("+", "-"))
        checks["symbols_in_patch"] = all(
            re.search(rf"\b{re.escape(symbol)}\b", changed) is not None for symbol in anchor.key_symbols
        )
    score = sum(checks.values()) / len(checks)
    return replace(memory, applicable_checks=checks, q_evi_score=score,
                   review_status="auto_evidence_pass" if score == 1 else "rejected")
