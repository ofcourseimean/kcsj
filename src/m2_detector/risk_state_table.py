from src.schemas import RiskCandidate


class RiskStateTable:
    def __init__(self):
        self.active: dict[str, RiskCandidate] = {}

    def update(self, candidates: list[RiskCandidate], *, source_edited: bool = False
               ) -> tuple[list[RiskCandidate], dict[str, str]]:
        delta, statuses = [], {}
        for candidate in candidates:
            key = candidate.entity_key
            previous = self.active.get(key)
            if candidate.state == "mitigated":
                self.active.pop(key, None)
                statuses[key] = "mitigated"
                continue
            keep_previous = (previous and candidate.state == "review"
                             and (previous.state == "guard_removed"
                                  or previous.state == "parse_uncertain" and not source_edited))
            if keep_previous:
                statuses[key] = "unchanged"
                continue
            changed = previous and (previous.state != candidate.state or
                                    previous.fingerprint and candidate.fingerprint and
                                    previous.fingerprint != candidate.fingerprint)
            if previous is None or changed:
                delta.append(candidate)
                statuses[key] = "new" if previous is None else "changed"
            else:
                statuses[key] = "unchanged"
            self.active[key] = candidate
        return delta, statuses
