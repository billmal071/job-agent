"""Safe file names for generated per-job documents."""

from __future__ import annotations

import re

# Path separators and characters Windows/macOS reject in a file name.
_UNSAFE = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def document_stem(company: str, external_id: str) -> str:
    """File stem for a job's tailored resume / cover letter.

    Matches the historical ``"{company}_{external_id}"`` with spaces as ``_``
    for ordinary names (so existing files are still found), but replaces path
    separators and other unsafe characters: a company such as
    ``"Home Depot / THD"`` must not turn the name into a missing subdirectory.
    """
    name = f"{company}_{external_id}".replace(" ", "_")
    name = _UNSAFE.sub("_", name)[:60]
    # "." / ".." (or a leading dot) would name a directory or hide the file.
    return name.lstrip(".") or "job"
