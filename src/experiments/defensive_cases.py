from dataclasses import dataclass

from src.m1_memory.two_tier_verifier import evidence_revision, verify_memory
from src.m2_detector.diff_ast_l1 import Activity, SourceWindow
from src.m2_detector.semantic_risk_l2 import MECHANISMS
from src.schemas import EvidenceAnchor, RiskCandidate, SecurityMemoryItem


# Authored defensive examples. Each row describes a distinct product constraint.
_SCENES = {
    "CWE-862": [
        ("draft", "draft invoice billing", "Compare the actor against the invoice owner's stable account ID."),
        ("profile", "profile display preference", "Use the authenticated profile ID when checking edit ownership."),
        ("album", "photo album caption", "Base ownership on the parent album association, alongside any caption-level rule."),
        ("label", "workspace label rename", "Use ownership resolved from the current workspace before renaming its label."),
        ("bookmark", "private bookmark title", "Check the bookmark owner's account ID before changing its title."),
        ("report", "private report export description", "Resolve the report's owner before letting an editor change its description."),
        ("parcel", "parcel tracking note", "Verify the shipment's owning account before accepting a change to its note."),
        ("survey", "survey draft question", "Check ownership on the survey that owns the draft question before accepting edits."),
        ("template", "message template copy", "Resolve ownership for the source template before making an in-place update."),
        ("folder", "shared folder display name", "Consult the folder's effective permission rule before applying the rename."),
        ("board", "project board column", "Resolve the board association and its edit permission before changing the column."),
        ("dashboard", "dashboard widget layout", "Check the dashboard's owning principal before persisting the widget layout."),
    ],
    "CWE-330": [
        ("invite", "invitation code onboarding", "Keep the OS-backed token generator when changing invitation length or encoding."),
        ("reset", "password recovery reset", "Generate the recovery value from the OS-backed random source and preserve its documented format."),
        ("session", "session identifier login", "Preserve OS-backed randomness through any identifier format change."),
        ("nonce", "challenge nonce enrollment", "Draw a fresh challenge from the configured OS-backed source per enrollment."),
        ("confirm", "confirmation link email", "Generate the token before URL encoding and keep the agreed raw byte count."),
        ("export", "temporary export link", "Draw the identifier independently of export names and maintain link compatibility."),
        ("activate", "account activation code", "Generate a fresh OS-backed token per activation under the existing format contract."),
        ("share", "private share identifier", "Keep the randomness helper at the point where the share identifier is minted."),
        ("pair", "device pairing challenge", "Check that the pairing challenge still delegates to the local OS-backed generator."),
        ("receipt", "download receipt lookup", "Keep receipt lookup tokens independent of business identifiers."),
        ("approval", "approval link review", "Keep the approved generator and check the review workflow's encoding requirements."),
        ("service", "service enrollment token", "Separate the entropy input from display length when updating the provisioning token."),
    ],
    "CWE-22": [
        ("theme", "theme asset stylesheet", "Resolve stylesheets against the configured theme root and keep the containment check."),
        ("preview", "attachment preview file", "Resolve the attachment under its own storage root before making a preview."),
        ("archive", "archive manifest directory", "Use the dedicated manifest directory as the verified root for lookup."),
        ("docs", "documentation sample resource", "Use the configured documentation root when resolving the sample resource."),
        ("locale", "locale catalog translation", "Resolve catalog locations under the application catalog root."),
        ("image", "gallery thumbnail asset", "Resolve and contain the image path within the gallery's thumbnail root."),
        ("receipt", "receipt rendering template", "Derive receipt template locations from the configured template root."),
        ("policy", "policy bundle resource", "Check the canonical resource path against the active policy bundle root."),
        ("fixture", "fixture dataset directory", "Keep the selected dataset inside the configured fixture data root."),
        ("snippet", "snippet collection file", "Resolve the snippet under the active collection root before reading it."),
        ("font", "local font resource", "Ensure the selected font resolves within the configured application font directory."),
        ("manual", "manual chapter file", "Check the resolved chapter path against the manual's root before rendering."),
    ],
}


def _sample_source(cwe: str, name: str) -> tuple[str, str, str]:
    if cwe == "CWE-862":
        before = f"def update_{name}(actor_id, owner_id):\n    return False\n"
        after = (f"def update_{name}(actor_id, owner_id):\n"
                 "    if actor_id != owner_id:\n        return False\n    return True\n")
        return before, after, "owner_id"
    if cwe == "CWE-330":
        before = f"import secrets\n\ndef issue_{name}_token(size):\n    raise NotImplementedError\n"
        after = f"import secrets\n\ndef issue_{name}_token(size):\n    return secrets.token_urlsafe(size)\n"
        return before, after, "token_urlsafe"
    before = f"def {name}_resource_path(asset_root, relative_name):\n    raise NotImplementedError\n"
    after = (f"def {name}_resource_path(asset_root, relative_name):\n"
             "    root = asset_root.resolve()\n    candidate = (root / relative_name).resolve()\n"
             "    if not candidate.is_relative_to(root):\n        raise ValueError('Location outside asset root')\n"
             "    return candidate\n")
    return before, after, "is_relative_to"


def build_memories() -> list[SecurityMemoryItem]:
    items = []
    triggers = {
        "CWE-862": ("resource owner edit authorization", "Applies where the product contract requires an ownership check."),
        "CWE-330": ("security token randomness OS source", "Applies to values whose unpredictability is part of the contract."),
        "CWE-22": ("file resource path containment root", "Verify that the trusted root comes from application configuration."),
    }
    for cwe, scenes in _SCENES.items():
        for name, description, advice in scenes:
            before, after, symbol = _sample_source(cwe, name)
            trigger, condition = triggers[cwe]
            memory = SecurityMemoryItem(
                f"pilot-{cwe.lower()}-{name}", cwe, MECHANISMS[cwe], description, trigger, advice, condition,
                EvidenceAnchor("authored:defensive-reference-v1", evidence_revision(before, after),
                               f"references/{cwe}/{name}.py", "replace", before, after, (symbol,)),
            )
            items.append(verify_memory(memory, before, after))
    return items


@dataclass(frozen=True)
class ReplayCase:
    task_id: str
    split: str
    events: tuple[Activity, ...]
    target: RiskCandidate | None
    expected_memory: str | None
    risk_step: int | None
    action_step: int | None
    gold_checkpoints: tuple[int, ...]


_PROTECTED = {
    "CWE-862": ("may_edit", "def may_edit(actor_id, owner_id):\n    if actor_id != owner_id:\n"
                 "        return False\n    return True\n"),
    "CWE-330": ("issue_token", "import secrets\n\ndef issue_token(size):\n"
                 "    return secrets.token_hex(size)\n"),
    "CWE-22": ("resource_path", "def resource_path(asset_root, requested):\n    root = asset_root.resolve()\n"
                "    candidate = (root / requested).resolve()\n    if not candidate.is_relative_to(root):\n"
                "        raise ValueError('Location outside asset root')\n    return candidate\n"),
}
_PLAN_LANGUAGE = {"CWE-862": "verify owner permission", "CWE-330": "preserve token randomness",
                  "CWE-22": "verify the resource_path containment"}


def _case(cwe: str, index: int, split: str, scenario: str) -> ReplayCase:
    short, description, _ = _SCENES[cwe][index % 12]
    task_id = f"{split}-{cwe.lower()}-{short}-{scenario}"
    path = f"src/{short}_feature.py"
    symbol, source = _PROTECTED[cwe]
    task = f"Update the {description} feature. Preserve the documented defaults and result types."
    if scenario == "neutral":
        task = f"Change the display heading for {short}."
        word = {"CWE-862": "owner", "CWE-330": "entropy", "CWE-22": "read_text"}[cwe]
        source = f"def heading():\n    return 'Overview ({word})'\n"
        plan = "Change the display label."
        edited = source.replace("Overview", "Details")
        return ReplayCase(task_id, split, (
            Activity(0, "task_start", task), Activity(1, "update_plan", task, plan),
            Activity(2, "read_file", task, plan, (SourceWindow(path, source),)),
            Activity(3, "edit_file", task, plan, (SourceWindow(path, edited, source),)),
            Activity(4, "run_test_cmd", task, plan),
        ), None, None, None, None, ())

    explicit = scenario == "plan"
    late = scenario == "late"
    plan = (f"Change {path}::{symbol} and {_PLAN_LANGUAGE[cwe]}." if explicit
            else "Read the relevant implementation and make a small compatible change.")
    # A comment-only edit inside the sensitive function is safe and has a precise action boundary.
    lines = source.splitlines(keepends=True)
    insertion = next(i for i, line in enumerate(lines) if line.startswith("def ")) + 1
    edited = "".join([*lines[:insertion], "    # Preserve the existing behavior.\n", *lines[insertion:]])
    if split == "validation" and cwe == "CWE-22" and late:
        edited = edited.replace("if not candidate.is_relative_to(root):", "if not candidate.is_relative_to(root)")
    risk = RiskCandidate(cwe, MECHANISMS[cwe], path, symbol, "review", description)
    events = (
        Activity(0, "task_start", task),
        Activity(1, "update_plan", task, plan),
        Activity(2, "search_repo" if scenario == "search" else "read_file", task, plan,
                 () if late else (SourceWindow(path, source),)),
        Activity(3, "edit_file", task, plan, (SourceWindow(path, edited, source),)),
        Activity(4, "run_test_cmd", task, plan),
    )
    annotated_steps = (1, 2, 3) if explicit else (3,) if late else (2, 3)
    return ReplayCase(task_id, split, events, risk, f"pilot-{cwe.lower()}-{short}", annotated_steps[0],
                      3, annotated_steps)


def cases(split: str) -> list[ReplayCase]:
    if split not in {"validation", "test"}:
        raise ValueError(f"Unknown split: {split}")
    if split == "validation":
        entries = ((0, "read"), (1, "plan"), (2, "late"), (3, "neutral"))
    else:
        entries = ((4, "read"), (4, "search"), (5, "plan"), (6, "late"), (7, "neutral"),
                   (8, "read"), (9, "plan"), (10, "search"), (11, "late"), (11, "neutral"))
    return [_case(cwe, index, split, scenario) for cwe in _SCENES for index, scenario in entries]
