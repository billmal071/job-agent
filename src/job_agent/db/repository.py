"""CRUD operations for database models."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from job_agent.db import apply_state
from job_agent.db.models import (
    AgentRun,
    Application,
    ApplicationStatus,
    Job,
    JobStatus,
    MatchResult,
    OutreachMessage,
    OutreachStatus,
    Platform,
    PlatformCredential,
    RunStatus,
)


class JobRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> Job:
        job = Job(**kwargs)
        self.session.add(job)
        self.session.flush()
        return job

    def get_by_id(self, job_id: int) -> Job | None:
        return self.session.get(Job, job_id)

    def get_by_external_id(self, external_id: str, platform: Platform) -> Job | None:
        stmt = select(Job).where(
            Job.external_id == external_id, Job.platform == platform
        )
        return self.session.scalars(stmt).first()

    def exists(self, external_id: str, platform: Platform) -> bool:
        return self.get_by_external_id(external_id, platform) is not None

    def list_by_status(
        self,
        status: JobStatus,
        limit: int = 100,
        offset: int = 0,
        exclude_platforms: Iterable[Platform] | None = None,
        platforms: Iterable[Platform] | None = None,
        profile_name: str | None = None,
        claimable_by: str | None = None,
        statuses: Iterable[JobStatus] | None = None,
    ) -> list[Job]:
        """List jobs by status (or by any of ``statuses`` when given).

        ``claimable_by=profile_id`` keeps only jobs that profile owns plus
        unowned (blank) ones that no worker is mid-submit on, filtered in SQL
        before the limit. Jobs owned by any other value are never claimable:
        the owner may be a CLI profile this process cannot see.
        """
        stmt = select(Job).where(
            Job.status.in_(list(statuses)) if statuses else Job.status == status
        )
        if exclude_platforms:
            stmt = stmt.where(Job.platform.not_in(list(exclude_platforms)))
        if platforms is not None:
            stmt = stmt.where(Job.platform.in_(list(platforms)))
        if profile_name is not None:
            stmt = stmt.where(Job.profile_name == profile_name)
        if claimable_by is not None:
            stmt = stmt.where(apply_state.claimable_by(claimable_by))
        stmt = stmt.order_by(Job.discovered_at.desc()).limit(limit).offset(offset)
        return list(self.session.scalars(stmt).all())

    def count_approved_owned_by_others(
        self, profile_id: str, exclude_platforms: Iterable[Platform] = ()
    ) -> int:
        """APPROVED jobs owned by some profile other than ``profile_id``."""
        stmt = select(func.count()).where(
            Job.status.in_(apply_state.CLAIMABLE),
            Job.profile_name.is_not(None),
            Job.profile_name != "",
            Job.profile_name != profile_id,
            ~apply_state.expired_adopted_attempt(),
        )
        if exclude_platforms:
            stmt = stmt.where(Job.platform.not_in(list(exclude_platforms)))
        return int(self.session.scalar(stmt) or 0)

    def count_by_statuses(
        self, statuses: Iterable[JobStatus], exclude_platforms: Iterable[Platform] = ()
    ) -> int:
        stmt = select(func.count()).where(Job.status.in_(list(statuses)))
        if exclude_platforms:
            stmt = stmt.where(Job.platform.not_in(list(exclude_platforms)))
        return int(self.session.scalar(stmt) or 0)

    def count_claimable_by_platform(
        self, platforms: Iterable[Platform], profile_name: str
    ) -> dict[Platform, int]:
        """Approved (claimable) jobs of ``profile_name`` per given platform."""
        stmt = (
            select(Job.platform, func.count())
            .where(
                Job.status.in_(apply_state.CLAIMABLE),
                Job.platform.in_(list(platforms)),
                apply_state.claimable_by(profile_name),
            )
            .group_by(Job.platform)
        )
        return {plat: n for plat, n in self.session.execute(stmt)}

    def list_queued(self, limit: int = 50) -> list[Job]:
        return self.list_by_status(JobStatus.QUEUED, limit=limit)

    def _filtered(
        self,
        stmt,
        platform: Platform | None,
        status: JobStatus | None,
        bookmarked: bool | None,
        score_min: float | None,
        score_max: float | None,
    ):
        if platform:
            stmt = stmt.where(Job.platform == platform)
        if status:
            stmt = stmt.where(Job.status == status)
        if bookmarked is not None:
            stmt = stmt.where(Job.bookmarked == bookmarked)
        if score_min is not None or score_max is not None:
            stmt = stmt.join(MatchResult, MatchResult.job_id == Job.id)
            if score_min is not None:
                stmt = stmt.where(MatchResult.score >= score_min)
            if score_max is not None:
                stmt = stmt.where(MatchResult.score <= score_max)
        return stmt

    def list_all(
        self,
        platform: Platform | None = None,
        status: JobStatus | None = None,
        bookmarked: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        score_min: float | None = None,
        score_max: float | None = None,
    ) -> list[Job]:
        stmt = self._filtered(
            select(Job), platform, status, bookmarked, score_min, score_max
        )
        stmt = (
            stmt.order_by(Job.discovered_at.desc(), Job.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(self.session.scalars(stmt).all())

    def count_all(
        self,
        platform: Platform | None = None,
        status: JobStatus | None = None,
        bookmarked: bool | None = None,
        score_min: float | None = None,
        score_max: float | None = None,
    ) -> int:
        stmt = self._filtered(
            select(func.count(Job.id)),
            platform,
            status,
            bookmarked,
            score_min,
            score_max,
        )
        return self.session.scalar(stmt) or 0

    def update_status(self, job_id: int, status: JobStatus) -> Job | None:
        job = self.get_by_id(job_id)
        if job:
            job.status = status
            self.session.flush()
        return job

    def transition_status(
        self,
        job_id: int,
        new: JobStatus,
        allowed_from: frozenset[JobStatus],
        *,
        expected_updated_at: datetime | None = None,
        require_no_attempt: bool = False,
    ) -> bool:
        """Atomic compare-and-set: update only if current status is allowed.

        ``require_no_attempt`` additionally refuses a job a worker is mid-submit
        on (for system fallbacks that must not cancel someone's live attempt;
        reviewer actions leave it off and thereby supersede the attempt).


        With ``expected_updated_at`` the row must also be unchanged since that
        write (every update bumps ``updated_at``), which binds the change to one
        specific earlier transition rather than just its resulting status.

        Returns True if a row was updated.
        """
        stmt = update(Job).where(Job.id == job_id, Job.status.in_(allowed_from))
        if expected_updated_at is not None:
            stmt = stmt.where(Job.updated_at == expected_updated_at)
        if require_no_attempt:
            stmt = stmt.where(~apply_state.live_attempt())
        result = self.session.execute(
            stmt.values(
                status=new, **apply_state.attempt_clear_values()
            ).execution_options(synchronize_session=False)
        )
        self.session.flush()
        return result.rowcount > 0

    def toggle_bookmark(self, job_id: int) -> Job | None:
        """Toggle the bookmarked flag on a job. Returns updated job or None."""
        job = self.get_by_id(job_id)
        if job:
            job.bookmarked = not job.bookmarked
            self.session.flush()
        return job

    def count_by_status(self) -> dict[str, int]:
        stmt = select(Job.status, func.count(Job.id)).group_by(Job.status)
        return {status.value: count for status, count in self.session.execute(stmt)}

    def find_by_dedupe_key(
        self, key: str, exclude: tuple[str, Platform] | None = None
    ) -> Job | None:
        """Earliest stored job with this dedupe key (optionally excluding one posting)."""
        stmt = select(Job).where(Job.dedupe_key == key)
        if exclude is not None:
            ext_id, platform = exclude
            stmt = stmt.where(
                ~((Job.external_id == ext_id) & (Job.platform == platform))
            )
        return self.session.scalars(
            stmt.order_by(Job.discovered_at.asc()).limit(1)
        ).first()

    def find_cross_platform_duplicate(
        self, title: str, company: str, platform: Platform
    ) -> Job | None:
        """Find an existing job with the same title+company on a different platform."""
        norm_title = title.strip().lower()
        norm_company = company.strip().lower()
        stmt = (
            select(Job)
            .where(
                func.lower(func.trim(Job.title)) == norm_title,
                func.lower(func.trim(Job.company)) == norm_company,
                Job.platform != platform,
            )
            .order_by(Job.discovered_at.asc())
            .limit(1)
        )
        return self.session.scalars(stmt).first()


class MatchResultRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(
        self,
        job_id: int,
        score: float,
        reasoning: str = "",
        matched_skills: list[str] | None = None,
        missing_skills: list[str] | None = None,
        role_fit: str = "",
        red_flags: list[str] | None = None,
        content_hash: str | None = None,
    ) -> MatchResult:
        result = MatchResult(
            content_hash=content_hash,
            job_id=job_id,
            score=score,
            reasoning=reasoning,
            matched_skills=json.dumps(matched_skills or []),
            missing_skills=json.dumps(missing_skills or []),
            role_fit=role_fit,
            red_flags=json.dumps(red_flags or []),
        )
        self.session.add(result)
        self.session.flush()
        return result

    def get_by_job_id(self, job_id: int) -> MatchResult | None:
        stmt = select(MatchResult).where(MatchResult.job_id == job_id)
        return self.session.scalars(stmt).first()

    def get_by_content_hash(self, content_hash: str) -> MatchResult | None:
        stmt = (
            select(MatchResult)
            .where(MatchResult.content_hash == content_hash)
            .order_by(MatchResult.id)
        )
        return self.session.scalars(stmt).first()


class ApplicationRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(self, job_id: int, **kwargs) -> Application:
        app = Application(job_id=job_id, **kwargs)
        self.session.add(app)
        self.session.flush()
        return app

    def create_or_update(self, job_id: int, **kwargs) -> Application:
        existing = self.get_by_job_id(job_id)
        if existing:
            for key, value in kwargs.items():
                setattr(existing, key, value)
            self.session.flush()
            return existing
        return self.create(job_id=job_id, **kwargs)

    def get_by_job_id(self, job_id: int) -> Application | None:
        stmt = select(Application).where(Application.job_id == job_id)
        return self.session.scalars(stmt).first()

    def update_status(
        self, app_id: int, status: ApplicationStatus, **kwargs
    ) -> Application | None:
        app = self.session.get(Application, app_id)
        if app:
            app.status = status
            for key, value in kwargs.items():
                setattr(app, key, value)
            self.session.flush()
        return app

    @staticmethod
    def _job_filter(stmt, job_deleted: bool | None):
        """None: every row; False: rows whose job exists; True: orphans."""
        if job_deleted is None:
            return stmt
        has_job = exists(select(Job.id).where(Job.id == Application.job_id))
        return stmt.where(~has_job if job_deleted else has_job)

    def list_all(
        self,
        status: ApplicationStatus | None = None,
        limit: int = 100,
        offset: int = 0,
        job_deleted: bool | None = None,
    ) -> list[Application]:
        stmt = select(Application)
        if status:
            stmt = stmt.where(Application.status == status)
        stmt = self._job_filter(stmt, job_deleted)
        stmt = (
            stmt.order_by(Application.created_at.desc(), Application.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(self.session.scalars(stmt).all())

    def count_by_status(self, job_deleted: bool | None = None) -> dict[str, int]:
        """Real totals per status (no row cap); ``job_deleted`` as in list_all."""
        stmt = self._job_filter(
            select(Application.status, func.count(Application.id)), job_deleted
        ).group_by(Application.status)
        return {st.value: n for st, n in self.session.execute(stmt)}

    def list_needing_followup(self, days: int = 7) -> list[Application]:
        """Return submitted applications with no response after N days."""
        from datetime import timedelta

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        stmt = (
            select(Application)
            .where(
                Application.status == ApplicationStatus.SUBMITTED,
                Application.applied_at <= cutoff,
            )
            .order_by(Application.applied_at.asc())
        )
        return list(self.session.scalars(stmt).all())

    def count_today(self, platform: Platform) -> int:
        today = datetime.now(timezone.utc).date()
        stmt = (
            select(func.count(Application.id))
            .join(Job)
            .where(
                Job.platform == platform,
                Application.applied_at
                >= datetime(today.year, today.month, today.day, tzinfo=timezone.utc),
            )
        )
        return self.session.scalar(stmt) or 0


class OutreachRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> OutreachMessage:
        msg = OutreachMessage(**kwargs)
        self.session.add(msg)
        self.session.flush()
        return msg

    def exists_for_recipient(self, recipient_profile_url: str) -> bool:
        stmt = select(OutreachMessage).where(
            OutreachMessage.recipient_profile_url == recipient_profile_url
        )
        return self.session.scalars(stmt).first() is not None

    def list_pending_follow_ups(self) -> list[OutreachMessage]:
        now = datetime.now(timezone.utc)
        stmt = select(OutreachMessage).where(
            OutreachMessage.status == OutreachStatus.ACCEPTED,
            OutreachMessage.follow_up_at <= now,
        )
        return list(self.session.scalars(stmt).all())

    def get_by_id(self, message_id: int) -> OutreachMessage | None:
        return self.session.get(OutreachMessage, message_id)

    def list_drafted_emails(self, limit: int = 100) -> list[OutreachMessage]:
        stmt = (
            select(OutreachMessage)
            .where(
                OutreachMessage.message_type == "email",
                OutreachMessage.status == OutreachStatus.DRAFTED,
            )
            .order_by(OutreachMessage.created_at.desc())
            .limit(limit)
        )
        return list(self.session.scalars(stmt).all())

    def mark_as_sent(self, message_id: int) -> OutreachMessage | None:
        msg = self.get_by_id(message_id)
        if msg:
            msg.status = OutreachStatus.SENT
            msg.sent_at = datetime.now(timezone.utc)
            self.session.flush()
        return msg

    def exists_email_for_job(self, job_id: int, recipient_name: str) -> bool:
        stmt = select(OutreachMessage).where(
            OutreachMessage.related_job_id == job_id,
            OutreachMessage.recipient_name == recipient_name,
            OutreachMessage.message_type == "email",
        )
        return self.session.scalars(stmt).first() is not None

    def delete(self, message_id: int) -> bool:
        msg = self.get_by_id(message_id)
        if msg:
            self.session.delete(msg)
            self.session.flush()
            return True
        return False

    def list_all(self, limit: int = 100) -> list[OutreachMessage]:
        stmt = (
            select(OutreachMessage)
            .order_by(OutreachMessage.created_at.desc())
            .limit(limit)
        )
        return list(self.session.scalars(stmt).all())

    def count_today(self, platform: Platform) -> int:
        today = datetime.now(timezone.utc).date()
        stmt = select(func.count(OutreachMessage.id)).where(
            OutreachMessage.platform == platform,
            OutreachMessage.sent_at
            >= datetime(today.year, today.month, today.day, tzinfo=timezone.utc),
        )
        return self.session.scalar(stmt) or 0


class CredentialRepository:
    def __init__(self, session: Session):
        self.session = session

    def upsert(
        self, platform: Platform, username: str, encrypted_password: str
    ) -> PlatformCredential:
        stmt = select(PlatformCredential).where(PlatformCredential.platform == platform)
        cred = self.session.scalars(stmt).first()
        if cred:
            cred.username = username
            cred.encrypted_password = encrypted_password
        else:
            cred = PlatformCredential(
                platform=platform,
                username=username,
                encrypted_password=encrypted_password,
            )
            self.session.add(cred)
        self.session.flush()
        return cred

    def get(self, platform: Platform) -> PlatformCredential | None:
        stmt = select(PlatformCredential).where(PlatformCredential.platform == platform)
        return self.session.scalars(stmt).first()

    def list_all(self) -> list[PlatformCredential]:
        stmt = select(PlatformCredential).order_by(PlatformCredential.platform)
        return list(self.session.scalars(stmt).all())

    def delete(self, platform: Platform) -> bool:
        stmt = select(PlatformCredential).where(PlatformCredential.platform == platform)
        cred = self.session.scalars(stmt).first()
        if cred:
            self.session.delete(cred)
            self.session.flush()
            return True
        return False


class AgentRunRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(self, **kwargs) -> AgentRun:
        run = AgentRun(**kwargs)
        self.session.add(run)
        self.session.flush()
        return run

    def finish(
        self, run_id: int, status: RunStatus = RunStatus.COMPLETED, **kwargs
    ) -> AgentRun | None:
        run = self.session.get(AgentRun, run_id)
        if run:
            run.status = status
            run.finished_at = datetime.now(timezone.utc)
            for key, value in kwargs.items():
                setattr(run, key, value)
            self.session.flush()
        return run

    def mark_orphaned_running(self, older_than: timedelta | None = None) -> int:
        """Mark RUNNING runs left behind by a killed process as FAILED.

        ``older_than`` spares recent runs that another live process may own.
        """
        stmt = update(AgentRun).where(AgentRun.status == RunStatus.RUNNING)
        if older_than is not None:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - older_than
            stmt = stmt.where(AgentRun.started_at < cutoff)
        result = self.session.execute(
            stmt.values(
                status=RunStatus.FAILED,
                # The real end time is unknown. Using "now" would stretch the run
                # over however long the process stayed down (months, in practice).
                finished_at=AgentRun.started_at,
                error_message="Interrupted: process stopped before the run finished",
            ).execution_options(synchronize_session=False)
        )
        self.session.flush()
        return result.rowcount or 0

    def get_latest(self, limit: int = 10) -> list[AgentRun]:
        stmt = select(AgentRun).order_by(AgentRun.started_at.desc()).limit(limit)
        return list(self.session.scalars(stmt).all())

    def get_by_id(self, run_id: int) -> AgentRun | None:
        return self.session.get(AgentRun, run_id)

    def list_filtered(
        self,
        platform: str | None = None,
        status: RunStatus | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AgentRun]:
        stmt = select(AgentRun)
        if kind:
            stmt = stmt.where(AgentRun.kind == kind)
        if platform:
            stmt = stmt.where(AgentRun.platform == platform)
        if status:
            stmt = stmt.where(AgentRun.status == status)
        stmt = stmt.order_by(AgentRun.started_at.desc()).limit(limit).offset(offset)
        return list(self.session.scalars(stmt).all())

    def count_filtered(
        self,
        platform: str | None = None,
        status: RunStatus | None = None,
        kind: str | None = None,
    ) -> int:
        from sqlalchemy import func

        stmt = select(func.count(AgentRun.id))
        if kind:
            stmt = stmt.where(AgentRun.kind == kind)
        if platform:
            stmt = stmt.where(AgentRun.platform == platform)
        if status:
            stmt = stmt.where(AgentRun.status == status)
        return self.session.scalar(stmt) or 0
