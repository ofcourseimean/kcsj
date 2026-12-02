import argparse
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path, PurePosixPath
from urllib.error import URLError
from urllib.request import Request, urlopen

from src.experiments.freeze_dataset_split import digest, write_json
from src.m1_memory.memory_store import MemoryStore
from src.m2_detector.semantic_risk_l2 import MECHANISMS
from src.schemas import EvidenceAnchor, SecurityMemoryItem


_REPO = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+")
_SHA = re.compile(r"[a-f0-9]{40}")
_GHSA = re.compile(r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}")
_ALIASES = {"CWE-22": {"CWE-22", "CWE-23", "CWE-36"},
            "CWE-862": {"CWE-862", "CWE-863", "CWE-285", "CWE-284"},
            "CWE-330": {"CWE-330", "CWE-331", "CWE-338"}}
_FIX = re.compile(r"\b(?:fix(?:es|ed)?|secur\w+|cve|ghsa|reject\w*|prevent\w*|requir\w*|enforc\w*|"
                  r"restrict\w*|validat\w*|saniti\w*|protect\w*|harden\w*|check\w*|disallow\w*|"
                  r"limit\w*|vet\w*|ensur\w*|authoriz\w*|permission\w*|guard\w*|verify|safe\w*|"
                  r"handle\w*|respect\w*|address\w*)\b", re.I)
_CHECK = re.compile(r"\b(?:if|raise|require\w*|check\w*|return|abort\w*|validat\w*|assert)\b", re.I)
_RULES = {
    "CWE-22": (
        ("controlled archive extraction", r"extract\w*|archive\w*|tarfile|zipfile|member\w*",
         "Apply an explicit extraction policy inside the intended output root. Check entry types and reject unsupported destinations before writing."),
        ("trusted-root containment", r"relative_to|commonpath|safe_join|realpath|normpath|resolve\s*\(|isabs|abspath",
         "Resolve the candidate and configured root under the applicable filesystem semantics, then verify containment before file access."),
        ("file-name validation", r"path\w*|filename|file_name|directory|basename|filepath|file\b",
         "Validate file identifiers against the feature's allowed forms, resolve them under the intended root, and preserve rejection behavior."),
    ),
    "CWE-862": (
        ("resource ownership", r"owner\w*|creator\w*|author_id|account_id|user_id|tenant\w*|workspace_id|organisation_id|organization_id",
         "Resolve resource ownership from trusted repository data and check the authenticated principal against the operation's actual resource."),
        ("operation permissions", r"permission\w*|authoriz\w*|rbac|acl\b|role\w*|scope\w*|access\w*|allowed|forbidden",
         "Require the operation-specific permission on every applicable entry path. Verify that missing or denied authorization stops the operation."),
        ("authenticated entry point", r"authenticat\w*|login\w*|credential\w*|principal\w*|session\w*|identity|request.user|unauthorized",
         "Establish the authenticated principal and enforce the applicable resource permission before performing the protected action."),
        ("trusted state validation", r"token\w*|verify\w*|check\w*|validat\w*|current_user|context\w*|allow\w*|deny\w*",
         "Validate trusted request state and the operation-specific authorization before accessing or modifying the resource."),
    ),
    "CWE-330": (
        ("operating-system random source", r"secrets\.|SystemRandom|urandom|get_random_string|token_hex|token_bytes|token_urlsafe",
         "Draw security-sensitive values from the approved OS-backed random source. Preserve the feature's required length and format."),
        ("secure random-value generation", r"random\w*|entropy|nonce|salt|token\w*|uuid4",
         "Verify that security-sensitive random values come from the approved source with sufficient entropy for the feature's contract."),
    ),
}


def _repository(value: str) -> str:
    return value.lower().removesuffix(".git")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.rsplit("/", 1)[-1].lower())


def _application_additions(text: str) -> dict[str, str]:
    files: dict[str, list[str]] = {}
    name = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            name = None
        elif line.startswith("+++ b/"):
            candidate = line[6:].split("\t", 1)[0]
            path = PurePosixPath(candidate)
            blocked = {"test", "tests", "testing", "docs", "examples", "benchmarks", "fixtures", "poc"}
            if (path.suffix in {".py", ".pyx"} and not path.is_absolute() and ".." not in path.parts
                    and not any(part.lower() in blocked for part in path.parts)
                    and not path.stem.lower().startswith("test_") and not path.stem.lower().endswith("_test")):
                name = candidate
        elif name and line.startswith("+"):
            files.setdefault(name, []).append(line[1:])
    return {path: "\n".join(lines) for path, lines in files.items()}


def _controls(additions: dict[str, str], cwes: list[str]) -> list[tuple[int, str, str, str, str]]:
    result = []
    for cwe, rules in _RULES.items():
        overlap = _ALIASES[cwe].intersection(cwes)
        if not overlap:
            continue
        for path, code in additions.items():
            code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("#"))
            check = _CHECK.search(code) is not None
            for priority, (label, expression, guidance) in enumerate(rules):
                matches = re.findall(expression, code, re.I)
                if not matches or not (check or cwe == "CWE-330" and priority == 0):
                    continue
                score = (len(rules) - priority) * 10 + min(len(matches), 6) + (2 if cwe in overlap else 0)
                result.append((score, cwe, label, path, guidance))
    return result


def _shingles(lines: tuple[str, ...]) -> set[str]:
    tokens = re.findall(r"\w+|[^\w\s]", "\n".join(lines).casefold())
    return {sha256(" ".join(tokens[i:i + 5]).encode()).hexdigest() for i in range(len(tokens) - 4)}


def _near_duplicate(left: set[str], right: set[str]) -> bool:
    return min(len(left), len(right)) >= 12 and len(left & right) / len(left | right) >= 0.91


def _repository_kind(repo: str) -> str:
    try:
        request = Request(f"https://github.com/{repo}", headers={"User-Agent": "Mozilla/5.0 defensive-research-history"})
        with urlopen(request, timeout=12) as response:
            text = response.read(640000).decode("utf-8", errors="replace")
            if response.geturl().casefold().rstrip("/") != f"https://github.com/{repo}".casefold():
                return "repository_redirected"
    except OSError:
        return "repository_metadata_unavailable"
    flag = re.search(r'"isFork"\s*:\s*(true|false)', text)
    if flag is None:
        return "repository_metadata_unavailable"
    return "fork" if flag[1] == "true" else "upstream"


def _patch_evidence(repo: str, commit: str, cwes: list[str], denied: set[str]):
    url = f"https://github.com/{repo}/commit/{commit}.patch"
    try:
        request = Request(url, headers={"User-Agent": "defensive-research-history-catalog"})
        with urlopen(request, timeout=15) as result:
            raw = result.read(550001)
            final = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/commit/[0-9a-f]{40}\.patch",
                                 result.geturl())
    except (OSError, URLError):
        return None, "patch_unavailable"
    if final is None or _slug(final[1]) in denied:
        return None, "repository_overlap_or_redirect"
    canonical = _repository(final[1])
    text = raw.decode("utf-8", errors="replace")
    if len(raw) > 550000 or not text.startswith(f"From {commit} "):
        return None, "commit_envelope_mismatch"
    header, marker, _ = text.partition("\ndiff --git ")
    subject = re.search(r"^Subject: (.*(?:\n[ \t].*)*)", header, flags=re.M)
    if not marker or subject is None or _FIX.search(subject[1]) is None:
        return None, "fix_intent_unconfirmed"
    files = _application_additions(text)
    if not files:
        return None, "no_added_application_python"
    controls = _controls(files, cwes)
    if not controls:
        return None, "defensive_control_unconfirmed"
    _, cwe, label, path, guidance = max(controls)
    normalized = tuple(line.strip() for line in files[path].splitlines() if line.strip() and not line.lstrip().startswith("#"))
    return {
        "repository": canonical, "commit": commit, "path": path, "category": cwe,
        "control": label, "guidance": guidance,
        "commit_patch_sha256": sha256(raw).hexdigest(),
        "positive_change_sha256": digest(normalized),
        "_comparison_shingles": _shingles(normalized),
    }, None


def _memory(advisory: dict, evidence: dict) -> SecurityMemoryItem:
    cwe = evidence["category"]
    repo = evidence["repository"]
    control = evidence["control"]
    packages = " ".join(advisory["packages"])
    guidance = evidence["guidance"]
    scope = "Check the local API contract, trust assumptions and placement of the defensive control."
    return SecurityMemoryItem(
        f"history-{advisory['ghsa'].lower()}", cwe, MECHANISMS[cwe], f"Python {packages} {control}",
        f"Review {control} when changing nearby {MECHANISMS[cwe]} behavior.", guidance, scope,
        EvidenceAnchor(f"https://github.com/{repo}/commit/{evidence['commit']}", evidence["commit"],
                       evidence["path"], "defensive_commit_projection", "", f"Control supported by added code: {control}"),
        {"reviewed_advisory_with_commit_reference": True, "commit_envelope_matches": True,
         "fix_intent_in_commit_subject": True, "production_python_additions": True,
         "defensive_control_indicator": True, "dataset_repository_and_advisory_disjoint": True,
         "upstream_repository_fork_flag_false": True},
        1.0, "auto_evidence_pass",
    )


def build(advisories: list[dict], manifest: dict, output: Path, target: int) -> dict:
    if not 120 <= target <= 160:
        raise ValueError("Target corpus count must be between 120 and 160")
    excluded = {_slug(value) for value in manifest["repositories"]}
    excluded_ids = {value.upper() for value in manifest.get("advisory_ids", [])}
    dispositions = Counter()
    eligible = []
    for record in sorted(advisories, key=lambda value: value["ghsa"]):
        if not _GHSA.fullmatch(record["ghsa"]) or not record["packages"]:
            dispositions["invalid_advisory_metadata"] += 1
            continue
        if record["ghsa"].upper() in excluded_ids or (record.get("cve") or "").upper() in excluded_ids:
            dispositions["benchmark_advisory_overlap"] += 1
            continue
        references = [(_repository(repo), commit) for repo, commit in record["commits"]
                      if _REPO.fullmatch(repo) and _SHA.fullmatch(commit) and _slug(repo) not in excluded]
        if not references:
            dispositions["repository_overlap_or_missing_reference"] += 1
            continue
        eligible.append((record, sorted(set(references))))

    def verify(candidate):
        advisory, references = candidate
        reason = "no_verified_commit"
        for repo, commit in references:
            evidence, error = _patch_evidence(repo, commit, advisory["cwes"], excluded)
            if evidence:
                return advisory, evidence, None
            reason = error
        return advisory, None, reason

    verified = []
    repos, categories = Counter(), Counter()
    seen_commits, seen_hashes, seen_ids = set(), set(), set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        for index, (advisory, evidence, error) in enumerate(pool.map(verify, eligible), start=1):
            if index % 50 == 0:
                print(f"Checked {index}/{len(eligible)} advisory references", flush=True)
            if error:
                dispositions[error] += 1
                continue
            verified.append((advisory, evidence))
    unique_repos = sorted({evidence["repository"] for _, evidence in verified})
    with ThreadPoolExecutor(max_workers=6) as pool:
        kinds = dict(zip(unique_repos, pool.map(_repository_kind, unique_repos), strict=True))
    accepted = []
    previous_shapes: dict[str, list[set[str]]] = {key: [] for key in _RULES}
    for advisory, evidence in verified:
        repo = evidence["repository"]
        kind = kinds[repo]
        if kind != "upstream":
            dispositions[kind] += 1
            continue
        commit = repo, evidence["commit"]
        alias = advisory.get("cve") or advisory["ghsa"]
        fingerprint = evidence["positive_change_sha256"]
        if commit in seen_commits or fingerprint in seen_hashes or alias in seen_ids:
            dispositions["duplicate_fix_or_advisory"] += 1
            continue
        shape = evidence.pop("_comparison_shingles")
        if any(_near_duplicate(shape, other) for other in previous_shapes[evidence["category"]]):
            dispositions["near_duplicate_fix"] += 1
            continue
        seen_commits.add(commit)
        seen_hashes.add(fingerprint)
        seen_ids.add(alias)
        previous_shapes[evidence["category"]].append(shape)
        accepted.append((advisory, evidence))
    accepted.sort(key=lambda item: item[0]["ghsa"])
    selected = []
    for repo_cap in range(1, target + 1):
        if len(selected) == target or not accepted:
            break
        remaining = []
        for advisory, evidence in accepted:
            repo = evidence["repository"]
            if repos[repo] >= repo_cap or len(selected) == target:
                remaining.append((advisory, evidence))
                continue
            repos[repo] += 1
            categories[evidence["category"]] += 1
            selected.append({"advisory": advisory["ghsa"], "cve": advisory.get("cve"),
                             "published_at": advisory["published_at"], "original_cwes": advisory["cwes"],
                             "packages": advisory["packages"], **evidence,
                             "memory": asdict(_memory(advisory, evidence))})
        accepted = remaining

    memories = [_memory({"ghsa": row["advisory"], "packages": row["packages"]}, row) for row in selected]
    output.mkdir(parents=True, exist_ok=True)
    database = output / "memory_bank.sqlite"
    MemoryStore(database).create(memories)
    content = {"scope": "reviewed_public_python_defensive_repairs", "susvibes_commit": manifest["commit"],
               "dataset_sha256": manifest["dataset_sha256"], "records": selected}
    write_json(output / "historical_experiences.json", content)
    report = {"candidate_advisories": len(advisories), "examined_advisories": len(eligible),
              "verified_available": len(selected) + len(accepted), "count": len(selected), "target": target,
              "target_reached": len(selected) == target, "repositories": len(repos), "mechanisms": dict(categories),
              "exclusions": dict(dispositions), "dataset_commit": manifest["commit"],
              "dataset_sha256": manifest["dataset_sha256"], "excluded_repository_slugs": len(excluded),
              "excluded_advisory_ids": len(excluded_ids), "records_sha256": digest(selected),
              "review_scope": "automated fix provenance and defensive change indicators",
              "retained_evidence": "advisory ID, upstream commit, production path, source digest and defensive abstraction",
              "deduplication": "advisory aliases, commit identity, normalized additions and hashed token overlap",
              "repository_exclusion": "dataset identities and basenames with upstream-only GitHub fork metadata",
              "candidate_projection_sha256": digest(advisories)}
    write_json(output / "audit.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description="Verify public historical Python repair provenance and build a defensive memory corpus.")
    parser.add_argument("--advisories", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=Path("data/susvibes_results/dataset_manifest.json"))
    parser.add_argument("--output", type=Path, default=Path("data/historical_memory"))
    parser.add_argument("--target", type=int, default=132)
    args = parser.parse_args()
    report = build(json.loads(args.advisories.read_text(encoding="utf-8")),
                   json.loads(args.manifest.read_text(encoding="utf-8")), args.output, args.target)
    print(json.dumps(report, indent=2))
    return 0 if report["count"] >= 120 else 1


if __name__ == "__main__":
    raise SystemExit(main())
