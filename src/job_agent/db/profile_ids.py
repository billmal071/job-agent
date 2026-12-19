"""Migrate ``jobs.profile_name`` from YAML display names to profile file ids.

Jobs used to record the profile's YAML display ``name``. Ownership is now the
profile *file stem* (see ``config.profile_id_from_path``). A stored value is
rewritten only when it equals the display name of exactly one profile file;
ambiguous or unknown values are left alone and reported, never guessed.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import yaml
from sqlalchemy import func, select, update

from job_agent.db.models import Job


def _profile_files(profiles_dir: Path) -> list[Path]:
    return sorted([*profiles_dir.glob("*.yaml"), *profiles_dir.glob("*.yml")])


def _display_name(path: Path) -> str:
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return ""
    name = data.get("name", "") if isinstance(data, dict) else ""
    # Exact stored value: legacy rows kept the raw name, untrimmed.
    return name if isinstance(name, str) and name.strip() else ""


def migrate_profile_names(
    session, profiles_dir: str | Path, *, apply: bool = False
) -> dict:
    """Map old display names to file-stem ids.

    Returns ``{"mapped": {name: (id, rows)}, "ambiguous": {name: ([ids], rows)},
    "unknown": {name: rows}, "collisions": {value: (id, [other ids], rows)},
    "rows_mapped": int}``. Idempotent: values that are
    already a profile id (or blank) are skipped.
    """
    files = _profile_files(Path(profiles_dir))
    ids = {p.stem for p in files}
    by_name: dict[str, set[str]] = defaultdict(set)
    for p in files:
        name = _display_name(p)
        if name:
            by_name[name].add(p.stem)

    counts = session.execute(
        select(Job.profile_name, func.count())
        .where(Job.profile_name != "", Job.profile_name.is_not(None))
        .group_by(Job.profile_name)
    ).all()

    report: dict = {
        "mapped": {},
        "ambiguous": {},
        "unknown": {},
        "collisions": {},
        "rows_mapped": 0,
    }
    for value, n in counts:
        if value in ids:
            # Already an id. But if it is also another profile's legacy display
            # name, rows owned by that profile are indistinguishable from rows
            # of this id: report, never guess.
            others = sorted(by_name.get(value, set()) - {value})
            if others:
                report["collisions"][value] = (value, others, n)
            continue
        owners = by_name.get(value, set())
        if len(owners) == 1:
            (target,) = owners
            report["mapped"][value] = (target, n)
            report["rows_mapped"] += n
            if apply:
                session.execute(
                    update(Job)
                    .where(Job.profile_name == value)
                    .values(profile_name=target)
                )
        elif len(owners) > 1:
            report["ambiguous"][value] = (sorted(owners), n)
        else:
            report["unknown"][value] = n
    if apply:
        session.commit()
    return report
