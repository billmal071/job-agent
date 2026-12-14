"""Generate cover letters using Claude API."""

from __future__ import annotations

import re
from pathlib import Path

from job_agent.ai.client import AIClient
from job_agent.ai.prompts import COVER_LETTER_TEMPLATE
from job_agent.ai.resume_tailor import safe_filename
from job_agent.config import Settings
from job_agent.platforms.base import JobPosting
from job_agent.utils.logging import get_logger

log = get_logger(__name__)

# Bracketed template placeholders models leave behind, e.g. "[Your Name]".
_PLACEHOLDER_RE = re.compile(
    r"\[(?:your|my|candidate|applicant)[^\]\n]{0,40}\]"
    r"|\[(?:phone|email|address|date|name|linkedin|portfolio)[^\]\n]{0,30}\]",
    re.IGNORECASE,
)


def strip_placeholders(text: str) -> str:
    """Drop lines that are only a placeholder and remove inline ones."""
    kept = []
    for line in text.splitlines():
        if _PLACEHOLDER_RE.search(line) and not _PLACEHOLDER_RE.sub("", line).strip(
            " ,|-\t"
        ):
            continue
        kept.append(_PLACEHOLDER_RE.sub("", line).rstrip())
    return "\n".join(kept).strip()


def _candidate_name(candidate_summary: str) -> str:
    for line in candidate_summary.splitlines():
        if line.startswith("Name:"):
            return line.split(":", 1)[1].strip()
    return ""


class CoverLetterGenerator:
    """Generates tailored cover letters for job applications."""

    def __init__(self, ai_client: AIClient, settings: Settings):
        self.ai = ai_client
        self.settings = settings

    def generate(
        self,
        job: JobPosting,
        candidate_summary: str,
        matched_skills: list[str],
        tone: str | None = None,
    ) -> str:
        """Generate a cover letter for a specific job."""
        if tone is None:
            tone = self.settings.resume.cover_letter_tone

        prompt = COVER_LETTER_TEMPLATE.render(
            tone=tone,
            job_title=job.title,
            company=job.company,
            description=job.description,
            candidate_summary=candidate_summary,
            matched_skills=matched_skills,
            candidate_name=_candidate_name(candidate_summary),
        )

        cover_letter = self.ai.complete(
            prompt=prompt,
            system="You are a professional cover letter writer.",
            max_tokens=2048,
            temperature=0.4,
        )

        cover_letter = strip_placeholders(cover_letter)
        if not cover_letter:
            raise ValueError("AI returned an empty cover letter")

        log.info("cover_letter_generated", job_id=job.external_id)
        return cover_letter

    def generate_and_save(
        self,
        job: JobPosting,
        candidate_summary: str,
        matched_skills: list[str],
        output_dir: str | None = None,
    ) -> str:
        """Generate cover letter and save as text file. Returns the file path."""
        if output_dir is None:
            output_dir = str(self.settings.data_dir / "cover_letters")

        text = self.generate(job, candidate_summary, matched_skills)
        safe_name = safe_filename(f"{job.company}_{job.external_id}")

        out_path = Path(output_dir) / f"{safe_name}.txt"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text)

        log.info("cover_letter_saved", path=str(out_path))
        return str(out_path)
