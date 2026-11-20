from contextlib import contextmanager
from contextvars import ContextVar

from dataclasses import dataclass, field

from app.domain.models import Evidence, Trip


@dataclass
class RevisionBranch:
    trip: Trip
    evidence: dict[str, Evidence] = field(default_factory=dict)


_branch: ContextVar[RevisionBranch | None] = ContextVar("isolated_revision", default=None)


def revision_branch():
    return _branch.get()


def revision_trip():
    branch = revision_branch()
    return branch.trip if branch else None


def save_revision_trip(trip):
    revision_branch().trip = trip
    return trip


@contextmanager
def revision_scope(trip):
    token = _branch.set(RevisionBranch(trip.model_copy(deep=True)))
    try:
        yield
    finally:
        _branch.reset(token)
