"""Deterministic linear-time checks for the exclusion parser (no wall clock)."""

from __future__ import annotations

from job_agent.utils import job_text


def scanned_chars(monkeypatch, fn) -> int:
    """Characters fed to the exclusion-keyword regex while running ``fn``.

    A linear parser looks at each character a bounded number of times; a
    quadratic one re-scans text at every nesting level, which this counts
    exactly, independent of machine speed.
    """
    total = 0
    real = job_text._EXCLUSION_RE

    class Counting:
        def search(self, text, *args):
            nonlocal total
            total += len(text)
            return real.search(text, *args)

    monkeypatch.setattr(job_text, "_EXCLUSION_RE", Counting())
    fn()
    return total


def assert_linear(monkeypatch, fn, size: int, factor: int = 4) -> None:
    scanned = scanned_chars(monkeypatch, fn)
    assert scanned <= factor * size + 100, f"scanned {scanned} chars for input {size}"
