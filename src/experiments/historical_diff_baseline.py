"""Measure aggregate retrieval on the frozen defensive repairs with transient FTS indexes."""

import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from urllib.request import Request, urlopen

from src.experiments.freeze_dataset_split import write_json
from src.experiments.historical_validation import applicable, corpus, fixed_queries, load_validation, ranking
from src.experiments.prepare_historical_pilot import VALIDATION as VALIDATION_SPLIT
from src.experiments.prepare_susvibes_main import HISTORY, MANIFEST, OUTPUT, VALIDATION
from src.experiments.stats_and_attribution import _read_json
from src.m1_memory.memory_store import terms


def _pinned_diff(record):
    repository, commit = record["repository"], record["commit"]
    if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repository) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return "invalid_identity", None
    location = f"https://github.com/{repository}/commit/{commit}.patch"
    request = Request(location, headers={"User-Agent": "defensive-research-history-catalog"})
    for _ in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                if response.geturl().casefold() != location:
                    return "redirected", None
                raw = response.read(550001)
            break
        except OSError:
            continue
    else:
        return "unavailable", None
    if len(raw) > 550000 or sha256(raw).hexdigest() != record["commit_patch_sha256"]:
        return "checksum_mismatch", None
    _, marker, body = raw.decode("utf-8", errors="replace").partition("\ndiff --git ")
    return ("verified", body) if marker else ("missing_diff", None)


def measure(queries, history, retriever):
    ids = sorted(history)
    structured = {entry.memory_id: entry.search_text for entry, _ in retriever.entries}
    status = Counter()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store = MEMORY")
        db.execute("CREATE VIRTUAL TABLE raw_diff USING fts5(body, content='')")
        db.execute("CREATE VIRTUAL TABLE structured USING fts5(body, content='')")
        with ThreadPoolExecutor(max_workers=8) as pool:
            ordered = pool.map(_pinned_diff, (history[key] for key in ids))
            for number, (key, (state, text)) in enumerate(zip(ids, ordered, strict=True), 1):
                status[state] += 1
                if text is not None:
                    db.execute("INSERT INTO raw_diff(rowid, body) VALUES (?, ?)", (number, text))
                    db.execute("INSERT INTO structured(rowid, body) VALUES (?, ?)", (number, structured[key]))
        for query in queries:
            words = sorted(set(terms(query["query"])))[:128]
            search = " OR ".join(f'"{word}"' for word in words)
            for table in ("raw_diff", "structured"):
                found = [] if not search else db.execute(
                    f"SELECT rowid, bm25({table}) FROM {table} WHERE {table} MATCH ?", (search,)
                ).fetchall()
                query[table] = [ids[row - 1] for row, _ in sorted(found, key=lambda x: (x[1], ids[x[0] - 1]))]
    return {
        "status": "complete" if status["verified"] == len(ids) else "partial",
        "scope": "fixed defensive queries, identical verified document set for both BM25 indexes",
        "documents_expected": len(ids), "documents_indexed": status["verified"], "document_checks": dict(status),
        "raw_diff_bm25": ranking(queries, "raw_diff") if status["verified"] else None,
        "structured_bm25": ranking(queries, "structured") if status["verified"] else None,
    }


def main():
    manifest = _read_json(MANIFEST)
    history, retriever, provenance = corpus(HISTORY, manifest)
    _, _, fixtures, refs, labels = load_validation(VALIDATION, VALIDATION_SPLIT, OUTPUT / "validation_annotations.json")
    eligible = {key: applicable(history, labels, target) for key, (_, target, _) in fixtures.items()}
    queries = fixed_queries(fixtures, refs, eligible, retriever)
    result = measure(queries, history, retriever) | {"records_sha256": provenance["records_sha256"]}
    path = OUTPUT / "e1_raw_diff_baseline.json"
    write_json(path, result)
    print(f"Indexed {result['documents_indexed']}/{result['documents_expected']} pinned repairs; {path}")


if __name__ == "__main__":
    main()
