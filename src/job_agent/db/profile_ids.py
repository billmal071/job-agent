"""Migrate ``jobs.profile_name`` from YAML display names to profile file ids.

Jobs used to record the profile's YAML display ``name``. Ownership is now the
profile *file stem* (see ``config.profile_id_from_path``). A stored value is
rewritten only when it equals the display name of exactly one profile file;
ambiguous or unknown values are left alone and reported, never guessed.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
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


def recorded_profile_dirs(session) -> tuple[list[Path], list[str]]:
    """Directories of profile files earlier runs used, plus unreadable paths.

    ``agent_runs.profile_name`` records the profile path each run was started
    with, which is how profiles outside the dashboard directory (CLI runs) can
    be seen. Returns ``(existing_dirs, recorded_paths_that_no_longer_exist)``.
    """
    from job_agent.db.models import AgentRun

    dirs: dict[Path, None] = {}
    missing: list[str] = []
    for (value,) in session.execute(
        select(AgentRun.profile_name).where(AgentRun.profile_name != "").distinct()
    ):
        path = Path(value)
        if len(path.parts) < 2:
            continue  # a bare name carries no location
        if path.exists():
            dirs[path.parent.resolve()] = None
        else:
            missing.append(value)
    return list(dirs), sorted(missing)


def migrate_profile_names(
    session,
    profiles_dir: str | Path,
    *,
    apply: bool = False,
    extra_dirs: Iterable[str | Path] = (),
) -> dict:
    """Map old display names to file-stem ids.

    Returns ``{"mapped": {name: (id, rows)}, "ambiguous": {name: ([ids], rows)},
    "unknown": {name: rows}, "collisions": {value: (id, [other ids], rows)},
    "rows_mapped": int}``. Idempotent: values that are
    already a profile id (or blank) are skipped.
    """
    primary = Path(profiles_dir)
    files = _profile_files(primary)
    ids = {p.stem for p in files}
    # display name -> {(file stem, directory label)}; label "" = scanned dir.
    by_name: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for p in files:
        name = _display_name(p)
        if name:
            by_name[name].add((p.stem, ""))
    # A display name is only trusted when it is unique across every profile
    # location we can see, so files in other directories count against it
    # (a clash makes it ambiguous, never a silent pick of the visible file).
    # Dedupe on (file, id): a symlink with another name is another profile id.
    seen = {(p.resolve(), p.stem) for p in files}
    reserved = set(ids)  # ids anywhere we can see; targets stay primary-only
    for directory in extra_dirs:
        d = Path(directory)
        if not d.is_dir() or d.resolve() == primary.resolve():
            continue
        for p in _profile_files(d):
            if (p.resolve(), p.stem) in seen:
                continue
            seen.add((p.resolve(), p.stem))
            reserved.add(p.stem)
            name = _display_name(p)
            if name:
                by_name[name].add((p.stem, str(d)))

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
        if value in reserved:
            # Already an id (of a profile here or in another visible directory). But if it is also another profile's legacy display
            # name, rows owned by that profile are indistinguishable from rows
            # of this id: report, never guess.
            others = sorted({stem for stem, _ in by_name.get(value, set())} - {value})
            if others:
                report["collisions"][value] = (value, others, n)
            continue
        owners = by_name.get(value, set())
        if len(owners) == 1 and next(iter(owners))[1]:
            # Only a profile outside the scanned directory claims this name:
            # the owner id is real but unverified here, so leave rows alone.
            report["unknown"][value] = n
        elif len(owners) == 1:
            ((target, _),) = owners
            report["mapped"][value] = (target, n)
            report["rows_mapped"] += n
            if apply:
                session.execute(
                    update(Job)
                    .where(Job.profile_name == value)
                    .values(profile_name=target)
                )
        elif len(owners) > 1:
            report["ambiguous"][value] = (
                sorted(f"{stem} ({d})" if d else stem for stem, d in owners),
                n,
            )
        else:
            report["unknown"][value] = n
    if apply:
        session.commit()
    return report
