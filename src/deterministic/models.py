"""A successful parse supplies one operation, one local ID and an optional chain selection."""

from dataclasses import dataclass
from enum import StrEnum


class Decision(StrEnum):
    EXECUTE = "EXECUTE"
    CLARIFY = "CLARIFY"
    DEFER = "DEFER"


class Operation(StrEnum):
    LIST_CHAINS = "LIST_CHAINS"
    COUNT_CHAINS = "COUNT_CHAINS"
    GET_CHAIN = "GET_CHAIN"
    LIST_NARRATORS = "LIST_NARRATORS"
    GET_FIRST_NARRATOR = "GET_FIRST_NARRATOR"
    GET_LAST_NARRATOR = "GET_LAST_NARRATOR"
    COMPARE_CHAINS = "COMPARE_CHAINS"
    COMPARE_SELECTED_CHAINS = "COMPARE_SELECTED_CHAINS"
    SHARED_NARRATORS = "SHARED_NARRATORS"
    UNIQUE_NARRATORS = "UNIQUE_NARRATORS"
    SHARED_TRANSMISSIONS = "SHARED_TRANSMISSIONS"
    DIVERGENCE_POINTS = "DIVERGENCE_POINTS"
    CONVERGENCE_POINTS = "CONVERGENCE_POINTS"


COMPARISONS = frozenset({
    Operation.COMPARE_CHAINS, Operation.COMPARE_SELECTED_CHAINS,
    Operation.SHARED_NARRATORS, Operation.UNIQUE_NARRATORS, Operation.SHARED_TRANSMISSIONS,
    Operation.DIVERGENCE_POINTS, Operation.CONVERGENCE_POINTS,
})


@dataclass(frozen=True, slots=True)
class Query:
    decision: Decision
    matched_rule: str
    operation: Operation | None = None
    hadith_id: int | None = None
    sanad_no: int | None = None
    id_type: str = "LOCAL_ID"
    sanad_nos: tuple[int, ...] = ()

    @property
    def requires_companion(self) -> bool:
        return self.matched_rule in {"companion", "companion_by_role"}

    def __post_init__(self):
        if self.id_type != "LOCAL_ID":
            raise ValueError("Only local hadith identifiers are supported")
        if self.decision == Decision.EXECUTE:
            if not isinstance(self.operation, Operation) or self.hadith_id is None:
                raise ValueError("Execution requires an operation and a local ID")
            if type(self.hadith_id) is not int or not 0 <= self.hadith_id < 2**63:
                raise ValueError("Expected a non-negative SQLite integer")
            if (self.operation == Operation.GET_CHAIN) != (self.sanad_no is not None):
                raise ValueError("Only GET_CHAIN takes a required sanad number")
            if self.sanad_nos:
                if self.operation not in COMPARISONS or self.operation == Operation.COMPARE_CHAINS:
                    raise ValueError("Selection requires a scoped comparison")
                if (len(set(self.sanad_nos)) != len(self.sanad_nos) or len(self.sanad_nos) < 2
                        or any(type(n) is not int or n < 0 for n in self.sanad_nos)):
                    raise ValueError("At least two distinct chain numbers required")
            elif self.operation == Operation.COMPARE_SELECTED_CHAINS:
                raise ValueError("Missing chain selection")
