"""clean_text collapses LinkedIn's visually-hidden duplicate lines."""

from job_agent.platforms.base import clean_text


def test_clean_text_collapses_duplicate_title():
    assert (
        clean_text("Backend Dev (Remote)\nBackend Dev (Remote)")
        == "Backend Dev (Remote)"
    )


def test_clean_text_keeps_distinct_lines_and_trims():
    assert clean_text("  Lagos, Nigeria \n\n Remote ") == "Lagos, Nigeria Remote"


def test_clean_text_empty():
    assert clean_text("") == ""
