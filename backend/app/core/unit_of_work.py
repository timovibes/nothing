"""
one database transaction per business operation. A service wraps its writes in
`with unit_of_work(db):` and everything inside either commits together or rolls back
together. Repositories only add and flush; they never commit.

Units of work nest: an inner one (a service calling another service) joins the outer
transaction, and only the outermost commits. Anything with a side effect outside the
database, like sending an email, is registered with after_commit() so it only happens
once the data it describes is safely stored.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_DEPTH_KEY = "unit_of_work_depth"
_AFTER_COMMIT_KEY = "unit_of_work_after_commit"


@contextmanager
def unit_of_work(db: Session) -> Iterator[Session]:
    depth = db.info.get(_DEPTH_KEY, 0)
    db.info[_DEPTH_KEY] = depth + 1
    try:
        yield db
    except BaseException:
        db.info[_DEPTH_KEY] = depth
        if depth == 0:
            _discard(db)
        raise
    db.info[_DEPTH_KEY] = depth
    if depth > 0:
        return  # the outer unit of work commits

    try:
        db.commit()
    except BaseException:
        _discard(db)
        raise

    for callback in db.info.pop(_AFTER_COMMIT_KEY, []):
        try:
            callback()
        except Exception:
            # The transaction is already committed; failing the request now would tell the
            # caller a stored payment failed. Log it instead. PR 1.7's outbox replaces this.
            logger.exception("after-commit callback %r failed", callback)


def after_commit(db: Session, callback: Callable[[], None]) -> None:
    """Runs callback once the current unit of work commits, and never if it rolls back."""
    require_unit_of_work(db)
    db.info.setdefault(_AFTER_COMMIT_KEY, []).append(callback)


def in_unit_of_work(db: Session) -> bool:
    return db.info.get(_DEPTH_KEY, 0) > 0


def require_unit_of_work(db: Session) -> None:
    """For code that only flushes: without a unit of work around it, nothing would ever commit."""
    if not in_unit_of_work(db):
        raise RuntimeError("this write must run inside unit_of_work(db), or it is never committed")


def _discard(db: Session) -> None:
    db.info.pop(_AFTER_COMMIT_KEY, None)
    db.rollback()


@event.listens_for(Session, "before_commit")
def _refuse_commit_inside_unit_of_work(session: Session) -> None:
    # A stray commit() inside a unit of work would make half of it permanent before the rest
    # has run, which is the exact bug this module exists to prevent. Fail loudly instead.
    if in_unit_of_work(session):
        raise RuntimeError("commit() called inside unit_of_work(db); let the unit of work commit")
