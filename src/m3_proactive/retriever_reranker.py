from dataclasses import dataclass

from src.m1_memory.memory_store import MemoryStore, local_vector, terms
from src.schemas import RiskCandidate, SecurityMemoryItem


@dataclass(frozen=True)
class RankedMemory:
    memory: SecurityMemoryItem
    hybrid_score: float
    relevance: float


class Retriever:
    def __init__(self, store: MemoryStore):
        self.store = store
        self.entries = store.entries()

    def rank(self, query: str, risk: RiskCandidate, *, top_k: int = 8) -> list[RankedMemory]:
        lexical = self.store.lexical(query)
        vector = local_vector(query)
        query_terms = set(terms(query))
        ranked = []
        for memory, stored_vector in self.entries:
            similarity = sum(value * stored_vector.get(key, 0.0) for key, value in vector.items())
            hybrid = 0.5 * lexical.get(memory.memory_id, 0.0) + 0.5 * similarity
            if not hybrid:
                continue
            matching_mechanism = memory.cwe == risk.cwe and memory.mechanism == risk.mechanism
            context = set(terms(memory.scene + " " + memory.trigger))
            compatibility = len(query_terms & context) / len(context) if context else 0.0
            relevance = 0.5 * matching_mechanism + 0.35 * compatibility + 0.15 * memory.q_evi_score
            ranked.append(RankedMemory(memory, hybrid, relevance))
        return sorted(ranked, key=lambda row: (-row.hybrid_score, row.memory.memory_id))[:top_k]

    def rerank(self, query: str, risk: RiskCandidate) -> list[RankedMemory]:
        return sorted(self.rank(query, risk), key=lambda row: (-row.relevance, -row.hybrid_score, row.memory.memory_id))
