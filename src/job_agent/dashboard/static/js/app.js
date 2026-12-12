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

  // ---- Toasts ----
  function toast(message, kind) {
    var box = document.getElementById('toasts');
    if (!box) return;
    var el = document.createElement('div');
    el.className = 'toast toast-' + (kind || 'success');
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.classList.add('out'); setTimeout(function () { el.remove(); }, 250); }, 3500);
  }
  document.body.addEventListener('toast', function (e) {
    var d = e.detail || {};
    if (d.message) toast(d.message, d.kind);
  });

  // ---- Drawer ----
  var drawer = document.getElementById('drawer');
  var dScrim = document.getElementById('drawer-scrim');
  var lastFocus = null;
  var drawerGen = 0;      // bumped on close; stale panel responses are dropped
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
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }
  if (drawer) {
    document.getElementById('drawer-close').addEventListener('click', closeDrawer);
    dScrim.addEventListener('click', closeDrawer);
    document.body.addEventListener('htmx:beforeRequest', function (e) {
      if (e.detail.target && e.detail.target.id === 'drawer-body') {
        drawerReq = e.detail.elt;
        e.detail.elt.__drawerGen = drawerGen;
      }
    });
    document.body.addEventListener('htmx:beforeSwap', function (e) {
      var t = e.detail.target;
      if (t && t.id === 'drawer-body' && e.detail.requestConfig &&
          e.detail.requestConfig.elt.__drawerGen !== drawerGen) {
        e.detail.shouldSwap = false;  // drawer closed since request started
      }
    });
    document.body.addEventListener('htmx:afterSwap', function (e) {
      if (e.detail.target && e.detail.target.id === 'drawer-body') { drawerReq = null; openDrawer(); }
    });
  }

  // ---- Optimistic apply/skip ----
  function cardFor(id) { return document.querySelector('.job-card[data-job-id="' + id + '"]'); }

  document.body.addEventListener('htmx:beforeRequest', function (e) {
    var btn = e.detail.elt;
    if (!btn || !btn.dataset || !btn.dataset.jobAction) return;
    var card = cardFor(btn.dataset.jobId);
    if (card) card.classList.add('leaving');
    closeDrawer();
  });
  document.body.addEventListener('htmx:afterRequest', function (e) {
    var btn = e.detail.elt;
    if (!btn || !btn.dataset || !btn.dataset.jobAction) return;
    var card = cardFor(btn.dataset.jobId);
    if (!card) return;
    if (e.detail.successful) {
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
      } else {
        toast('Action failed. Try again.', 'danger');
      }
    }
  });

  // ---- Discovery run: refresh feed when finished ----
  document.body.addEventListener('htmx:afterSettle', function (e) {
    // The swap is outerHTML, so detail.target is detached; read the replacement.
    var t = document.getElementById('action-status');
    var src = e.detail.elt;
    var fromStatus = (e.detail.target && e.detail.target.id === 'action-status') ||
      (src && src.id === 'run-discovery') || (src && src.id === 'action-status');
    if (fromStatus && t && /completed/i.test(t.textContent)) {
      var f = document.getElementById('filters');
      if (f) htmx.trigger(f, 'feedrefresh');
      htmx.trigger(document.body, 'feedstats');
    }
  });

  // ---- Keyboard navigation ----
  function cards() { return Array.prototype.slice.call(document.querySelectorAll('.job-card:not(.leaving)')); }
  function setActive(card) {
    cards().forEach(function (c) { c.classList.remove('active'); });
    if (!card) return;
    card.classList.add('active');
    card.focus({ preventScroll: true });
    card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
  // Move selection; if the drawer is open, reload it so it matches the target of a/s.
  function moveActive(card) {
    if (!card) return;
    var changed = !card.classList.contains('active');
    setActive(card);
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
      case 'a': if (active) { e.preventDefault(); active.querySelector('.act-apply').click(); } break;
      case 's': if (active) { e.preventDefault(); active.querySelector('.act-skip').click(); } break;
      case 'o': if (active && active.dataset.url) { e.preventDefault(); window.open(active.dataset.url, '_blank', 'noopener'); } break;
      case 'Enter':
        if (active && tag !== 'button' && tag !== 'a') { e.preventDefault(); active.querySelector('.job-title').click(); }
        break;
      case '/': e.preventDefault(); var q = document.getElementById('f-q'); if (q) q.focus(); break;
    }
  });
})();
