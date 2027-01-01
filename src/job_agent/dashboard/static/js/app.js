/* Job Agent dashboard behaviour: nav, toasts, drawer, feed actions, shortcuts. */
(function () {
  'use strict';

  // ---- Mobile nav ----
  var navBtn = document.getElementById('nav-toggle');
  var scrim = document.getElementById('nav-scrim');
  function setNav(open) {
    document.body.classList.toggle('nav-open', open);
    if (navBtn) navBtn.setAttribute('aria-expanded', String(open));
  }
  if (navBtn) navBtn.addEventListener('click', function () { setNav(!document.body.classList.contains('nav-open')); });
  if (scrim) scrim.addEventListener('click', function () { setNav(false); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && document.body.classList.contains('nav-open')) {
      setNav(false);
      if (navBtn) navBtn.focus();
    }
  });

  // ---- Mobile filters toggle ----
  var fToggle = document.getElementById('filters-toggle');
  if (fToggle) fToggle.addEventListener('click', function () {
    var f = document.getElementById('filters');
    var open = f.classList.toggle('open');
    fToggle.setAttribute('aria-expanded', String(open));
  });

  // ---- "+N more" tag expanders: a toggle, so keyboard focus stays put ----
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-more]');
    if (!b) return;
    var open = b.getAttribute('aria-expanded') !== 'true';
    if (!b.dataset.more) b.dataset.more = b.textContent;
    b.parentElement.querySelectorAll('.is-extra').forEach(function (t) { t.hidden = !open; });
    b.setAttribute('aria-expanded', String(open));
    b.textContent = open ? 'Show fewer' : b.dataset.more;
  });

  // ---- Toasts ----
  var MAX_TOASTS = 3;
  function toast(message, kind, undo) {
    var box = document.getElementById('toasts');
    if (!box) return;
    var key = (kind || 'success') + '|' + message;
    var live = Array.prototype.filter.call(box.children, function (t) { return !t.classList.contains('out'); });
    // Same message already showing: keep that one and extend it (unless it carries Undo).
    for (var i = 0; i < live.length; i++) {
      if (live[i].dataset.key === key && !undo && !live[i].querySelector('.toast-undo')) {
        if (live[i].__bump) live[i].__bump();
        return;
      }
    }
    // Never more than MAX_TOASTS visible: drop the oldest to make room.
    while (live.length >= MAX_TOASTS) {
      var old = live.shift();
      if (old.__dismiss) old.__dismiss(); else old.remove();
    }
    var el = document.createElement('div');
    el.dataset.key = key;
    el.className = 'toast toast-' + (kind || 'success');
    var txt = document.createElement('span');
    txt.textContent = message;
    el.appendChild(txt);
    var ttl = 3500;
    var timer = null;
    function dismiss() { clearTimeout(timer); el.classList.add('out'); setTimeout(function () { el.remove(); }, 250); }
    el.__dismiss = dismiss;
    el.__bump = function () { clearTimeout(timer); timer = setTimeout(dismiss, ttl); };
    if (undo && undo.url && window.htmx) {
      ttl = 8000;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'toast-undo';
      btn.textContent = 'Undo';
      btn.addEventListener('click', function () {
        btn.disabled = true;
        clearTimeout(timer);
        htmx.ajax('POST', undo.url, { target: 'body', swap: 'none', values: { status: undo.status, from: undo.from, token: undo.token, clear_owner: undo.clear_owner || '' } })
          .then(function () {
            var f = document.getElementById('filters');
            if (f) {
              // The refresh re-renders the list; keep the keyboard selection
              // on the card that was active (the undone job when it is back).
              var res = document.getElementById('feed-results');
              var act = document.querySelector('.job-card.active');
              var keepId = act ? act.dataset.jobId : null;
              if (res && keepId) {
                // Re-capture the active card right before the swap so a
                // selection made while the GET was pending is the one kept.
                res.addEventListener('htmx:beforeSwap', function capture() {
                  res.removeEventListener('htmx:beforeSwap', capture);
                  var cur = document.querySelector('.job-card.active');
                  if (cur) { keepId = cur.dataset.jobId; }
                }, { once: true });
                res.addEventListener('htmx:afterSettle', function restore() {
                  res.removeEventListener('htmx:afterSettle', restore);
                  var c = document.querySelector('.job-card[data-job-id="' + keepId + '"]');
                  // Never override a selection made after the swap.
                  if (c && !document.querySelector('.job-card.active')) { c.classList.add('active'); }
                }, { once: true });
              }
              htmx.trigger(f, 'feedrefresh');
            } else location.reload();
            htmx.trigger(document.body, 'feedstats');
            dismiss();
          }, function () {
            btn.disabled = false;
            timer = setTimeout(dismiss, ttl);
          });
      });
      el.appendChild(btn);
    }
    box.appendChild(el);
    timer = setTimeout(dismiss, ttl);
  }
  document.body.addEventListener('toast', function (e) {
    var d = e.detail || {};
    if (d.message) toast(d.message, d.kind, d.undo);
  });

  // ---- Global request error handling ----
  // htmx 1.x never swaps 4xx/5xx and is silent about them, so report failures here.
  var lastToast = { msg: '', at: 0 };
  function toastOnce(msg, kind) {
    var now = Date.now();
    if (lastToast.msg === msg && now - lastToast.at < 6000) return;  // polling must not spam
    lastToast = { msg: msg, at: now };
    toast(msg, kind || 'danger');
  }
  function serverMessage(xhr) {
    var text = '';
    try {
      var doc = new DOMParser().parseFromString(xhr.responseText || '', 'text/html');
      text = (doc.body.textContent || '').replace(/\s+/g, ' ').trim();
    } catch (_) {}
    if (text.length > 240) text = text.slice(0, 240) + '\u2026';
    return text;
  }
  function pathOf(detail) { return (detail.pathInfo && detail.pathInfo.requestPath) || ''; }
  function isStatusPoll(detail) { return /\/actions\/status\//.test(pathOf(detail)); }
  var pollFails = 0;

  document.body.addEventListener('htmx:beforeSwap', function (e) {
    var d = e.detail, xhr = d.xhr;
    if (!xhr || xhr.status < 400) return;
    var tgt = d.target;
    // A lost task id (404/410) or a refused action: swap the server's message into the
    // status area (which also ends polling, since the replacement has no hx-trigger).
    if (isStatusPoll(d) && (xhr.status === 404 || xhr.status === 410)) {
      d.shouldSwap = true; d.isError = false;
      toastOnce('That run was lost (the dashboard restarted or the task expired). Check Runs for the outcome.', 'warning');
    } else if (tgt && tgt.id === 'action-status' && xhr.status < 500 && /id="action-status"/.test(xhr.responseText || '')) {
      d.shouldSwap = true; d.isError = false;
      toastOnce(serverMessage(xhr) || ('Request failed (' + xhr.status + ')'), 'danger');
    }
  });
  document.body.addEventListener('htmx:responseError', function (e) {
    var xhr = e.detail.xhr;
    if (!xhr) return;
    // Routes that already sent a toast via HX-Trigger have said what went wrong.
    if ((xhr.getResponseHeader('HX-Trigger') || '').indexOf('"toast"') >= 0) return;
    toastOnce(serverMessage(xhr) || ('Request failed (' + xhr.status + ')'), 'danger');
  });
  document.body.addEventListener('htmx:sendError', function (e) {
    if (isStatusPoll(e.detail)) {
      // Dashboard unreachable while polling a run: stop after a few misses.
      if (++pollFails >= 5) {
        var el = e.detail.elt;
        if (el && el.isConnected) {
          el.outerHTML = '<div id="action-status" class="run-status"><div class="alert alert-warning">Lost contact with the dashboard. Reload the page to check on the run.</div></div>';
        }
        pollFails = 0;
      }
    }
    toastOnce('Cannot reach the dashboard. Is it still running?', 'danger');
  });
  document.body.addEventListener('htmx:afterRequest', function (e) {
    if (e.detail.successful && isStatusPoll(e.detail)) pollFails = 0;
  });

  // ---- Filter controls <-> URL ----
  var FILTER_DEFAULTS = { q: '', status: 'review', sort: 'score', min_score: '0' };
  // Keep the pushed URL clean: leave out parameters that are just the defaults.
  document.body.addEventListener('htmx:configRequest', function (e) {
    var el = e.detail.elt;
    if (!el || el.id !== 'filters') return;
    Object.keys(FILTER_DEFAULTS).forEach(function (k) {
      if (e.detail.parameters[k] === FILTER_DEFAULTS[k]) delete e.detail.parameters[k];
    });
  });
  function setSelect(id, value, label) {
    var sel = document.getElementById(id);
    if (!sel) return;
    if (!Array.prototype.some.call(sel.options, function (o) { return o.value === value; })) {
      var o = document.createElement('option');
      o.value = value; o.textContent = label || value;
      sel.appendChild(o);
    }
    sel.value = value;
  }
  // Back/forward restores the page body but not control state: re-sync from the URL.
  function syncFiltersFromUrl() {
    var form = document.getElementById('filters');
    if (!form) return;
    var sp = new URLSearchParams(location.search);
    var q = document.getElementById('f-q');
    if (q) q.value = sp.get('q') || '';
    setSelect('f-status', sp.get('status') || FILTER_DEFAULTS.status);
    setSelect('f-sort', sp.get('sort') || FILTER_DEFAULTS.sort);
    var ms = sp.get('min_score') || FILTER_DEFAULTS.min_score;
    setSelect('f-score', ms, ms + '% and up');
    var plats = sp.getAll('platform');
    form.querySelectorAll('input[name="platform"]').forEach(function (cb) { cb.checked = plats.indexOf(cb.value) >= 0; });
    var bm = form.querySelector('input[name="bookmarked"]');
    if (bm) bm.checked = sp.get('bookmarked') === '1';
  }
  window.addEventListener('popstate', syncFiltersFromUrl);
  document.body.addEventListener('htmx:historyRestore', syncFiltersFromUrl);

  // ---- Drawer ----
  var drawer = document.getElementById('drawer');
  var dScrim = document.getElementById('drawer-scrim');
  var lastFocus = null;
  var drawerGen = 0;      // bumped on close; stale panel responses are dropped
  var drawerSeq = 0;      // bumped per panel request; only the newest response may swap
  var drawerReq = null;   // element that issued the pending panel request
  function openDrawer() {
    if (!drawer) return;
    if (!drawer.classList.contains('open')) lastFocus = document.activeElement;
    drawer.classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
    if (dScrim) dScrim.classList.add('open');
    drawer.focus();
  }
  function closeDrawer() {
    if (!drawer || !drawer.classList.contains('open')) return;
    drawerGen++;
    if (window.htmx && drawerReq) { try { htmx.trigger(drawerReq, 'htmx:abort'); } catch (_) {} }
    drawerReq = null;
    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
    if (dScrim) dScrim.classList.remove('open');
    if (lastFocus && lastFocus.isConnected && lastFocus.focus) {
      lastFocus.focus();
    } else {
      // The opener is gone (card removed/re-rendered): land on the selected card.
      var back = document.querySelector('.job-card.active') || document.querySelector('.job-card');
      if (back) back.focus({ preventScroll: true });
    }
  }
  // Modal behaviour: keep Tab (and stray focus) inside the open drawer.
  function drawerFocusables() {
    return Array.prototype.slice.call(drawer.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )).filter(function (el) { return el.offsetParent !== null || el === document.activeElement; });
  }
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Tab' || !drawer || !drawer.classList.contains('open')) return;
    var list = drawerFocusables();
    if (!list.length) { e.preventDefault(); drawer.focus(); return; }
    var first = list[0], last = list[list.length - 1], a = document.activeElement;
    if (!drawer.contains(a)) { e.preventDefault(); first.focus(); return; }
    if (e.shiftKey && (a === first || a === drawer)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && a === last) { e.preventDefault(); first.focus(); }
  });
  document.addEventListener('focusin', function (e) {
    if (!drawer || !drawer.classList.contains('open')) return;
    var t = e.target;
    if (drawer.contains(t) || (t.closest && t.closest('#toasts'))) return;
    drawer.focus();
  });
  if (drawer) {
    document.getElementById('drawer-close').addEventListener('click', closeDrawer);
    dScrim.addEventListener('click', closeDrawer);
    // API-source jobs have no auto-applicator: open the posting for a manual apply.
  // Must happen synchronously in the click handler to avoid popup blockers.
  document.body.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('[data-open-url]');
    if (!btn || btn.disabled || !btn.dataset.openUrl) return;
    window.open(btn.dataset.openUrl, '_blank', 'noopener,noreferrer');
  });

  document.body.addEventListener('htmx:beforeRequest', function (e) {
      if (e.detail.target && e.detail.target.id === 'drawer-body') {
        drawerReq = e.detail.elt;
        drawerSeq++;
        if (e.detail.xhr) { e.detail.xhr.__seq = drawerSeq; e.detail.xhr.__gen = drawerGen; }
      }
    });
    document.body.addEventListener('htmx:beforeSwap', function (e) {
      var t = e.detail.target;
      if (!t || t.id !== 'drawer-body') return;
      var xhr = e.detail.xhr;
      var m = /\/feed\/(\d+)\/panel/.exec((e.detail.pathInfo && e.detail.pathInfo.requestPath) || '');
      var sel = document.querySelector('.job-card.active');
      if (!xhr || xhr.__gen !== drawerGen || xhr.__seq !== drawerSeq ||
          (m && sel && sel.dataset.jobId !== m[1])) {
        e.detail.shouldSwap = false;  // closed, superseded, or no longer the selected job
      }
    });
    document.body.addEventListener('htmx:afterSwap', function (e) {
      if (e.detail.target && e.detail.target.id === 'drawer-body') { drawerReq = null; openDrawer(); }
    });
  }

  // ---- Optimistic apply/skip ----
  function cardFor(id) { return document.querySelector('.job-card[data-job-id="' + id + '"]'); }

  // Swap a card for its fresh server rendering (status tag, buttons), keeping selection.
  function currentStatusFilter() {
    var st = new URLSearchParams(location.search).get('status');
    if (st) return st;
    return location.pathname.indexOf('/queue') === 0 ? 'queued' : 'review';
  }
  function refreshCard(card) {
    var id = card.dataset.jobId;
    var qs = '?status=' + encodeURIComponent(currentStatusFilter());
    if (card.dataset.savedView) qs += '&bookmarked=1';
    return fetch('/feed/' + id + '/card' + qs, { headers: { 'HX-Request': 'true' } })
      .then(function (r) { if (!r.ok) throw new Error('card ' + r.status); return r.text(); })
      .then(function (html) {
        var tpl = document.createElement('template');
        tpl.innerHTML = html.trim();
        var fresh = tpl.content.firstElementChild;
        if (!fresh || !card.isConnected) return;
        var wasActive = card.classList.contains('active');
        var hadFocus = card.contains(document.activeElement);
        card.replaceWith(fresh);
        if (window.htmx) htmx.process(fresh);
        if (wasActive) { fresh.classList.add('active'); if (hadFocus) fresh.focus({ preventScroll: true }); }
      })
      .catch(function () {
        // Fall back to a full list refresh.
        var f = document.getElementById('filters');
        if (f) htmx.trigger(f, 'feedrefresh'); else location.reload();
      });
  }

  document.body.addEventListener('htmx:beforeRequest', function (e) {
    var btn = e.detail.elt;
    if (!btn || !btn.dataset || !btn.dataset.jobAction) return;
    var card = cardFor(btn.dataset.jobId);
    if (card) card.classList.add('leaving');
    // Actions taken inside the drawer keep it open (it re-renders with the new state).
    if (!(btn.closest && btn.closest('#drawer'))) closeDrawer();
  });
  function refreshDrawer(id) {
    if (!drawer || !drawer.classList.contains('open')) return;
    var body = document.getElementById('drawer-body');
    var gen = drawerGen;
    fetch('/feed/' + id + '/panel', { headers: { 'HX-Request': 'true' } })
      .then(function (r) { if (!r.ok) throw new Error('panel ' + r.status); return r.text(); })
      .then(function (html) {
        if (gen !== drawerGen || !drawer.classList.contains('open')) return;
        var cur = body.querySelector('[data-job-id]');
        if (cur && cur.dataset.jobId !== String(id)) return;  // moved on to another job
        body.innerHTML = html;
        if (window.htmx) htmx.process(body);
        drawer.focus();
      })
      .catch(function () {});
  }
  document.body.addEventListener('htmx:afterRequest', function (e) {
    var btn = e.detail.elt;
    if (!btn || !btn.dataset || !btn.dataset.jobAction) return;
    var inDrawer = !!(btn.closest && btn.closest('#drawer'));
    if (inDrawer && e.detail.successful) refreshDrawer(btn.dataset.jobId);
    var card = cardFor(btn.dataset.jobId);
    if (!card) return;
    if (e.detail.successful) {
      var action = btn.dataset.jobAction;
      var keep = action === 'apply' ? card.dataset.keepApply === '1'
        : action === 'mark-applied' ? card.dataset.keepApplied === '1'
        : card.dataset.keepSkip === '1';
      if (keep) {
        // New status still matches the active filter: re-render the card from the server.
        card.classList.remove('leaving');
        refreshCard(card);
        return;
      }
      var next = card.nextElementSibling;
      setTimeout(function () {
        var wasActive = card.classList.contains('active');
        card.remove();
        if (wasActive) {
          var target = (next && next.classList.contains('job-card')) ? next : document.querySelector('.job-card');
          if (target) setActive(target);
        }
        if (!document.querySelector('.job-card')) {
          var f = document.getElementById('filters');
          if (f) htmx.trigger(f, 'feedrefresh');
        }
      }, 200);
    } else {
      card.classList.remove('leaving');
      if (e.detail.xhr && e.detail.xhr.status === 409) {
        // Server already sent a "No longer actionable" toast; refresh stale state.
        var f409 = document.getElementById('filters');
        if (f409) htmx.trigger(f409, 'feedrefresh');
        htmx.trigger(document.body, 'feedstats');
      }
      // Other failures (4xx/5xx/network) are reported by the global error handlers below.
    }
  });

  // ---- Unsave in the saved view: drop the card ----
  document.body.addEventListener('htmx:beforeRequest', function (e) {
    var el = e.detail.elt;
    if (el && el.classList && el.classList.contains('save-btn')) {
      var x = e.detail.xhr;
      if (x) { x.__card = el.closest('.job-card'); x.__wasSaved = el.getAttribute('aria-pressed') === 'true'; }
    }
  });
  document.body.addEventListener('htmx:afterRequest', function (e) {
    var el = e.detail.elt;
    var xhr = e.detail.xhr;
    var card = xhr && xhr.__card;
    // Toggle: a saved job being clicked ends up unsaved.
    if (!card || !e.detail.successful || !card.dataset.savedView || !xhr.__wasSaved) return;
    var wasActive = card.classList.contains('active');
    var next = card.nextElementSibling;
    card.remove();
    if (wasActive) {
      var t = (next && next.classList.contains('job-card')) ? next : document.querySelector('.job-card');
      if (t) setActive(t);
    }
    if (!document.querySelector('.job-card')) {
      var f = document.getElementById('filters');
      if (f) htmx.trigger(f, 'feedrefresh');
    }
  });

  // ---- Overview: the Apply approved confirmation counts the selected profile ----
  (function () {
    var sel = document.getElementById('ov-profile');
    var btn = document.getElementById('ov-apply-approved');
    if (!sel || !btn) return;
    var seq = 0;
    sel.addEventListener('change', function () {
      var mine = ++seq;
      // No stale count may be confirmed while the new one is loading.
      btn.disabled = true;
      fetch('/feed/approved-count?profile=' + encodeURIComponent(sel.value))
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (mine !== seq) return;  // a newer selection superseded this one
          var n = d.count;
          btn.setAttribute('hx-confirm', 'Start applying to ' + n + ' approved job' +
            (n === 1 ? '' : 's') + ' now? This submits real applications.');
          btn.disabled = false;
        }).catch(function () {
          if (mine !== seq) return;
          // Recovery: the count is unknown, so confirm without a number.
          btn.setAttribute('hx-confirm', 'Start applying to the approved jobs for this profile now? This submits real applications.');
          btn.disabled = false;
        });
    });
  })();

  // ---- Discovery run: refresh feed when finished ----
  document.body.addEventListener('htmx:afterSettle', function (e) {
    // The swap is outerHTML, so detail.target is detached; read the replacement.
    var t = document.getElementById('action-status');
    var src = e.detail.elt;
    var fromStatus = (e.detail.target && e.detail.target.id === 'action-status') ||
      (src && src.id === 'run-discovery') || (src && src.id === 'action-status');
    // A failed run may still have committed results, so the server marks every
    // terminal state (data-terminal) instead of relying on the word "completed".
    if (fromStatus && t && (t.dataset.terminal === '1' || /completed/i.test(t.textContent))) {
      var f = document.getElementById('filters');
      if (f) htmx.trigger(f, 'feedrefresh');
      htmx.trigger(document.body, 'feedstats');
    }
  });

  // ---- Roving tabindex: a chip group is one Tab stop, arrow keys move within it ----
  function initRoving(group) {
    var all = Array.prototype.slice.call(group.querySelectorAll('input[type="checkbox"]'));
    if (!all.length) return;
    // Chips can be hidden (empty platforms), so work from the visible ones.
    function vis() { return all.filter(function (i) { return i.offsetParent !== null; }); }
    var pendingFocus = false;
    function setTab(cur) { all.forEach(function (i) { i.tabIndex = i === cur ? 0 : -1; }); }
    function reset() {
      var v = vis();
      // Keep the tab stop on the focused chip so Shift+Tab leaves the group.
      var f = v.indexOf(document.activeElement) >= 0 ? document.activeElement : null;
      setTab(f || v.filter(function (i) { return i.checked; })[0] || v[0]);
    }
    reset();
    // A toggled chip can hide itself (cleared platform with no jobs) before
    // any swap; recompute the tab stop and rescue focus from a hidden chip.
    group.addEventListener('change', function () {
      var focused = all.indexOf(document.activeElement) >= 0;
      var hidden = focused && vis().indexOf(document.activeElement) < 0;
      reset();
      if (hidden) {
        var t = all.filter(function (i) { return i.tabIndex === 0; })[0];
        if (t) t.focus();
      }
    });
    // Counts refresh out-of-band, which can show or hide chips.
    document.body.addEventListener('htmx:beforeSwap', function () {
      pendingFocus = all.indexOf(document.activeElement) >= 0;
    });
    document.body.addEventListener('htmx:afterSwap', function () {
      var had = pendingFocus;
      pendingFocus = false;
      var wasHidden = had && vis().indexOf(document.activeElement) < 0;
      reset();
      if (wasHidden) {
        var t = all.filter(function (i) { return i.tabIndex === 0; })[0];
        if (t) t.focus();
      }
    });
    // The row can be collapsed (<=768px) until Filters opens: restore the tab
    // stop when it opens or the viewport crosses the breakpoint.
    var ft = document.getElementById('filters-toggle');
    if (ft) ft.addEventListener('click', reset);
    window.addEventListener('resize', reset);
    group.addEventListener('focusin', function (e) { if (all.indexOf(e.target) >= 0) setTab(e.target); });
    group.addEventListener('keydown', function (e) {
      var items = vis(), i = items.indexOf(e.target);
      if (i < 0) return;
      var n = items.length, next = null;
      if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = items[(i + 1) % n];
      else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = items[(i - 1 + n) % n];
      else if (e.key === 'Home') next = items[0];
      else if (e.key === 'End') next = items[n - 1];
      if (next) { e.preventDefault(); next.focus(); }
    });
  }
  document.querySelectorAll('[data-roving]').forEach(initRoving);

  // ---- Keyboard navigation ----
  function cards() { return Array.prototype.slice.call(document.querySelectorAll('.job-card:not(.leaving)')); }
  function setActive(card, noFocus) {
    cards().forEach(function (c) { c.classList.remove('active'); });
    if (!card) return;
    card.classList.add('active');
    if (!noFocus) card.focus({ preventScroll: true });
    card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
  // Move selection; if the drawer is open, reload it so it matches the target of a/s.
  function moveActive(card) {
    if (!card) return;
    var changed = !card.classList.contains('active');
    // With the drawer open, focus stays inside it (it is modal).
    setActive(card, drawer && drawer.classList.contains('open'));
    if (changed && drawer && drawer.classList.contains('open') && window.htmx) {
      htmx.ajax('GET', '/feed/' + card.dataset.jobId + '/panel', { target: '#drawer-body', swap: 'innerHTML' });
    }
  }
  document.addEventListener('click', function (e) {
    var c = e.target.closest && e.target.closest('.job-card');
    if (c && !c.classList.contains('active')) {
      cards().forEach(function (x) { x.classList.remove('active'); });
      c.classList.add('active');
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var tag = (e.target.tagName || '').toLowerCase();
    var typing = tag === 'input' || tag === 'textarea' || tag === 'select' || e.target.isContentEditable;
    if (e.key === 'Escape') {
      if (drawer && drawer.classList.contains('open')) { closeDrawer(); return; }
      if (typing) e.target.blur();
      return;
    }
    var feedRoot = document.getElementById('feed-results') || document.getElementById('job-list');
    if (typing || !feedRoot) return;
    var inFeed = feedRoot.contains(e.target) || e.target === document.body || e.target === document.documentElement || (drawer && drawer.contains(e.target));
    if (!inFeed) return;
    var list = cards();
    var idx = list.findIndex(function (c) { return c.classList.contains('active'); });
    var active = idx >= 0 ? list[idx] : null;
    switch (e.key) {
      case 'j': e.preventDefault(); moveActive(list[Math.min(idx + 1, list.length - 1)]); break;
      case 'k': e.preventDefault(); moveActive(list[Math.max(idx - 1, 0)]); break;
      case 'a': if (active && active.querySelector('.act-apply') && !active.querySelector('.act-apply').disabled) { e.preventDefault(); active.querySelector('.act-apply').click(); } break;
      case 's': if (active && active.querySelector('.act-skip') && !active.querySelector('.act-skip').disabled) { e.preventDefault(); active.querySelector('.act-skip').click(); } break;
      case 'b': if (active && active.querySelector('.save-btn')) { e.preventDefault(); active.querySelector('.save-btn').click(); } break;
      case 'o': if (active && active.dataset.url) { e.preventDefault(); window.open(active.dataset.url, '_blank', 'noopener'); } break;
      case 'Enter':
        if (active && tag !== 'button' && tag !== 'a') { e.preventDefault(); active.querySelector('.job-title').click(); }
        break;
      case '/': e.preventDefault(); var q = document.getElementById('f-q'); if (q) q.focus(); break;
    }
  });
})();
