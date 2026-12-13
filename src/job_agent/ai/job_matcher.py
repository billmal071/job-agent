"""Score jobs against profiles using AI."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from job_agent.ai.client import AIClient
from job_agent.ai.prompts import JOB_MATCH_TEMPLATE
from job_agent.config import DiscoveryConfig
from job_agent.platforms.base import JobPosting
from job_agent.utils.logging import get_logger, scrub_secrets

log = get_logger(__name__)

# Deterministic scoring: same job text -> same score (where providers allow).
MATCH_SEED = 42

_NOISE_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "in",
        "to",
        "for",
        "with",
        "at",
        "on",
        "is",
        "are",
        "was",
        "we",
        "our",
        "you",
        "your",
        "i",
        "ii",
        "iii",
        "iv",
        "v",
        "sr",
        "jr",
        "level",
        "role",
        "position",
        "job",
        "remote",
        "hybrid",
        "onsite",
        "full",
        "time",
        "part",
        "contract",
        "temporary",
    }
)


@dataclass
class MatchScore:
    """Result of matching a job against a profile."""

    score: float
    reasoning: str = ""
    matched_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    role_fit: str = ""
    red_flags: list[str] = field(default_factory=list)
    # True when the AI call or response parsing failed. Such a result carries no
    # real score and must not be stored or used to decide the job's fate.
    error: bool = False
    # True when a cheap pre-filter decided the outcome without an AI call. The
    # job is marked SKIPPED with ``reasoning`` as the reason; no score is stored.
    prefiltered: bool = False


class JobMatcher:
    """Scores jobs against candidate profiles using AI."""

    def __init__(
        self,
        ai_client: AIClient,
        thinking_effort: str | None = None,
        discovery: DiscoveryConfig | None = None,
    ):
        self.ai = ai_client
        self.thinking_effort = thinking_effort
        self.discovery = discovery or DiscoveryConfig()

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        """Extract meaningful lowercase tokens from text."""
        tokens = set(re.findall(r"[a-z]+", text.lower()))
        return tokens - _NOISE_WORDS

    @staticmethod
    def _title_matches_keywords(title: str, keywords: list[str]) -> bool:
        """Check if any search keyword shares meaningful tokens with the job title."""
        title_tokens = JobMatcher._tokenize(title)
        if not title_tokens:
            return True
        for kw in keywords:
            kw_tokens = JobMatcher._tokenize(kw)
            if kw_tokens & title_tokens:
                return True
        return False

    @staticmethod
    def _has_skill_overlap(text: str, skills: list[str]) -> bool:
        """Whole-word (plural tolerant) check that the text mentions any skill."""
        low = text.lower()
        for skill in skills:
            s = skill.strip().lower()
            if not s:
                continue
            if re.search(rf"(?<![a-z0-9]){re.escape(s)}(?:e?s)?(?![a-z0-9+#])", low):
                return True
        return False

    def match(self, job: JobPosting, profile: dict[str, Any]) -> MatchScore:
        """Score a job posting against a candidate profile."""
        skipped = self.prefilter(job, profile)
        if skipped is not None:
            return skipped
        return self._score(job, profile)

    def prefilter(self, job: JobPosting, profile: dict[str, Any]) -> MatchScore | None:
        """Cheap checks that need no AI call.

        Returns a ``prefiltered`` MatchScore whose ``reasoning`` is the skip
        reason, or None when the job should go to the AI.
        """
        # Check exclusions first (no need to call AI)
        exclusions = profile.get("exclusions", {})
        excluded_companies = [c.lower() for c in exclusions.get("companies", [])]
        excluded_keywords = [k.lower() for k in exclusions.get("keywords", [])]

        if job.company.lower() in excluded_companies:
            return MatchScore(
                score=0.0,
                reasoning=f"Skipped: company '{job.company}' is in the exclusion list",
                red_flags=["excluded_company"],
                prefiltered=True,
            )

        desc_lower = job.description.lower()
        title_lower = job.title.lower()
        for kw in excluded_keywords:
            pattern = rf"\b{re.escape(kw)}\b"
            if re.search(pattern, title_lower) or re.search(pattern, desc_lower):
                return MatchScore(
                    score=0.0,
                    reasoning=f"Skipped: excluded keyword '{kw}' found in posting",
                    red_flags=["excluded_keyword"],
                    prefiltered=True,
                )

        # Pre-filter: title must share tokens with at least one search keyword
        search = profile.get("search", {})
        search_keywords = search.get("keywords", [])
        if search_keywords and not self._title_matches_keywords(
            job.title, search_keywords
        ):
            log.info(
                "prefilter_title_skip",
                job_title=job.title,
                reason="no keyword overlap",
            )
            return MatchScore(
                score=0.0,
                reasoning=f"Skipped: title '{job.title}' does not match search keywords",
                red_flags=["title_mismatch"],
                prefiltered=True,
            )

        # Pre-filter: the posting text (title + description + tags) must mention
        # at least one required or preferred skill. Too-thin descriptions cannot
        # be judged this way, so they go to the AI (or are skipped by config).
        cfg = self.discovery
        description = job.description or ""
        if len(description.strip()) < cfg.min_description_chars:
            if cfg.skip_short_descriptions:
                return MatchScore(
                    score=0.0,
                    reasoning="Skipped: description too short or missing",
                    red_flags=["short_description"],
                    prefiltered=True,
                )
        elif cfg.skill_prefilter:
            skills_config = profile.get("skills", {})
            all_skills = (skills_config.get("required") or []) + (
                skills_config.get("preferred") or []
            )
            tags = " ".join(str(t) for t in (job.extra or {}).get("tags", []))
            text = f"{job.title}\n{description}\n{tags}"
            if all_skills and not self._has_skill_overlap(text, all_skills):
                log.info(
                    "prefilter_skill_skip",
                    job_title=job.title,
                    reason="no skill overlap",
                )
                return MatchScore(
                    score=0.0,
                    reasoning="Skipped: none of your required or preferred skills "
                    "appear in the posting",
                    red_flags=["no_skill_overlap"],
                    prefiltered=True,
                )
        return None

    def content_hash(self, job: JobPosting, profile: dict[str, Any]) -> str:
        """Hash of everything the AI sees: same hash -> same score, no new call."""
        return hashlib.sha256(
            self._build_prompt(job, profile).encode("utf-8")
        ).hexdigest()

    def _build_prompt(self, job: JobPosting, profile: dict[str, Any]) -> str:
        exclusions = profile.get("exclusions", {})
        # Build prompt
        skills = profile.get("skills", {})
        search = profile.get("search", {})

        return JOB_MATCH_TEMPLATE.render(
            job_title=job.title,
            company=job.company,
            location=job.location,
            description=job.description[:6000],  # Truncate very long descriptions
            profile_name=profile.get("name", ""),
            required_skills=skills.get("required", []),
            preferred_skills=skills.get("preferred", []),
            experience_level=search.get("experience_level", ""),
            remote_preference=search.get("remote_preference", ""),
            salary_minimum=search.get("salary_minimum", "Not specified"),
            excluded_companies=exclusions.get("companies", []),
            excluded_keywords=exclusions.get("keywords", []),
        )

    def _score(self, job: JobPosting, profile: dict[str, Any]) -> MatchScore:
        """Ask the AI to score a job that passed the pre-filters."""
        prompt = self._build_prompt(job, profile)
        try:
            extra = {"effort": self.thinking_effort} if self.thinking_effort else {}
            response = self.ai.complete(
                prompt=prompt,
                system="You are a precise job matching AI. Always respond with valid JSON only.",
                temperature=0.0,
                seed=MATCH_SEED,
                **extra,
            )
            return self._parse_response(response)
        except Exception as e:
            log.error(
                "match_failed",
                job_id=job.external_id,
                error=scrub_secrets(str(e)),
            )
            return MatchScore(
                score=0.0,
                reasoning="Matching failed; will retry on next run.",
                red_flags=["match_error"],
                error=True,
            )

    def _parse_response(self, response: str) -> MatchScore:
        """Parse the AI response into a MatchScore."""
        text = response.strip()

        # Strip markdown code fences (```json ... ``` or ``` ... ```)
        text = re.sub(r"^```(?:json)?\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)

        # Extract JSON object from surrounding text (Llama models sometimes wrap)
        json_match = re.search(r"\{[\s\S]*\}", text)
        if json_match:
            text = json_match.group()

        try:
            data = json.loads(text)

            # Type-validate and coerce
            score = data.get("score", 0.5)
            try:
                score = float(score)
            except (TypeError, ValueError):
                score = 0.5
            score = max(0.0, min(1.0, score))

            matched = data.get("matched_skills", [])
            if not isinstance(matched, list):
                matched = []
            matched = [str(s) for s in matched]

            missing = data.get("missing_skills", [])
            if not isinstance(missing, list):
                missing = []
            missing = [str(s) for s in missing]

            flags = data.get("red_flags", [])
            if not isinstance(flags, list):
                flags = []
            flags = [str(f) for f in flags]

            return MatchScore(
                score=score,
                reasoning=str(data.get("reasoning", "")),
                matched_skills=matched,
                missing_skills=missing,
                role_fit=str(data.get("role_fit", "")),
                red_flags=flags,
            )
        except (json.JSONDecodeError, ValueError) as e:
            log.warning("match_parse_error", error=str(e), response=text[:200])
            return MatchScore(
                score=0.0,
                reasoning=f"Failed to parse AI response: {e}",
                red_flags=["parse_error"],
                error=True,
            )
