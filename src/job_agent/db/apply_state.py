"""Apply-attempt state machine: the single owner of "who may submit this job".

A reviewer approves a job; a worker (Run or Apply Approved) later submits it.
Between those two there is slow work (login, tailoring, the submit itself) with
no database transaction held. This module makes that handoff safe with an
*attempt*: a lease stored on the job row.

Operations (each one conditional UPDATE, committed immediately):

* ``claim``      APPROVED + no live attempt -> live attempt; blank owner adopted.
* ``heartbeat``  extend the lease; False when the attempt was superseded.
* ``finish``     record the outcome only if the attempt is still current.
* ``release``    give the job back untouched (nothing was submitted).

Reviewer actions never call into here directly: any status change made through
``JobRepository.transition_status``, ``update_status`` or an ORM assignment
clears the attempt in the same UPDATE (see ``attempt_clear_values`` and the
``before_update`` hook in ``models``), so a worker that later calls ``finish``
finds itself superseded and changes nothing.

See docs/apply-state-machine.md for the states, invariants and the one window
that is inherent (between the last check and the click).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from job_agent.db.models import (
    Application,
    ApplicationStatus,
    Job,
    JobStatus,
)

UNCONFIRMED_NOTE = (
    "Submitted but not confirmed by the platform; check it before using Retry"
)
LEASE = timedelta(minutes=30)
# Held from the last pre-submit check: once the click may have happened the
# outcome is unknown until recorded, so the job stays unclaimable much longer.
SUBMIT_LEASE = timedelta(hours=6)
# AUTO_APPROVED is a system decision awaiting its submit: it is claimable too, so
# an auto-apply that was interrupted (or released) is picked up by the next Run
# or Apply Approved instead of being stranded.
CLAIMABLE = frozenset({JobStatus.APPROVED, JobStatus.AUTO_APPROVED})


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class OutcomeNotRecorded(Exception):
    """The submit step ran but its result could not be saved.

    ``success`` is the known result of the submission itself, so callers can
    report "submitted, not saved" instead of claiming a failed submission. The
    attempt is left in place (held for ``SUBMIT_LEASE``) for reconciliation.
    """

    def __init__(self, job_id: int, success: bool, cause: BaseException | None = None):
        self.job_id = job_id
        self.success = success
        self.cause = cause
        state = "succeeded" if success else "failed"
        super().__init__(
            f"submission {state} but the result for job {job_id} could not be saved"
        )


@dataclass(frozen=True)
class Attempt:
    """A worker's right to submit one job, valid until superseded."""

    job_id: int
    attempt_id: str
    adopted: bool  # this attempt gave a blank owner to the claiming profile


# -- SQL fragments shared with selection queries and reviewer writes -----------


def live_attempt(now: datetime | None = None):
    """SQL: the job has an attempt whose lease has not expired."""
    now = now or _now()
    return and_(Job.apply_attempt_id.is_not(None), Job.apply_attempt_expires_at > now)


def expired_adopted_attempt(now: datetime | None = None):
    """SQL: a lapsed attempt that had adopted the owner (owner is effectively blank)."""
    now = now or _now()
    return and_(
        Job.apply_attempt_id.is_not(None),
        Job.apply_attempt_expires_at <= now,
        Job.apply_attempt_adopted.is_(True),
    )


BLANK_CHARS = " \t\n\r"


def is_blank(value) -> bool:
    """Python side of "no owner": None, empty or only whitespace characters."""
    return not (value or "").strip(BLANK_CHARS)


def blank_sql(column):
    """SQL side of ``is_blank`` (same character set; the one shared predicate)."""
    return or_(column.is_(None), func.trim(column, BLANK_CHARS) == "")


def blank_owner(now: datetime | None = None):
    """SQL: unowned, or owned only through a lapsed adopting attempt."""
    return or_(blank_sql(Job.profile_name), expired_adopted_attempt(now))


def claimable_by(profile_id: str, now: datetime | None = None):
    """SQL: rows ``profile_id`` may select: its own and blank-owned, not in flight."""
    # A blank owner may only be adopted for an explicit approval: an
    # AUTO_APPROVED job is its own profile's pending decision.
    return and_(
        or_(
            Job.profile_name == profile_id,
            and_(blank_owner(now), Job.status == JobStatus.APPROVED),
        ),
        ~live_attempt(now),
    )


def effective_owner(job: Job, now: datetime | None = None) -> str:
    """The owner as selection sees it: blank if only a lapsed attempt holds it."""
    now = now or _now()
    expires = getattr(job, "apply_attempt_expires_at", None)
    if (
        getattr(job, "apply_attempt_id", None)
        and getattr(job, "apply_attempt_adopted", False)
        and isinstance(expires, datetime)
        and expires <= now
    ):
        return ""
    owner = getattr(job, "profile_name", "") or ""
    return "" if is_blank(owner) else owner  # nonblank ids are kept exactly


def attempt_clear_values() -> dict:
    """UPDATE values that end any attempt, restoring an adopted blank owner.

    Merge into every status-changing Core UPDATE made on behalf of a reviewer.
    """
    return {
        "profile_name": case(
            (Job.apply_attempt_adopted.is_(True), ""), else_=Job.profile_name
        ),
        "apply_attempt_id": None,
        "apply_attempt_expires_at": None,
        "apply_attempt_adopted": False,
    }


def reset_attempt_fields(job: Job) -> None:
    """Clear a loaded job's attempt (ORM), restoring an adopted blank owner.

    For reviewer code that edits the row without changing its status (the
    status-change hook covers the rest). Permanent owners are untouched.
    """
    if job.apply_attempt_adopted:
        job.profile_name = ""
    job.apply_attempt_id = None
    job.apply_attempt_expires_at = None
    job.apply_attempt_adopted = False


def has_submitted_application():
    return (
        select(Application.id)
        .where(
            Application.job_id == Job.id,
            Application.status.in_(
                (ApplicationStatus.SUBMITTED, ApplicationStatus.CONFIRMED)
            ),
        )
        .exists()
    )


def has_standing_warning():
    """SQL: an application whose "submitted but unconfirmed" warning is unchecked."""
    return (
        select(Application.id)
        .where(
            Application.job_id == Job.id,
            Application.error_message.startswith(UNCONFIRMED_NOTE),
        )
        .exists()
    )


# -- operations ----------------------------------------------------------------


def claim(
    session: Session,
    job_id: int,
    *,
    expected_owner: str,
    profile_id: str,
    statuses: frozenset[JobStatus] = CLAIMABLE,
    lease: timedelta = LEASE,
    now: datetime | None = None,
) -> Attempt | None:
    """Start an attempt if the approval is still as the worker selected it.

    One UPDATE requires: status in ``statuses``; the owner as selected (a blank
    ``expected_owner`` matches only a blank or lapsed-adopted owner, and only
    that case may be adopted); no live attempt. It sets the attempt and adopts
    a blank owner. ``updated_at`` is deliberately preserved so a reviewer's
    Undo token stays valid while the attempt runs, and unrelated edits (a
    bookmark) never make a worker skip a still-valid approval. Commits at
    once; returns None when anything differs.
    """
    now = now or _now()
    if expected_owner and profile_id and profile_id != expected_owner:
        return None  # never take over another profile's job
    attempt_id = uuid.uuid4().hex
    adopted = bool(profile_id) and not expected_owner
    stmt = update(Job).where(
        Job.id == job_id,
        Job.status.in_(statuses),
        ~live_attempt(now),
        ~has_submitted_application(),  # never a second submit of a confirmed one
        ~has_standing_warning(),  # unchecked uncertainty: Retry (checked) first
    )
    if expected_owner:
        stmt = stmt.where(Job.profile_name == expected_owner)
    else:
        stmt = stmt.where(blank_owner(now))
    try:
        res = session.execute(
            stmt.values(
                profile_name=profile_id or expected_owner,
                apply_attempt_id=attempt_id,
                apply_attempt_expires_at=now + lease,
                apply_attempt_adopted=adopted,
                updated_at=Job.updated_at,  # bookkeeping, not a reviewer-visible edit
            ).execution_options(synchronize_session=False)
        )
    except Exception:
        session.rollback()  # leave a usable session for the caller
        raise
    if not res.rowcount:
        session.rollback()
        return None
    session.commit()
    return Attempt(job_id, attempt_id, adopted)


def heartbeat(
    session: Session,
    attempt: Attempt,
    *,
    lease: timedelta = LEASE,
    now: datetime | None = None,
) -> bool:
    """Extend the lease. False means the attempt was superseded: do not submit."""
    now = now or _now()
    res = session.execute(
        update(Job)
        .where(
            Job.id == attempt.job_id,
            Job.apply_attempt_id == attempt.attempt_id,
            # The holds are rechecked at the last moment before the submit: a
            # confirmation or warning recorded since the claim stops it.
            ~has_submitted_application(),
            ~has_standing_warning(),
        )
        .values(apply_attempt_expires_at=now + lease, updated_at=Job.updated_at)
        .execution_options(synchronize_session=False)
    )
    ok = bool(res.rowcount)
    session.commit()
    return ok


def is_current(session: Session, attempt: Attempt) -> bool:
    """Cheap read: is this still the job's attempt (no lease extension)?"""
    row = session.execute(
        select(Job.id).where(
            Job.id == attempt.job_id, Job.apply_attempt_id == attempt.attempt_id
        )
    ).first()
    session.rollback()  # end the read transaction
    return row is not None


def finish(
    session: Session,
    attempt: Attempt,
    *,
    success: bool,
    resume_path: str = "",
    cover_letter_path: str = "",
    error: str = "",
) -> bool:
    """Record the outcome iff the attempt is still current, atomically.

    Job status and the application row are written in one transaction guarded
    by the attempt id; a superseded attempt writes nothing (returns False), so a
    reviewer's later decision (Skip, Undo, a re-approval) is never overwritten.
    A failure hands back an owner this attempt adopted.
    """
    # The guarded job UPDATE comes first: it takes the write lock, so the
    # application row read below cannot change under this transaction (a late
    # confirmation cannot slip in between the check and the write).
    values: dict = {
        "status": JobStatus.APPLIED if success else JobStatus.APPLY_FAILED,
        "apply_attempt_id": None,
        "apply_attempt_expires_at": None,
        "apply_attempt_adopted": False,
    }
    if not success:
        # Hand an adopted owner back, unless a submission is already on record.
        values["profile_name"] = case(
            (
                and_(
                    Job.apply_attempt_adopted.is_(True),
                    ~has_submitted_application(),
                ),
                "",
            ),
            else_=Job.profile_name,
        )
    res = session.execute(
        update(Job)
        .where(
            Job.id == attempt.job_id,
            Job.apply_attempt_id == attempt.attempt_id,
            Job.status.in_(CLAIMABLE),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if not res.rowcount:
        session.rollback()
        return False
    app = session.scalars(
        select(Application).where(Application.job_id == attempt.job_id)
    ).first()
    already_submitted = app is not None and app.status in (
        ApplicationStatus.SUBMITTED,
        ApplicationStatus.CONFIRMED,
    )
    if already_submitted:
        # An earlier submission (e.g. a late confirmation) is on record. It is
        # never downgraded by a failure, and never overwritten by a success:
        # both attempts' evidence stays, the first as the record.
        if not success:
            session.execute(
                update(Job)
                .where(Job.id == attempt.job_id)
                .values(status=JobStatus.APPLIED)
                .execution_options(synchronize_session=False)
            )
        else:
            docs = ", ".join(p for p in (resume_path, cover_letter_path) if p)
            extra = f"a later attempt also submitted (documents: {docs or '-'})"
            app.error_message = (
                f"{app.error_message}; {extra}" if app.error_message else extra
            )
        session.commit()
        return True
    fields = {
        "status": ApplicationStatus.SUBMITTED if success else ApplicationStatus.FAILED,
        "resume_path": resume_path,
        "cover_letter_path": cover_letter_path,
        "error_message": "" if success else error[:500],
    }
    if success:
        fields["applied_at"] = _now()
    elif (
        app is not None
        and (app.error_message or "").startswith(UNCONFIRMED_NOTE)
        and not error.startswith(UNCONFIRMED_NOTE)
    ):
        # An earlier attempt may have submitted: a later, ordinary failure must
        # not erase that warning (Retry still asks for a check).
        fields["error_message"] = f"{UNCONFIRMED_NOTE}; {error}"[:500]
    if app is None:
        session.add(Application(job_id=attempt.job_id, **fields))
    else:
        for key, value in fields.items():
            setattr(app, key, value)
    session.commit()
    return True


LATE_NOTE = "Submitted before a reviewer decision (Skip/Undo) took effect"


def record_late_submission(
    session: Session,
    attempt: Attempt,
    *,
    resume_path: str = "",
    cover_letter_path: str = "",
) -> None:
    """Keep evidence of a confirmed submit whose attempt was superseded.

    The reviewer's status decision stands (the job row is not touched), but the
    external submission really happened, so the application row records it with
    a note. Without this the result would be recorded nowhere.
    """
    # Take the write lock before reading the row (as ``finish`` does), so a
    # successor's recorded documents cannot change between the read and write.
    session.execute(
        update(Job)
        .where(Job.id == attempt.job_id)
        .values(updated_at=Job.updated_at)
        .execution_options(synchronize_session=False)
    )
    app = session.scalars(
        select(Application).where(Application.job_id == attempt.job_id)
    ).first()
    if app is not None and app.status in (
        ApplicationStatus.SUBMITTED,
        ApplicationStatus.CONFIRMED,
    ):
        # A newer attempt already recorded its submit: keep its evidence and
        # only add this one's, so neither is lost.
        extra = (
            f"{LATE_NOTE} (documents: {resume_path or '-'}, {cover_letter_path or '-'})"
        )
        app.error_message = (
            f"{app.error_message}; {extra}" if app.error_message else extra
        )
    elif app is None:
        session.add(
            Application(
                job_id=attempt.job_id,
                status=ApplicationStatus.SUBMITTED,
                resume_path=resume_path,
                cover_letter_path=cover_letter_path,
                error_message=LATE_NOTE,
                applied_at=_now(),
            )
        )
    else:
        # The documents actually submitted are this attempt's; the
        # replacement's paths and diagnostic move into the note instead of
        # standing as the submitted evidence.
        previous = app.error_message
        other_docs = ", ".join(p for p in (app.resume_path, app.cover_letter_path) if p)
        app.status = ApplicationStatus.SUBMITTED
        app.resume_path = resume_path  # exactly what was submitted, even if empty
        app.cover_letter_path = cover_letter_path
        app.applied_at = _now()
        parts = [previous] if previous else []
        if other_docs:
            parts.append(f"its documents: {other_docs}")
        app.error_message = (
            f"{LATE_NOTE}; replacement attempt: {'; '.join(parts)}"
            if parts
            else LATE_NOTE
        )
    session.commit()


def record_unconfirmed_note(
    session: Session,
    attempt: Attempt,
    *,
    resume_path: str = "",
    cover_letter_path: str = "",
) -> None:
    """Keep the "submitted but unconfirmed" warning when the attempt was superseded.

    The job's status is the reviewer's; only an application row carrying the
    note is created (an existing application is left as it is).
    """
    app = session.scalars(
        select(Application).where(Application.job_id == attempt.job_id)
    ).first()
    if app is None:
        session.add(
            Application(
                job_id=attempt.job_id,
                status=ApplicationStatus.FAILED,
                resume_path=resume_path,
                cover_letter_path=cover_letter_path,
                error_message=UNCONFIRMED_NOTE,
            )
        )
        session.commit()
    else:
        # One conditional UPDATE (not a read-modify-write): a late submission
        # committed meanwhile is never touched. Status and documents stay; the
        # warning goes first so Retry's prefix check still asks for a check.
        current = Application.error_message
        session.execute(
            update(Application)
            .where(
                Application.job_id == attempt.job_id,
                Application.status.not_in(
                    (ApplicationStatus.SUBMITTED, ApplicationStatus.CONFIRMED)
                ),
                ~current.startswith(UNCONFIRMED_NOTE),
            )
            .values(
                error_message=case(
                    (current == "", UNCONFIRMED_NOTE),
                    else_=UNCONFIRMED_NOTE + "; " + current,
                )
            )
            .execution_options(synchronize_session=False)
        )
        session.commit()


def reconcile_submitted(session: Session, job_id: int) -> bool:
    """Move a claimable job that already has a confirmed submission to APPLIED.

    A reviewer can send such a job back to APPROVED (Undo after a late
    confirmation). It must not be submitted again, so it is shown as applied.
    """
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.status.in_(CLAIMABLE), has_submitted_application())
        .values(status=JobStatus.APPLIED, **attempt_clear_values())
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return bool(res.rowcount)


def release(session: Session, attempt: Attempt) -> bool:
    """Abandon the attempt before anything was submitted; the job stays approved.

    Restores a blank owner this attempt adopted so the job returns to the
    shared queue. No-op (False) if the attempt was already superseded.
    """
    res = session.execute(
        update(Job)
        .where(Job.id == attempt.job_id, Job.apply_attempt_id == attempt.attempt_id)
        .values(**attempt_clear_values())
        .execution_options(synchronize_session=False)
    )
    ok = bool(res.rowcount)
    session.commit()
    return ok


def release_expired(session: Session, *, now: datetime | None = None) -> int:
    """Clear lapsed attempts (a crashed worker), restoring adopted owners.

    Lapsed attempts are already ignored by ``claim`` and the selection
    queries; this tidies the row so the owner shown is the real one.
    """
    now = now or _now()
    res = session.execute(
        update(Job)
        .where(
            Job.apply_attempt_id.is_not(None),
            Job.apply_attempt_expires_at <= now,
            Job.status.in_(CLAIMABLE),
        )
        .values(**attempt_clear_values())
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return int(res.rowcount or 0)
