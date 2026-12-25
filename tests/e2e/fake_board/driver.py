"""Platform driver for the offline fake board (test-only).

It applies through the production ``ExternalATSApplicator`` (generic ATS
path), so the real form filling, upload and success detection run against
the local form. ``install`` swaps it into the pipeline in place of every
browser platform's driver, together with offline resume and cover-letter
writers, so ``apply_approved`` can run end to end without AI keys or network.
"""

from __future__ import annotations

from contextlib import contextmanager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlparse

from job_agent.ai.screening import FieldAnswer, FormField
from job_agent.db.models import Platform
from job_agent.platforms.base import JobPosting, PlatformDriver

DEFAULT_ANSWERS = {
    "full name": "Test Candidate",
    "email": "candidate@example.com",
    "phone": "+1 555 0100",
    "years of experience": "3-5",
    "why do you want to work here": "The work matches my experience.",
}


def default_browsers_path(home: Path) -> Path:
    """Playwright's default browser cache under ``home`` (per platform), for
    callers that are about to point HOME somewhere else."""
    import os
    import sys

    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "ms-playwright"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return (
            Path(local) / "ms-playwright"
            if local
            else home / "AppData" / "Local" / "ms-playwright"
        )
    return home / ".cache" / "ms-playwright"


def _require_loopback(url: str) -> None:
    host = urlparse(url).hostname or ""
    try:
        ok = host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise RuntimeError(f"FakeBoardDriver only opens loopback URLs, not {url!r}")


def _is_loopback_url(url: str) -> bool:
    try:
        _require_loopback(url)
    except RuntimeError:
        return False
    return True


def _loopback_only(route) -> None:
    if _is_loopback_url(route.request.url):
        route.continue_()
    else:
        route.abort("blockedbyclient")


class FakeAnswerer:
    """Deterministic stand-in for ScreeningAnswerer (no AI)."""

    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.answers = {k.lower(): v for k, v in (answers or DEFAULT_ANSWERS).items()}
        self.asked: list[str] = []

    def answer_field(self, field: FormField) -> FieldAnswer:
        label = field.label.strip().lower().rstrip("?*: ")
        self.asked.append(label)
        answer = next((v for k, v in self.answers.items() if k in label), "")
        return FieldAnswer(
            label=field.label, field_type=field.field_type, answer=answer
        )


class FakeBoardDriver(PlatformDriver):
    platform = Platform.DICE

    def __init__(self, answers: dict[str, str] | None = None, headless: bool = True):
        from playwright.sync_api import sync_playwright

        self.answerer = FakeAnswerer(answers)
        self._pw = sync_playwright().start()
        self._closed = False
        try:
            # Redirects bypass route handlers, so non-loopback traffic is also
            # sent to a dead proxy; only loopback bypasses it.
            self._browser = self._pw.chromium.launch(
                headless=headless,
                args=[
                    "--proxy-server=http://127.0.0.1:9",
                    "--proxy-bypass-list=127.0.0.1;localhost;[::1]",
                ],
            )
            context = self._browser.new_context()
            # Every request (redirects, subresources, form posts) must stay on
            # loopback, not only the URLs this driver navigates to.
            context.route("**/*", _loopback_only)
            self.page = context.new_page()
        except BaseException:
            self._pw.stop()  # a dangling loop would break the next sync_playwright()
            raise
        self.logged_in_as = ""

    def login(self, username: str, password: str) -> None:
        self.logged_in_as = username  # nothing to log into

    def search_jobs(self, *args, **kwargs) -> list[JobPosting]:
        return []

    def get_job_details(self, job_url: str) -> JobPosting:
        raise NotImplementedError

    def is_already_applied(self, job: JobPosting) -> bool:
        return False

    def is_job_open(self, job: JobPosting) -> bool:
        return "/closed/" not in job.url

    def apply(
        self,
        job: JobPosting,
        resume_path: str,
        cover_letter_path: str = "",
        answers: dict[str, str] | None = None,
    ) -> bool:
        from job_agent.platforms.external_ats import ExternalATSApplicator

        _require_loopback(job.url)
        self.page.goto(job.url)
        self.page.click("#apply")
        self.page.wait_for_load_state()
        _require_loopback(self.page.url)
        return ExternalATSApplicator(self.page, self.answerer).apply(
            job, resume_path, cover_letter_path
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._browser.close()
        finally:
            self._pw.stop()


class OfflineAIClient:
    """Stands in for AIClient: nothing in the offline apply path calls it."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __getattr__(self, name):
        raise RuntimeError(f"offline fake board: unexpected AI call {name!r}")


class OfflineResumeTailor:
    """Writes a placeholder PDF instead of calling the AI."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def tailor_and_save(self, job, key_skills, output_dir: str | None = None) -> str:
        out = Path(output_dir or ".")
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"resume_{job.external_id}.pdf"
        path.write_bytes(b"%PDF-1.4\n% fake resume for " + job.title.encode() + b"\n")
        return str(path)


class OfflineCoverLetter:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def generate_and_save(
        self, job, candidate_summary, matched_skills, output_dir: str | None = None
    ) -> str:
        out = Path(output_dir or ".")
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"cover_{job.external_id}.txt"
        path.write_text(f"Dear {job.company},\nI would like to apply.\n")
        return str(path)


def install(setattr_, *, answers: dict[str, str] | None = None, fast: bool = True):
    """Route the pipeline's browser platforms to ``FakeBoardDriver``.

    ``setattr_`` is ``monkeypatch.setattr`` in tests (or any
    ``(obj, name, value)`` setter). Returns the list of drivers created.
    """
    from job_agent.orchestrator import pipeline
    from job_agent.platforms import external_ats

    created: list[FakeBoardDriver] = []

    def driver_factory(platform_name, settings, browser_manager):
        driver = FakeBoardDriver(answers)
        created.append(driver)
        return driver

    @contextmanager
    def open_browser(*args, **kwargs):
        # Stands in for BrowserManager: whatever happens on the platform, the
        # drivers started inside it are closed (close() is idempotent).
        first = len(created)
        try:
            yield None
        finally:
            for driver in created[first:]:
                driver.close()

    setattr_(pipeline, "get_platform_driver", driver_factory)
    setattr_(pipeline, "_open_browser", open_browser)
    setattr_(pipeline, "AIClient", OfflineAIClient)
    setattr_(pipeline, "ResumeTailor", OfflineResumeTailor)
    setattr_(pipeline, "CoverLetterGenerator", OfflineCoverLetter)
    # The follow-up cold-email draft would call the AI provider.
    setattr_(pipeline, "generate_cold_email_draft", lambda **kwargs: None)
    if fast:
        setattr_(external_ats, "human_delay", lambda *a, **k: None)
    return created
