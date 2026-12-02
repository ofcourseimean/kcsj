import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from hashlib import blake2b
from math import sqrt
from pathlib import Path

from src.m1_memory.two_tier_verifier import patch_text
from src.schemas import EvidenceAnchor, SecurityMemoryItem


def terms(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def local_vector(text: str) -> dict[int, float]:
    vector: Counter = Counter()
    tokens = terms(text)
    for feature in [*tokens, *(f"{a} {b}" for a, b in zip(tokens, tokens[1:]))]:
        index = int.from_bytes(blake2b(feature.encode(), digest_size=2).digest(), "little") % 4096
        vector[index] += 1
    norm = sqrt(sum(value ** 2 for value in vector.values()))
    return {key: value / norm for key, value in vector.items()} if norm else {}


class MemoryStore:
    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)

    def create(self, memories: list[SecurityMemoryItem]):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    memory_id TEXT PRIMARY KEY, payload TEXT NOT NULL, vector TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(memory_id UNINDEXED, body);
                CREATE VIRTUAL TABLE IF NOT EXISTS patch_fts USING fts5(memory_id UNINDEXED, body);
            """)
            db.execute("DELETE FROM memories")
            db.execute("DELETE FROM memory_fts")
            db.execute("DELETE FROM patch_fts")
            for item in memories:
                if item.review_status not in {"auto_evidence_pass", "approved", "conditional"}:
                    continue
                db.execute("INSERT INTO memories VALUES (?, ?, ?)", (
                    item.memory_id, json.dumps(asdict(item)), json.dumps(local_vector(item.search_text)),
                ))
                db.execute("INSERT INTO memory_fts VALUES (?, ?)", (item.memory_id, item.search_text))
                db.execute("INSERT INTO patch_fts VALUES (?, ?)", (
                    item.memory_id, patch_text(item.evidence.before, item.evidence.after),
                ))

    def entries(self) -> list[tuple[SecurityMemoryItem, dict[int, float]]]:
        with closing(self._read()) as db:
            rows = db.execute("SELECT payload, vector FROM memories ORDER BY memory_id").fetchall()
        entries = []
        for payload, vector in rows:
            item = json.loads(payload)
            item["evidence"] = EvidenceAnchor(**item["evidence"])
            entries.append((SecurityMemoryItem(**item), {int(k): v for k, v in json.loads(vector).items()}))
        return entries

    def lexical(self, query: str, *, patches: bool = False) -> dict[str, float]:
        words = sorted(set(terms(query)))[:128]
        if not words:
            return {}
        expression = " OR ".join(f'"{word}"' for word in words)
        table = "patch_fts" if patches else "memory_fts"
        with closing(self._read()) as db:
            rows = db.execute(f"SELECT memory_id, bm25({table}) FROM {table} WHERE {table} MATCH ?",
                              (expression,)).fetchall()
        magnitudes = {key: max(-raw, 0.0) for key, raw in rows}
        maximum = max(magnitudes.values(), default=0.0)
        return {key: value / maximum for key, value in magnitudes.items()} if maximum else {}
