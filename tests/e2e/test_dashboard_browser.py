"""Browser regression tests for dashboard JS behaviour (Playwright, headless)."""

from __future__ import annotations

import json

from job_agent.db.models import AgentRun, Job, JobStatus, RunStatus
from job_agent.db.session import get_session


def status_of(settings, title):
    session = get_session(settings)
    try:
        return session.query(Job).filter(Job.title == title).one().status
    finally:
        session.close()


def state(page):
    return page.evaluate(
        """() => ({
            q: document.getElementById('f-q').value,
            sort: document.getElementById('f-sort').value,
            score: document.getElementById('f-score').value,
            status: document.getElementById('f-status').value,
            plats: [...document.querySelectorAll('input[name=platform]:checked')].map(c => c.value),
        })"""
    )


# ---- URL defaults and back/forward sync -----------------------------------


def test_filter_changes_keep_defaults_out_of_url(page, server):
    base = server[0]
    page.goto(base + "/")
    page.wait_for_selector(".job-card")
    page.click("label.chip:has-text('LinkedIn')")
    page.wait_for_function("location.search.includes('platform=linkedin')")
    assert page.url.endswith("/?platform=linkedin")  # no min_score=0, sort, status
    page.select_option("#f-score", "80")
    page.wait_for_function("location.search.includes('min_score=80')")
    page.select_option("#f-score", "0")
    page.wait_for_function("!location.search.includes('min_score')")


def test_back_forward_resyncs_controls(page, server):
    base = server[0]
    page.goto(base + "/")
    page.wait_for_selector(".job-card")
    page.click("label.chip:has-text('LinkedIn')")
    page.wait_for_function("location.search.includes('platform=linkedin')")
    page.select_option("#f-sort", "newest")
    page.wait_for_function("location.search.includes('sort=newest')")
    page.fill("#f-q", "Alpha")
    page.wait_for_function("location.search.includes('q=Alpha')")
    page.select_option("#f-score", "70")
    page.wait_for_function("location.search.includes('min_score=70')")
    assert state(page) == {
        "q": "Alpha", "sort": "newest", "score": "70", "status": "review",
        "plats": ["linkedin"],
    }  # fmt: skip

    page.go_back()
    page.wait_for_function("!location.search.includes('min_score')")
    assert state(page)["score"] == "0" and state(page)["q"] == "Alpha"
    page.go_back()
    page.wait_for_function("!location.search.includes('q=')")
    assert state(page)["q"] == ""
    page.go_back()
    page.wait_for_function("!location.search.includes('sort=')")
    assert state(page)["sort"] == "score" and state(page)["plats"] == ["linkedin"]
    page.go_back()
    page.wait_for_function("location.search === ''")
    assert state(page)["plats"] == []
    page.go_forward()
    page.wait_for_function("location.search.includes('platform=linkedin')")
    assert state(page)["plats"] == ["linkedin"]
    assert page.errors == []


# ---- Open & apply: persistent manual state, undo, mark applied -------------


def test_open_and_apply_shows_manual_state_and_undo_works(page, server):
    base, settings, _ = server
    page.goto(base + "/?q=Delta")
    card = page.locator(".job-card", has_text="Delta API Role")
    card.locator(".act-apply").click()
    page.wait_for_selector(".toast-undo")
    assert status_of(settings, "Delta API Role") == JobStatus.QUEUED
    tag = card.locator(".tag-status")
    tag.wait_for()
    assert "manual apply" in tag.inner_text().lower()
    assert card.locator(".job-actions .btn").all_inner_texts() == [
        "Mark applied", "Not applying",
    ]  # fmt: skip
    # a reload still shows it (it is not hidden by the To review filter)
    page.reload()
    assert "manual apply" in page.locator(".job-card .tag-status").inner_text().lower()


def test_open_and_apply_undo_restores_card(page, server):
    base, settings, _ = server
    page.goto(base + "/?q=Delta")
    page.locator(".job-card .act-apply").click()
    page.click(".toast-undo")
    page.wait_for_function(
        "document.querySelector('.job-card .act-apply') && "
        "!document.querySelector('.job-card .tag-status')"
    )
    assert status_of(settings, "Delta API Role") == JobStatus.MATCHED


def test_mark_applied_removes_card_and_undo_restores(page, server):
    base, settings, _ = server
    page.goto(base + "/")
    card = page.locator(".job-card", has_text="Epsilon API Role")
    card.locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    assert status_of(settings, "Epsilon API Role") == JobStatus.APPLIED
    page.wait_for_function(
        "![...document.querySelectorAll('.job-card')]"
        ".some(c => c.textContent.includes('Epsilon API Role'))"
    )
    page.click(".toast-undo")
    page.wait_for_selector(".job-card:has-text('Epsilon API Role')")
    assert status_of(settings, "Epsilon API Role") == JobStatus.QUEUED


def test_undo_refresh_does_not_override_newer_selection(page, server):
    base, settings, _ = server
    page.goto(base + "/")
    card = page.locator(".job-card", has_text="Epsilon API Role")
    card.locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    page.wait_for_function(
        "![...document.querySelectorAll('.job-card')]"
        ".some(c => c.textContent.includes('Epsilon API Role'))"
    )
    # Make the first card the keyboard selection, then simulate the user
    # selecting a different card right after the undo refresh swapped the list
    # (this listener is on the target, so it runs before the restore on body).
    page.evaluate(
        """() => {
          const cards = () => [...document.querySelectorAll('.job-card')];
          cards().forEach(c => c.classList.remove('active'));
          cards()[0].classList.add('active');
        }"""
    )
    page.evaluate(
        """() => {
          const res = document.getElementById('feed-results');
          res.addEventListener('htmx:afterSettle', () => {
            const cs = [...document.querySelectorAll('.job-card')];
            cs.forEach(c => c.classList.remove('active'));
            cs[cs.length - 1].classList.add('active');
            window.__newer = cs[cs.length - 1].dataset.jobId;
          }, { once: true });
        }"""
    )
    page.click(".toast-undo")
    page.wait_for_function("window.__newer")
    page.wait_for_timeout(200)
    active = page.eval_on_selector_all(
        ".job-card.active", "els => els.map(e => e.dataset.jobId)"
    )
    assert active == [page.evaluate("window.__newer")]


def test_undo_refresh_keeps_selection_made_before_swap(page, server):
    base, settings, _ = server
    page.goto(base + "/")
    card = page.locator(".job-card", has_text="Epsilon API Role")
    card.locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    page.wait_for_function(
        "![...document.querySelectorAll('.job-card')]"
        ".some(c => c.textContent.includes('Epsilon API Role'))"
    )
    page.evaluate(
        """() => {
          const cards = () => [...document.querySelectorAll('.job-card')];
          cards().forEach(c => c.classList.remove('active'));
          cards()[0].classList.add('active');
          // Selection made while the refresh is in flight, just before the
          // swap (this listener runs before the capture listener on body).
          document.getElementById('feed-results').addEventListener(
            'htmx:beforeSwap', () => {
              const cs = cards();
              cs.forEach(c => c.classList.remove('active'));
              cs[cs.length - 1].classList.add('active');
              window.__before = cs[cs.length - 1].dataset.jobId;
            }, { once: true });
        }"""
    )
    page.click(".toast-undo")
    page.wait_for_function("window.__before")
    page.wait_for_timeout(300)
    active = page.eval_on_selector_all(
        ".job-card.active", "els => els.map(e => e.dataset.jobId)"
    )
    assert active == [page.evaluate("window.__before")]


def test_save_during_undo_refresh_keeps_the_saved_card_selected(page, server):
    base, _, _ = server
    page.goto(base + "/")
    page.locator(".job-card", has_text="Epsilon API Role").locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    page.wait_for_function("document.querySelectorAll('.job-card').length === 4")
    # Nothing is selected when Undo is clicked; the list refresh is held back.
    page.evaluate(
        "document.querySelectorAll('.job-card').forEach(c => c.classList.remove('active'))"
    )
    held = []
    page.route(
        lambda url: url.split("?")[0] == base + "/", lambda route: held.append(route)
    )
    with page.expect_request(lambda r: r.url.split("?")[0] == base + "/"):
        page.click(".toast-undo")
    card = page.locator(".job-card", has_text="Gamma Analyst")
    # A swap inside the list while the refresh is pending must not use it up.
    with page.expect_response("**/save"):
        card.locator(".save-btn").click()
    page.wait_for_selector(".job-card .save-btn[aria-pressed=true]")
    page.wait_for_timeout(100)
    assert len(held) == 1
    held[0].continue_()
    page.wait_for_selector(".job-card:has-text('Epsilon API Role')")
    page.wait_for_selector(".job-card.active")
    active = page.locator(".job-card.active")
    assert active.count() == 1 and "Gamma Analyst" in active.inner_text()
    assert page.errors == []


def test_failed_undo_refresh_does_not_select_a_card_later(page, server):
    base, _, _ = server
    page.goto(base + "/")
    page.locator(".job-card", has_text="Epsilon API Role").locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    page.wait_for_function("document.querySelectorAll('.job-card').length === 4")
    page.locator(".job-card").first.evaluate("c => c.classList.add('active')")

    def is_list(url):
        return url.split("?")[0] == base + "/"

    page.route(is_list, lambda route: route.fulfill(status=500, body="busy"))
    with page.expect_response(lambda r: is_list(r.url)):
        page.click(".toast-undo")
    page.unroute(is_list)
    page.wait_for_selector(".toast-danger")
    # A filter change shows a new list, which starts without a selection.
    page.select_option("#f-sort", "newest")
    page.wait_for_selector(".job-card:has-text('Epsilon API Role')")
    page.wait_for_timeout(200)
    assert page.locator(".job-card.active").count() == 0


def test_queue_page_undo_without_filter_form(page, server):
    base, settings, _ = server
    page.goto(base + "/queue/")
    page.locator(".job-card", has_text="Epsilon API Role").locator(".act-mark").click()
    page.wait_for_selector(".toast-undo")
    page.click(".toast-undo")
    page.wait_for_selector(".job-card:has-text('Epsilon API Role')")
    assert status_of(settings, "Epsilon API Role") == JobStatus.QUEUED


# ---- Confirmations ---------------------------------------------------------


def test_overview_apply_approved_asks_before_posting(page, server):
    base, settings, _ = server
    posts = []
    page.on(
        "request",
        lambda r: posts.append(r.url) if "apply-approved" in r.url else None,
    )
    messages = []

    def on_dialog(d):
        messages.append(d.message)
        d.dismiss()

    page.on("dialog", on_dialog)
    page.goto(base + "/overview")
    page.click("text=Apply Approved")
    page.wait_for_timeout(300)
    assert messages and "real applications" in messages[0]
    assert posts == []  # dismissed: nothing was sent


# ---- Error handling --------------------------------------------------------


def test_refused_run_shows_server_message(page, server):
    base, _, profiles = server
    (profiles / "me.yaml").unlink()
    page.goto(base + "/")
    page.evaluate(
        "htmx.ajax('POST', '/actions/discover-only', "
        "{target: '#action-status', swap: 'outerHTML'})"
    )
    page.wait_for_selector("#action-status .alert-danger")
    assert "No profile found" in page.inner_text("#action-status")
    page.wait_for_selector(".toast-danger")
    assert "No profile found" in page.inner_text(".toast-danger")


def test_action_error_without_toast_header_is_reported(page, server):
    base, _, _ = server
    page.goto(base + "/")
    page.route(
        "**/feed/stats",
        lambda route: route.fulfill(status=500, body="<p>Database is locked</p>"),
    )
    page.evaluate("htmx.trigger(document.body, 'feedstats')")
    page.wait_for_selector(".toast-danger")
    assert "Database is locked" in page.inner_text(".toast-danger")


def test_lost_task_poll_stops_with_message(page, server):
    base, _, _ = server
    page.goto(base + "/")
    hits = []
    page.on(
        "request",
        lambda r: hits.append(r.url) if "/actions/status/" in r.url else None,
    )
    page.evaluate(
        """() => {
            const el = document.getElementById('action-status');
            el.outerHTML = '<div id="action-status" hx-get="/actions/status/gone" ' +
              'hx-trigger="every 1s" hx-swap="outerHTML"></div>';
            htmx.process(document.getElementById('action-status'));
        }"""
    )
    page.wait_for_function(
        "document.getElementById('action-status').textContent.includes('lost')",
        timeout=8000,
    )
    n = len(hits)
    page.wait_for_timeout(2500)
    assert len(hits) == n  # polling stopped
    assert json.dumps(page.errors) == "[]"


# ---- Accessibility: drawer modal behaviour, chip tab stops, touch targets ----


def open_drawer(page, base):
    page.goto(base + "/")
    page.wait_for_selector(".job-card")
    opener = page.locator(".job-card .job-title").first
    opener.focus()
    opener.press("Enter")
    page.wait_for_selector("#drawer.open")
    page.wait_for_selector("#drawer-body .panel-actions")
    return opener


def test_drawer_traps_focus_and_returns_it(page, server):
    base = server[0]
    opener = open_drawer(page, base)
    assert page.get_attribute("#drawer", "aria-modal") == "true"
    for _ in range(25):  # more Tab presses than the drawer has stops
        page.keyboard.press("Tab")
        assert page.evaluate(
            "document.getElementById('drawer').contains(document.activeElement)"
        )
    for _ in range(25):
        page.keyboard.press("Shift+Tab")
        assert page.evaluate(
            "document.getElementById('drawer').contains(document.activeElement)"
        )
    page.evaluate(
        "document.getElementById('f-q').focus()"
    )  # stray focus is pulled back
    assert page.evaluate(
        "document.getElementById('drawer').contains(document.activeElement)"
    )
    page.keyboard.press("Escape")
    page.wait_for_function(
        "!document.getElementById('drawer').classList.contains('open')"
    )
    assert opener.evaluate("el => el === document.activeElement")


def test_platform_chips_are_one_tab_stop_with_arrow_navigation(page, server):
    base = server[0]
    page.goto(base + "/")
    page.wait_for_selector(".job-card")
    stops = page.evaluate(
        "[...document.querySelectorAll('.chips input')].filter(i => i.tabIndex >= 0).length"
    )
    assert stops == 1
    page.locator(".chips input").first.focus()
    page.keyboard.press("ArrowRight")
    names = page.evaluate("document.activeElement.value")
    assert names == "indeed"
    page.keyboard.press("End")
    assert page.evaluate("document.activeElement.name") == "bookmarked"
    page.keyboard.press("ArrowRight")  # wraps
    assert page.evaluate("document.activeElement.value") == "linkedin"
    page.keyboard.press("Space")
    page.wait_for_function("location.search.includes('platform=linkedin')")
    # Tab from the chip group lands outside it (not on the next chip)
    page.keyboard.press("Tab")
    assert page.evaluate("!document.activeElement.closest('.chips')")


def test_touch_targets_are_44px_on_coarse_pointers(browser, server):
    ctx = browser.new_context(
        viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
    )
    pg = ctx.new_page()
    pg.goto(server[0] + "/")
    pg.wait_for_selector(".job-card")
    pg.click("#filters-toggle")
    sizes = pg.evaluate(
        """() => [
            '.job-card .act-apply', '.job-card .act-skip', '.job-card .save-btn',
            '.job-card .icon-btn[aria-label="Open original posting"]', '.chip > span',
        ].map(sel => {
            const r = document.querySelector(sel).getBoundingClientRect();
            return [sel, Math.round(r.width), Math.round(r.height)];
        })"""
    )
    ctx.close()
    for sel, w, h in sizes:
        assert h >= 44 and w >= 44, (sel, w, h)


def test_no_horizontal_overflow_at_phone_widths(browser, server):
    base, settings, _ = server
    session = get_session(settings)
    job_id = session.query(Job).first().id
    session.close()
    for width, path in [(390, f"/jobs/{job_id}"), (320, "/settings/"), (320, "/")]:
        ctx = browser.new_context(viewport={"width": width, "height": 800})
        pg = ctx.new_page()
        pg.goto(base + path)
        pg.wait_for_timeout(300)
        scroll = pg.evaluate("document.documentElement.scrollWidth")
        ctx.close()
        assert scroll <= width, (path, width, scroll)


def test_runs_list_shows_status_and_reason_on_phones(browser, server):
    base, settings, _ = server
    session = get_session(settings)
    session.add(
        AgentRun(
            status=RunStatus.FAILED,
            platform="linkedin",
            error_message="Login was refused by the platform, check the credentials",
        )
    )
    session.commit()
    session.close()
    for width in (390, 320):
        ctx = browser.new_context(viewport={"width": width, "height": 800})
        pg = ctx.new_page()
        pg.goto(base + "/runs/")
        heads = pg.locator(".runs-table th:visible").all_inner_texts()
        rights = pg.evaluate(
            """() => ['.badge-red', '.run-reason'].map(sel =>
                document.querySelector('.runs-table ' + sel)
                  .getBoundingClientRect().right)"""
        )
        ctx.close()
        assert heads == ["Run", "Started", "Status"]
        assert max(rights) <= width, (width, rights)
