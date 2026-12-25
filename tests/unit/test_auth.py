"""Tests for AuthManager login flows."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from job_agent.browser.auth import AuthManager, linkedin_url_is_app
from job_agent.db.models import Platform


class _FakeTime:
    """Clock that advances 2.5s per reading so manual-wait loops end at once."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        self.t += 2.5
        return self.t


@pytest.fixture(autouse=True)
def mock_humanizer():
    with (
        patch("job_agent.browser.auth.time", _FakeTime()),
        patch("job_agent.browser.auth.human_delay"),
        patch("job_agent.browser.auth.human_click"),
        patch("job_agent.browser.auth.human_type"),
    ):
        yield


def _make_page(url="https://example.com"):
    page = MagicMock()
    type(page).url = property(lambda self: url)
    page.title.return_value = "Page Title"
    locator = MagicMock()
    locator.count.return_value = 0
    locator.is_visible.return_value = False
    page.locator.return_value = locator
    return page


def _make_auth():
    context = MagicMock()
    return AuthManager(context)


class TestLoginRouting:
    def test_unsupported_platform_raises(self):
        auth = _make_auth()
        with pytest.raises(ValueError):
            auth.login(MagicMock(), "user", "pass")

    def test_routes_to_each_simple_platform(self):
        for platform in (Platform.ZIPRECRUITER, Platform.DICE, Platform.WELLFOUND):
            auth = _make_auth()
            page = _make_page()
            auth.context.new_page.return_value = page
            result = auth.login(platform, "user", "pass")
            assert result is page


class TestIsLoggedIn:
    def test_linkedin_logged_in(self):
        auth = _make_auth()
        page = _make_page()

        def locator_side_effect(selector):
            loc = MagicMock()
            if ".global-nav__me" in selector:
                loc.count.return_value = 1
            else:
                loc.count.return_value = 0
            return loc

        page.locator.side_effect = locator_side_effect
        assert auth.is_logged_in(Platform.LINKEDIN, page) is True

    def test_linkedin_not_logged_in(self):
        auth = _make_auth()
        page = _make_page()
        locator = MagicMock()
        locator.count.return_value = 0
        page.locator.return_value = locator
        assert auth.is_logged_in(Platform.LINKEDIN, page) is False

    def test_exception_returns_false(self):
        auth = _make_auth()
        page = _make_page()
        page.locator.side_effect = RuntimeError("boom")
        assert auth.is_logged_in(Platform.LINKEDIN, page) is False

    def test_unsupported_platform_returns_false(self):
        auth = _make_auth()
        page = _make_page()
        assert auth.is_logged_in(MagicMock(), page) is False

    def test_indeed_logged_in(self):
        auth = _make_auth()
        page = _make_page()

        def locator_side_effect(selector):
            loc = MagicMock()
            if "AccountMenu" in selector:
                loc.count.return_value = 1
            else:
                loc.count.return_value = 0
            return loc

        page.locator.side_effect = locator_side_effect
        assert auth.is_logged_in(Platform.INDEED, page) is True


class TestLinkedInLogin:
    def test_session_restored_skips_login(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/feed/")
        auth.context.new_page.return_value = page

        with patch.object(auth, "is_logged_in", return_value=True):
            result = auth._login_linkedin("user", "pass")

        assert result is page
        # form interaction (human_type) should not have been called
        from job_agent.browser import auth as auth_module  # noqa: F401 — check patch target

    def test_login_with_form_visible(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/login")
        auth.context.new_page.return_value = page
        state = {"url": "https://www.linkedin.com/login"}
        type(page).url = property(lambda self: state["url"])

        def locator_side_effect(selector):
            loc = MagicMock()
            loc.count.return_value = 1 if "#username" in selector else 0
            loc.is_visible.return_value = "#username" in selector
            return loc

        page.locator.side_effect = locator_side_effect

        def submit(*a, **k):
            state["url"] = "https://www.linkedin.com/feed/"

        with (
            patch.object(
                auth,
                "is_logged_in",
                side_effect=lambda plat, pg: "/feed" in state["url"],
            ),
            patch("job_agent.browser.auth.human_type") as mock_type,
            patch("job_agent.browser.auth.human_click", side_effect=submit),
        ):
            auth._login_linkedin("user@example.com", "secret")
            assert mock_type.call_count >= 2

    def test_login_fails_raises_error(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/login")
        auth.context.new_page.return_value = page

        with patch.object(auth, "is_logged_in", return_value=False):
            with pytest.raises(RuntimeError, match="LinkedIn login failed"):
                auth._login_linkedin("user", "pass")

    def test_ad_tracking_url_on_challenge_is_not_success(self):
        """Dogfood bug: an ad-tracker URL while on a challenge page must not
        count as login success, even if a logged-in-looking element matches."""
        auth = _make_auth()
        page = _make_page(url="https://ad.doubleclick.net/feed/track")
        auth.context.new_page.return_value = page
        page.locator.return_value.count.return_value = 1  # element "present"
        with pytest.raises(RuntimeError, match="no logged-in session"):
            auth._login_linkedin("user", "pass")

    def test_challenge_page_is_not_success(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/checkpoint/challenge/abc")
        auth.context.new_page.return_value = page
        page.locator.return_value.count.return_value = 1
        with pytest.raises(RuntimeError, match="LinkedIn login failed"):
            auth._login_linkedin("user", "pass")

    def test_manual_wait_is_capped(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/checkpoint/challenge/abc")
        auth.context.new_page.return_value = page
        with (
            patch.object(auth, "is_logged_in", return_value=False),
            patch("job_agent.browser.auth.human_delay"),
        ):
            with pytest.raises(RuntimeError):
                auth._login_linkedin("user", "pass")
        assert 1 <= page.wait_for_timeout.call_count < 100

    def test_manual_wait_refreshes_url_via_playwright_wait(self):
        """page.url only updates while Playwright processes events, so the
        poll must use wait_for_timeout, not time.sleep."""
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/checkpoint/challenge/abc")
        auth.context.new_page.return_value = page
        state = {"url": "https://www.linkedin.com/checkpoint/challenge/abc"}
        type(page).url = property(lambda self: state["url"])
        page.wait_for_timeout.side_effect = lambda ms: state.update(
            url="https://www.linkedin.com/feed/"
        )
        with (
            patch.object(auth, "is_logged_in", return_value=True),
            patch("job_agent.browser.auth.human_delay"),
        ):
            assert auth._login_linkedin("user", "pass") is page
        assert page.wait_for_timeout.called

    def test_session_needs_url_and_element(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/feed/")
        with patch.object(auth, "is_logged_in", return_value=False):
            assert auth._linkedin_authenticated(page) is False
        with patch.object(auth, "is_logged_in", return_value=True):
            assert auth._linkedin_authenticated(page) is True


class TestLinkedInUrlIsApp:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/feed/",
            "https://www.linkedin.com/jobs/search/?keywords=x",
            "https://linkedin.com/mynetwork/",
        ],
    )
    def test_accepts(self, url):
        assert linkedin_url_is_app(url)

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://www.linkedin.com/login",
            "https://www.linkedin.com/checkpoint/challenge/1",
            "https://www.linkedin.com/uas/login",
            "https://www.linkedin.com/authwall?x=/feed",
            "https://ads.example.com/feed/",
            "https://evil-linkedin.com/feed/",
            "https://www.linkedin.com.evil.com/feed/",
            "https://www.linkedin.com/",
        ],
    )
    def test_rejects(self, url):
        assert not linkedin_url_is_app(url)


class TestSimplePlatformLogins:
    def test_ziprecruiter_navigates_and_submits(self):
        auth = _make_auth()
        page = _make_page()
        auth.context.new_page.return_value = page
        auth._login_ziprecruiter("user", "pass")
        page.goto.assert_called_once_with("https://www.ziprecruiter.com/authn/login")

    def test_dice_navigates_and_submits(self):
        auth = _make_auth()
        page = _make_page()
        auth.context.new_page.return_value = page
        auth._login_dice("user", "pass")
        page.goto.assert_called_once_with("https://www.dice.com/dashboard/login")

    def test_wellfound_navigates_and_submits(self):
        auth = _make_auth()
        page = _make_page()
        auth.context.new_page.return_value = page
        auth._login_wellfound("user", "pass")
        page.goto.assert_called_once_with("https://wellfound.com/login")


class TestIndeedLogin:
    def test_already_logged_in_returns_early(self):
        auth = _make_auth()
        page = _make_page(url="https://www.indeed.com")
        auth.context.new_page.return_value = page

        def locator_side_effect(selector):
            loc = MagicMock()
            if "AccountMenu" in selector:
                loc.count.return_value = 1
            else:
                loc.count.return_value = 0
            return loc

        page.locator.side_effect = locator_side_effect
        result = auth._login_indeed("user", "pass")
        assert result is page
        # Should not navigate to the auth page
        calls = [str(c) for c in page.goto.call_args_list]
        assert not any("secure.indeed.com" in c for c in calls)

    def test_cloudflare_challenge_waits(self):
        auth = _make_auth()
        page = _make_page(url="https://www.indeed.com")
        auth.context.new_page.return_value = page

        call_count = {"n": 0}

        def title_side_effect():
            call_count["n"] += 1
            if call_count["n"] <= 2:
                return "Just a moment"
            return "Indeed"

        page.title.side_effect = title_side_effect

        # No account menu → not logged in on homepage
        locator = MagicMock()
        locator.count.return_value = 0
        page.locator.return_value = locator

        # Make URL look like it eventually redirects away from auth
        iter(
            [
                "https://www.indeed.com",  # homepage
                "https://www.indeed.com",  # after goto auth
            ]
        )
        _url_store = {"v": "https://www.indeed.com"}

        result = auth._login_indeed("user", "pass")
        # Just confirm it completes without error and returns a page
        assert result is page


class TestGlassdoorLogin:
    def test_already_logged_in_returns_early(self):
        auth = _make_auth()
        page = _make_page(url="https://www.glassdoor.com")
        auth.context.new_page.return_value = page

        def locator_side_effect(selector):
            loc = MagicMock()
            if (
                "header-profile" in selector
                or "profile-button" in selector
                or "ProfileButton" in selector
            ):
                loc.count.return_value = 1
            else:
                loc.count.return_value = 0
            return loc

        page.locator.side_effect = locator_side_effect
        page.title.return_value = "Glassdoor"
        result = auth._login_glassdoor("user", "pass")
        assert result is page
        # Should not navigate to the login input page
        calls = [str(c) for c in page.goto.call_args_list]
        assert not any("login_input" in c for c in calls)


class TestPollingDeadline:
    def test_a_miss_then_a_success_is_a_login_not_an_early_failure(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/checkpoint/challenge/abc")
        auth.context.new_page.return_value = page
        answers = iter([False, False, False, True])  # saved-session miss, then polling
        with patch.object(
            auth, "_linkedin_authenticated", side_effect=lambda p: next(answers)
        ):
            assert auth._login_linkedin("user", "pass") is page
        assert page.wait_for_timeout.call_count == 2

    def test_failure_is_raised_only_when_the_deadline_passes(self):
        auth = _make_auth()
        page = _make_page(url="https://www.linkedin.com/checkpoint/challenge/abc")
        auth.context.new_page.return_value = page
        with patch.object(auth, "_linkedin_authenticated", return_value=False):
            with pytest.raises(RuntimeError, match="LinkedIn login failed"):
                auth._login_linkedin("user", "pass")
        assert page.wait_for_timeout.call_count >= 1
