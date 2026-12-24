/* Users and Service accounts: the key window, the tables, the owner
   picker, the account drawer.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

/* ── API key modal ──
   The listings carry no keys, so the real one is fetched per account
   when the modal opens (GET /admin/users/{id}/api-key, which is logged). */
var currentUserId = null;
function showKeyModal(el) {
    var uid = el.dataset.uid;
    currentUserId = uid;
    document.getElementById('modalUsername').textContent = el.dataset.username;
    var field = document.getElementById('modalKeyValue');
    field.value = 'Loading…';
    document.getElementById('modalCopyFeedback').textContent = '';
    document.getElementById('keyModal').classList.remove('hidden');
    document.getElementById('modalRefreshBtn').focus();
    fetch('/admin/users/' + uid + '/api-key')
        .then(function(r) { return r.json(); })
        .then(function(d) {
            // A slow response must not overwrite a modal reopened on someone else.
            if (currentUserId !== uid) return;
            field.value = d.ok ? d.api_key : 'Failed to load key';
        })
        .catch(function() { if (currentUserId === uid) field.value = 'Failed to load key'; });
}
function closeKeyModal() { document.getElementById('keyModal').classList.add('hidden'); currentUserId = null; }

function copyToClipboard(text, el) {
    function done() { el.textContent = 'Copied to clipboard!'; setTimeout(function(){ el.textContent = ''; }, 2000); }
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done);
    } else {
        var ta = document.createElement('textarea'); ta.value = text; ta.style.position = 'fixed'; ta.style.left = '-9999px';
        document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
        done();
    }
}
function copyModalKey() { copyToClipboard(document.getElementById('modalKeyValue').value, document.getElementById('modalCopyFeedback')); }

function refreshKey() {
    var uid = currentUserId;
    if (!uid) return;
    gwConfirm('Regenerate the API key of ' + document.getElementById('modalUsername').textContent +
              '? The old key stops working immediately.', { okLabel: 'Regenerate', danger: true })
    .then(function(ok) {
        if (!ok) return;
        var btn = document.getElementById('modalRefreshBtn'); btn.disabled = true; btn.classList.add('opacity-50');
        gwPost('/admin/users/' + uid + '/refresh-key')
            .then(function(data) {
                if (currentUserId !== uid) return;
                document.getElementById('modalKeyValue').value = data.api_key;
                document.getElementById('modalCopyFeedback').textContent = 'Key regenerated!';
                setTimeout(function() { document.getElementById('modalCopyFeedback').textContent = ''; }, 3000);
            })
            .catch(function(err) { gwToast('Regenerate failed — ' + err.message, 'error'); })
            .then(function() { btn.disabled = false; btn.classList.remove('opacity-50'); });
    });
}
document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape' && !document.getElementById('keyModal').classList.contains('hidden')) closeKeyModal();
});

/* ── Users tab: Users / Apps panels ──
   The panels come from _admin_user_table.html. Search, sort, filter and
   paging fetch GET /admin/user-table (same query parameters as /admin)
   and swap one panel, instead of reloading /admin and re-running every
   report on it. The URL keeps the state, so a reload shows the same page. */
var um = (function() {
    var KEYS = ['q', 'sort', 'status', 'offset', 'limit', 'app_offset', 'app_limit'];
    var seq = { users: 0, apps: 0 };

    function current() {
        try { return sessionStorage.getItem('umTab') === 'apps' ? 'apps' : 'users'; } catch (e) { return 'users'; }
    }
    function panel(kind) { return document.querySelector('[data-um-panel="' + kind + '"]'); }

    function show(kind) {
        try { sessionStorage.setItem('umTab', kind); } catch (e) {}
        ['users', 'apps'].forEach(function(k) {
            var p = panel(k);
            if (p) p.classList.toggle('hidden', k !== kind);
            var b = document.querySelector('[data-um-tab="' + k + '"]');
            b.classList.toggle('bg-n3', k === kind);
            b.classList.toggle('text-t1', k === kind);
            b.classList.toggle('text-t4', k !== kind);
            b.setAttribute('aria-selected', k === kind ? 'true' : 'false');
        });
    }

    function state() {
        var params = new URLSearchParams(location.search), out = new URLSearchParams();
        KEYS.forEach(function(k) { if (params.has(k)) out.set(k, params.get(k)); });
        return out;
    }

    function setState(params) {
        var qs = params.toString();
        history.replaceState(null, '', location.pathname + (qs ? '?' + qs : '') + '#users');
        var filtered = params.get('q') || (params.get('status') || 'all') !== 'all' || (params.get('sort') || 'id') !== 'id';
        document.getElementById('umClear').classList.toggle('hidden', !filtered);
    }

    function load(kind) {
        var p = panel(kind);
        var mine = ++seq[kind];
        var params = state();
        params.set('kind', kind);
        if (p) p.classList.add('is-loading');
        return fetch('/admin/user-table?' + params.toString(), { credentials: 'same-origin' })
            .then(function(r) {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.text();
            })
            .then(function(html) {
                if (mine !== seq[kind]) return;  // a newer load for this panel won
                var box = document.createElement('div');
                box.innerHTML = html.trim();
                var fresh = box.querySelector('[data-um-panel]');
                panel(kind).replaceWith(fresh);
                document.querySelector('[data-um-count="' + kind + '"]').textContent = fresh.dataset.total;
                show(current());
                paintBulk();
            })
            .catch(function(err) {
                if (mine !== seq[kind]) return;
                if (p) p.classList.remove('is-loading');
                gwToast('Could not load the ' + kind + ' table — ' + err.message, 'error');
            });
    }

    // A search that only matches the other kind (say, an app account
    // linked from "Near daily limit") opens that kind's panel.
    function followResults() {
        var here = current(), there = here === 'users' ? 'apps' : 'users';
        var nHere = +(panel(here) || {dataset: {}}).dataset.total, nThere = +(panel(there) || {dataset: {}}).dataset.total;
        if (state().get('q') && nHere === 0 && nThere > 0) show(there);
    }

    document.addEventListener('click', function(e) {
        var tab = e.target.closest && e.target.closest('[data-um-tab]');
        if (tab) { clearTicks(); show(tab.dataset.umTab); paintBulk(); return; }
        var a = e.target.closest && e.target.closest('a[data-um-nav]');
        if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        var next = new URLSearchParams(new URL(a.href, location.href).search);
        setState(next);
        load(a.dataset.umNav);
    });

    var form = document.getElementById('umSearch');
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        var next = state();
        ['offset', 'app_offset'].forEach(function(k) { next.delete(k); });  // new results start at page 1
        ['q', 'sort', 'status'].forEach(function(k) {
            var v = form.elements[k].value.trim();
            var dflt = { q: '', sort: 'id', status: 'all' }[k];
            if (v && v !== dflt) next.set(k, v); else next.delete(k);
        });
        // One "per page" for both tables.
        var size = form.elements.limit.value;
        ['limit', 'app_limit'].forEach(function(k) { if (size && size !== '15') next.set(k, size); else next.delete(k); });
        setState(next);
        Promise.all([load('users'), load('apps')]).then(followResults);
    });
    form.querySelectorAll('select').forEach(function(sel) {
        sel.addEventListener('change', function() { form.requestSubmit(); });
    });
    document.getElementById('umClear').addEventListener('click', function(e) {
        e.preventDefault();
        form.elements.q.value = ''; form.elements.sort.value = 'id'; form.elements.status.value = 'all';
        form.requestSubmit();
    });

    /* ── Several accounts at once ──
       The check boxes of the table on screen and the bar under it
       (#umBulk): one change, with its value named, for every row ticked
       (POST /admin/users/bulk-update). A table that is reloaded or
       switched away from starts with nothing ticked. */
    var bulk = document.getElementById('umBulk'), bulkAction = document.getElementById('umBulkAction'),
        bulkAmount = document.getElementById('umBulkAmount'), bulkApply = document.getElementById('umBulkApply');
    var BULK = {
        'limit':        { label: 'set the daily limit to $', amount: true },
        'cloud-limit':  { label: 'set the cloud cap to $', amount: true, hint: 'empty = follow the default' },
        'azure:on':     { label: 'grant Azure access to' },      'azure:off':    { label: 'revoke Azure access from' },
        'bedrock:on':   { label: 'grant AWS access to' },        'bedrock:off':  { label: 'revoke AWS access from' },
        'waive:on':     { label: 'waive the concurrency limit for' }, 'waive:off': { label: 'apply the concurrency limit to' },
        'overflow:on':  { label: 'allow cloud overflow for' },   'overflow:off': { label: 'keep on-prem (no cloud overflow)' },
        'disable:on':   { label: 'disable', danger: true },      'disable:off':  { label: 'enable' }
    };
    function ticked() {
        var p = panel(current());
        return p ? Array.prototype.slice.call(p.querySelectorAll('[data-um-select]:checked')) : [];
    }
    function paintBulk() {
        var p = panel(current()), rows = ticked();
        if (p) {
            Array.prototype.forEach.call(p.querySelectorAll('[data-um-select]'), function(box) {
                box.closest('tr').classList.toggle('is-selected', box.checked);
            });
            var all = p.querySelector('[data-um-select-all]'), boxes = p.querySelectorAll('[data-um-select]');
            if (all) {
                all.checked = boxes.length > 0 && rows.length === boxes.length;
                all.indeterminate = rows.length > 0 && rows.length < boxes.length;
            }
        }
        bulk.classList.toggle('hidden', rows.length === 0);
        bulk.querySelector('[data-um-bulk-count]').textContent = rows.length;
        var spec = BULK[bulkAction.value];
        bulkAmount.classList.toggle('hidden', !(spec && spec.amount));
        bulkAmount.querySelector('[data-um-bulk-hint]').textContent = (spec && spec.hint) || '';
        bulkApply.disabled = !spec || rows.length === 0;
    }
    function clearTicks() {
        Array.prototype.forEach.call(document.querySelectorAll('[data-um-select]:checked'), function(box) { box.checked = false; });
        paintBulk();
    }
    document.addEventListener('change', function(e) {
        var t = e.target;
        if (!t.matches) return;
        if (t.matches('[data-um-select-all]')) {
            Array.prototype.forEach.call(t.closest('[data-um-panel]').querySelectorAll('[data-um-select]'), function(box) { box.checked = t.checked; });
            paintBulk();
        } else if (t.matches('[data-um-select]')) paintBulk();
    });
    bulkAction.addEventListener('change', function() {
        paintBulk();
        if (BULK[bulkAction.value] && BULK[bulkAction.value].amount) bulkAmount.querySelector('input').focus();
    });
    document.getElementById('umBulkClear').addEventListener('click', clearTicks);
    bulkApply.addEventListener('click', function() {
        var rows = ticked(), choice = bulkAction.value, spec = BULK[choice];
        if (!spec || !rows.length) return;
        var parts = choice.split(':'), amount = bulkAmount.querySelector('input').value.trim();
        if (choice === 'limit' && amount === '') { gwToast('Type the daily limit first.', 'error'); return; }
        var names = rows.map(function(box) { return box.closest('tr').dataset.username; });
        var who = rows.length === 1 ? names[0]
            : rows.length + ' accounts (' + names.slice(0, 3).join(', ') + (names.length > 3 ? ' and ' + (names.length - 3) + ' more' : '') + ')';
        var what = spec.amount
            ? (choice === 'cloud-limit' && amount === '' ? 'Make the cloud cap follow the default for ' + who : spec.label.charAt(0).toUpperCase() + spec.label.slice(1) + amount + ' for ' + who)
            : spec.label.charAt(0).toUpperCase() + spec.label.slice(1) + ' ' + who;
        gwConfirm(what + '?', { okLabel: 'Apply', danger: !!spec.danger }).then(function(ok) {
            if (!ok) return;
            var body = new URLSearchParams();
            body.set('ids', rows.map(function(box) { return box.value; }).join(','));
            body.set('action', parts[0]);
            if (spec.amount) body.set('value', amount); else body.set('enabled', parts[1]);
            bulkApply.disabled = true;
            var kind = current();
            gwPost('/admin/users/bulk-update', body)
                .then(function(data) {
                    var said = data.changed + ' changed';
                    if (data.unchanged) said += ', ' + data.unchanged + ' already so';
                    if (data.skipped && data.skipped.length) {
                        said += ', ' + data.skipped.length + ' skipped (' +
                            data.skipped.map(function(x) { return x.username + ': ' + x.reason; }).join('; ') + ')';
                    }
                    gwToast(said + '.', data.skipped && data.skipped.length ? 'info' : 'ok');
                    bulkAction.value = ''; bulkAmount.querySelector('input').value = '';
                    return load(kind);
                })
                .catch(function(err) { gwToast('Nothing was changed — ' + err.message, 'error'); })
                .then(paintBulk);
        });
    });

    show(current());
    followResults();
    paintBulk();
    return { load: load, kind: current };
})();

/* ── Owner picker (data-owner-picker) ──
   Who a service account is assigned to. The admin types part of a
   username, display name or department; GET /admin/api/owner-search
   answers with the people that match (never a service account) and one
   is picked from the menu, so an owner is always an existing user. The
   chosen ones are chips; the hidden owner_usernames input carries them.
   In a table row (a form with data-action="owner") every change is
   saved at once; in the create form they go with the form. One menu
   for the page, fixed to the box being typed in (the tables clip
   anything positioned inside them). Delegated, so rows loaded later
   work too. */
var gwOwnerPicker = (function() {
    var menu = document.createElement('ul');
    menu.id = 'opMenu'; menu.setAttribute('role', 'listbox'); menu.hidden = true;
    document.body.appendChild(menu);
    var active = null, items = [], cursor = -1, timer = null, seq = 0;

    function names(op) { return op.querySelector('input[type=hidden]').value.split(',').filter(Boolean); }
    function paint(op, list) {
        var chips = op.querySelector('.op-chips');
        chips.textContent = '';
        list.forEach(function(name) {
            var chip = document.createElement('span');
            chip.className = 'op-chip'; chip.dataset.name = name; chip.textContent = name;
            var x = document.createElement('button');
            x.type = 'button'; x.className = 'op-x'; x.textContent = '×'; x.setAttribute('aria-label', 'Remove ' + name);
            chip.appendChild(x); chips.appendChild(chip);
        });
        op.querySelector('input[type=hidden]').value = list.join(',');
    }
    function changed(op) {
        var form = op.closest('form');
        if (form && form.dataset.action === 'owner') form.requestSubmit();
    }
    function add(op, name) {
        var list = names(op);
        if (list.indexOf(name) < 0) { list.push(name); paint(op, list); changed(op); }
        var input = op.querySelector('.op-input');
        input.value = ''; close(); input.focus();
    }
    function remove(op, name) {
        paint(op, names(op).filter(function(n) { return n !== name; }));
        changed(op);
    }

    function close() {
        menu.hidden = true; items = []; cursor = -1;
        if (active) active.querySelector('.op-input').setAttribute('aria-expanded', 'false');
    }
    function place() {
        if (!active || menu.hidden) return;
        var r = active.getBoundingClientRect();
        menu.style.left = r.left + 'px';
        menu.style.top = (r.bottom + 4) + 'px';
        menu.style.minWidth = Math.max(r.width, 300) + 'px';
    }
    function mark(text, q) {
        var frag = document.createDocumentFragment(), at = q ? text.toLowerCase().indexOf(q.toLowerCase()) : -1;
        if (at < 0) { frag.appendChild(document.createTextNode(text)); return frag; }
        frag.appendChild(document.createTextNode(text.slice(0, at)));
        var m = document.createElement('mark'); m.textContent = text.slice(at, at + q.length); frag.appendChild(m);
        frag.appendChild(document.createTextNode(text.slice(at + q.length)));
        return frag;
    }
    function show(users, q) {
        menu.textContent = '';
        items = users;
        if (!users.length) {
            var none = document.createElement('li');
            none.className = 'op-none'; none.textContent = 'No user matches "' + q + '".';
            menu.appendChild(none);
        }
        users.forEach(function(u, i) {
            var li = document.createElement('li');
            li.setAttribute('role', 'option'); li.dataset.index = i;
            var who = document.createElement('span'); who.className = 'op-user'; who.appendChild(mark(u.username, q));
            var meta = document.createElement('span'); meta.className = 'op-meta';
            meta.appendChild(mark([u.display_name, u.org_code].filter(Boolean).join(' · ') + (u.disabled ? ' · disabled' : ''), q));
            li.appendChild(who); li.appendChild(meta); menu.appendChild(li);
        });
        cursor = users.length ? 0 : -1;
        highlight();
        menu.hidden = false;
        active.querySelector('.op-input').setAttribute('aria-expanded', 'true');
        place();
    }
    function highlight() {
        Array.prototype.forEach.call(menu.querySelectorAll('li[role=option]'), function(li, i) {
            li.setAttribute('aria-selected', i === cursor ? 'true' : 'false');
            if (i === cursor) li.scrollIntoView({ block: 'nearest' });
        });
    }
    function search(op) {
        var q = op.querySelector('.op-input').value.trim(), mine = ++seq;
        if (!q) return close();
        fetch('/admin/api/owner-search?q=' + encodeURIComponent(q), { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
            .then(function(r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
            .then(function(data) {
                if (mine !== seq || active !== op) return;  // an older answer, or the box was left
                var have = names(op);
                show(data.users.filter(function(u) { return have.indexOf(u.username) < 0; }), q);
            })
            .catch(function() { if (mine === seq) close(); });
    }

    document.addEventListener('input', function(e) {
        if (!e.target.classList || !e.target.classList.contains('op-input')) return;
        active = e.target.closest('[data-owner-picker]');
        clearTimeout(timer);
        timer = setTimeout(function() { search(active); }, 150);
    });
    document.addEventListener('keydown', function(e) {
        if (!e.target.classList || !e.target.classList.contains('op-input')) return;
        var op = e.target.closest('[data-owner-picker]');
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            if (menu.hidden || !items.length) return;
            e.preventDefault();
            cursor = (cursor + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length;
            highlight();
        } else if (e.key === 'Enter') {
            // Only a match from the list becomes an owner. With nothing
            // typed, Enter is the form's (the create form submits).
            if (!e.target.value.trim()) return;
            e.preventDefault();
            if (!menu.hidden && cursor >= 0) add(op, items[cursor].username);
        } else if (e.key === 'Escape') {
            if (!menu.hidden) { e.preventDefault(); e.stopPropagation(); close(); }
        } else if (e.key === 'Backspace' && !e.target.value) {
            var list = names(op);
            if (list.length) remove(op, list[list.length - 1]);
        }
    });
    // mousedown, not click: it comes before the box loses focus.
    menu.addEventListener('mousedown', function(e) {
        e.preventDefault();
        var li = e.target.closest('li[role=option]');
        if (li && active) add(active, items[+li.dataset.index].username);
    });
    document.addEventListener('click', function(e) {
        var x = e.target.closest && e.target.closest('.op-x');
        if (x) return remove(x.closest('[data-owner-picker]'), x.parentNode.dataset.name);
        var op = e.target.closest && e.target.closest('[data-owner-picker]');
        if (op && e.target === op) op.querySelector('.op-input').focus();
    });
    document.addEventListener('focusout', function(e) {
        if (e.target.classList && e.target.classList.contains('op-input')) close();
    });
    window.addEventListener('scroll', place, true);
    window.addEventListener('resize', place);

    return {
        // The server's answer is what the row shows from now on.
        saved: function(form, owners) {
            var op = form.querySelector('[data-owner-picker]');
            op.dataset.saved = owners.join(','); paint(op, owners);
            op.querySelector('.op-input').placeholder = owners.length ? 'Add a person…' : 'Assign a person…';
        },
        revert: function(form) {
            var op = form.querySelector('[data-owner-picker]');
            paint(op, op.dataset.saved.split(',').filter(Boolean));
        },
        clear: function(form) { paint(form.querySelector('[data-owner-picker]'), []); }
    };
})();

/* ── Create a service account, in place: errors as a toast, the new row in the table ── */
(function() {
    var form = document.getElementById('create-service-form');
    if (!form) return;
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        var box = form.querySelector('.op-input');
        if (box.value.trim()) {
            gwToast('Pick "' + box.value.trim() + '" from the list of matching users, or clear the Owners box.', 'error');
            return box.focus();
        }
        var btn = form.querySelector('button[type="submit"]');
        btn.disabled = true;
        gwPost(form.action, new URLSearchParams(new FormData(form)))
            .then(function(data) {
                gwToast('Service account ' + data.username + ' created' + (data.owners.length ? ', assigned to ' + data.owners.join(', ') : '') + '.', 'ok');
                form.reset(); gwOwnerPicker.clear(form);
                var tab = document.getElementById('umTabApps');
                if (tab) tab.click();
                return um.load('apps');
            })
            .catch(function(err) { gwToast(err.message, 'error'); })
            .then(function() { btn.disabled = false; });
    });
})();

/* ── Account drawer ──
   A name in the Users / Service accounts tables or a leaderboard opens
   GET /admin/users/{id}/detail in a side panel. Esc, the × or a click
   beside it closes it and gives focus back to the name. */
(function() {
    var drawer = document.getElementById('udDrawer'), backdrop = document.getElementById('udBackdrop');
    var opener = null, seq = 0;
    // Overlays live directly under <body>: base.html gives every child of
    // <body> its own stacking context, which would put the page's
    // content (drawer included) under the fixed navbar. The key window
    // goes too, so it opens above the drawer.
    [backdrop, drawer, document.getElementById('keyModal')].forEach(function(el) { document.body.appendChild(el); });
    function close() {
        if (!drawer.classList.contains('is-open')) return;
        drawer.classList.remove('is-open');
        backdrop.classList.add('hidden');
        drawer.setAttribute('aria-hidden', 'true');
        if (opener) opener.focus();
    }
    function open(id, from, quiet) {
        if (!quiet) opener = from;
        var mine = ++seq;
        // quiet: the account already shown, read again after a change.
        if (!quiet) drawer.innerHTML = '<div class="p-6 text-sm text-t4">Loading…</div>';
        drawer.classList.add('is-open');
        drawer.setAttribute('aria-hidden', 'false');
        backdrop.classList.remove('hidden');
        fetch('/admin/users/' + encodeURIComponent(id) + '/detail', { headers: { 'Accept': 'text/html' } })
            .then(function(r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); })
            .then(function(html) {
                if (mine !== seq) return;  // a slower answer for an account closed since
                // Read again in place: the same scroll position, and the field the admin is in.
                var at = drawer.scrollTop, held = drawer.contains(document.activeElement) ? document.activeElement.id : '';
                drawer.innerHTML = html;
                if (quiet) {
                    drawer.scrollTop = at;
                    if (held && document.getElementById(held)) document.getElementById(held).focus({ preventScroll: true });
                    return;
                }
                var btn = drawer.querySelector('[data-ud-close]');
                if (btn) btn.focus();
            })
            .catch(function(err) {
                if (mine !== seq) return;
                drawer.innerHTML = '<div class="p-6 text-sm text-ar">Could not load this account (' + err.message + ').</div>';
            });
    }
    document.addEventListener('click', function(e) {
        var t = e.target.closest && e.target.closest('[data-um-detail]');
        if (t) { e.preventDefault(); return open(t.dataset.umDetail, t); }
        if (e.target.closest && e.target.closest('[data-ud-close]')) return close();
        if (e.target === backdrop) close();
    });
    document.addEventListener('keydown', function(e) {
        // The key window opens above the drawer; let it take Esc first.
        if (e.key === 'Escape' && document.getElementById('keyModal').classList.contains('hidden')) close();
    });
    // For the quick search and the actions below.
    window.gwOpenAccount = open;
    window.gwCloseAccount = close;
})();

/* ── Per-account actions, in place ──
   The account drawer's forms carry data-action. One delegated handler
   confirms when the action needs it, POSTs with Accept: application/json
   and repaints what changed in the drawer: the toggle button, the
   disabled badge, the input that was saved. The table behind is read
   again, so its row says the same (and a deleted account is gone from
   it). Without JS the forms post and redirect. */
(function() {
    var TOGGLE = {
        azure:   { key: 'can_use_azure',      flag: 'azure',
                   ask: function(n, on) { return n + ': ' + (on ? 'revoke' : 'grant') + ' Azure access?'; },
                   title: ['No Azure access', 'Azure granted'] },
        bedrock: { key: 'can_use_bedrock',    flag: 'bedrock',
                   ask: function(n, on) { return n + ': ' + (on ? 'revoke' : 'grant') + ' AWS Bedrock access?'; },
                   title: ['No AWS Bedrock access', 'AWS Bedrock granted'] },
        waive:   { key: 'concurrency_waived',
                   ask: function(n, on) { return n + ': ' + (on ? 'apply the concurrency limit again' : 'waive the concurrency limit') + '?'; },
                   title: ['Concurrency limit applies — click to waive', 'Concurrency limit waived — click to apply it'] },
        overflow: { key: 'can_overflow_cloud',
                   ask: function(n, on) { return n + ': ' + (on ? 'keep this account on-prem (no cloud overflow)? It is moved back at once.' : 'allow cloud overflow while on-prem is congested?'); },
                   title: ['Always on-prem — click to allow cloud overflow', 'May be served by the cloud while on-prem is congested — click to keep this account on-prem'] }
    };

    function flash(el, ok) {
        if (!el) return;
        var cls = ok ? 'um-flash-ok' : 'um-flash-err';
        el.classList.add(cls);
        setTimeout(function() { el.classList.remove(cls); }, 1200);
    }

    // What a form belongs to: the drawer of its account.
    function host(form) { return form.closest('[data-ud-user]') || form.closest('tr'); }

    function paintToggle(form, action, on) {
        var t = TOGGLE[action], btn = form.querySelector('button');
        form.dataset.granted = on ? 'true' : 'false';
        btn.classList.toggle('is-on', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        btn.title = t.title[on ? 1 : 0];
        // A switch that sends its value (never a flip): the next click asks for the other one.
        var value = form.querySelector('input[name="enabled"]');
        if (value) value.value = on ? 'off' : 'on';
        var row = host(form);
        if (t.flag) {
            row.dataset[t.flag] = on ? 'true' : 'false';
            // The Cloud $ field applies only to accounts that can reach the cloud.
            var cloud = row.dataset.azure === 'true' || row.dataset.bedrock === 'true';
            row.querySelector('[data-cloud-form]').classList.toggle('hidden', !cloud);
        }
    }

    function paintDisabled(form, off) {
        var btn = form.querySelector('button'), row = host(form);
        form.dataset.granted = off ? 'true' : 'false';
        btn.textContent = off ? 'Enable account' : 'Disable account';
        row.classList.toggle('is-disabled', off);
        row.querySelector('.um-disabled-badge').classList.toggle('hidden', !off);
    }

    function confirmFor(form, action) {
        var name = host(form).dataset.username, on = form.dataset.granted === 'true';
        if (TOGGLE[action]) return gwConfirm(TOGGLE[action].ask(name, on), { okLabel: 'Yes' });
        if (action === 'disable') {
            return gwConfirm(on ? 'Enable ' + name + '?' : 'Disable ' + name + '? Their API key is refused until re-enabled.',
                             { okLabel: on ? 'Enable' : 'Disable', danger: !on });
        }
        if (action === 'delete') {
            return gwConfirm('Delete ' + name + '? This cannot be undone. Their usage history is kept.',
                             { okLabel: 'Delete', danger: true });
        }
        return Promise.resolve(true);
    }

    function apply(form, action, data) {
        var box = host(form), name = box.dataset.username, kind = box.dataset.umKind || um.kind();
        um.load(kind);   // the row behind the drawer
        if (TOGGLE[action]) {
            paintToggle(form, action, !!data[TOGGLE[action].key]);
            return;
        }
        if (action === 'disable') return paintDisabled(form, !!data.is_disabled);
        if (action === 'delete') {
            gwToast(name + ' deleted.', 'ok');
            return window.gwCloseAccount();
        }
        if (action === 'owner') {
            gwOwnerPicker.saved(form, data.owners || []);
            gwToast(name + ': ' + (data.owners && data.owners.length ? 'assigned to ' + data.owners.join(', ') : 'no owner now') + '.', 'ok');
            return flash(form.querySelector('.op'), true);
        }
        var input = form.querySelector('input:not([type=hidden])');
        if (action === 'limit') {
            input.value = data.daily_limit_usd;
            gwToast(name + ': daily limit $' + data.daily_limit_usd + '.', 'ok');
        }
        if (action === 'cloud-limit') {
            input.value = data.cloud_daily_limit_usd == null ? '' : data.cloud_daily_limit_usd;
            gwToast(name + ': ' + (data.cloud_daily_limit_usd == null ? 'cloud cap follows the default.' : 'cloud cap $' + data.cloud_daily_limit_usd + '.'), 'ok');
        }
        if (action === 'department') {
            // As the people in it have it spelled.
            input.value = data.org_code || '';
            var outside = data.outside || [];
            gwToast(name + ': ' + (data.org_code ? 'department ' + data.org_code + '.' : 'no department: owners are not checked.')
                    + (outside.length ? ' Not in it: ' + outside.join(', ') + '. They see nothing of this account now.' : ''),
                    outside.length ? 'error' : 'ok');
        }
        if (action === 'description') {
            // As the server keeps it: one line, whitespace collapsed.
            input.value = data.description || '';
            gwToast(name + ': ' + (data.description ? 'description saved.' : 'description cleared.'), 'ok');
        }
        input.dataset.saved = input.value;
        flash(input, true);
        // "Today … of $X" above is the limit just changed: read the drawer again.
        // Not while the admin is in another of its fields: that would take the typing away.
        setTimeout(function() {
            var at = document.activeElement;
            var busy = at !== input && box.contains(at) && /^(INPUT|TEXTAREA)$/.test(at.tagName);
            var dirty = Array.prototype.some.call(box.querySelectorAll('[data-autosave]'), function(i) { return i.value !== (i.dataset.saved || ''); });
            if (document.body.contains(box) && !busy && !dirty) window.gwOpenAccount(box.dataset.udUser, null, true);
        }, 700);
    }

    /* Amounts save themselves: Enter (the form's own implicit submit) or
       leaving a changed field; Esc puts back what is saved. Nothing is
       posted when the value is what is already saved. */
    document.addEventListener('change', function(e) {
        var input = e.target;
        if (!input.matches || !input.matches('[data-autosave]')) return;
        if (input.form && input.value !== input.dataset.saved) input.form.requestSubmit();
    });
    document.addEventListener('keydown', function(e) {
        var input = e.target;
        if (e.key !== 'Escape' || !input.matches || !input.matches('[data-autosave]')) return;
        input.value = input.dataset.saved || '';
        input.blur();
    });

    document.addEventListener('submit', function(e) {
        var form = e.target, action = form.dataset && form.dataset.action;
        if (!action) return;
        e.preventDefault();
        var amount = form.querySelector('input[data-autosave]');
        if (amount && (form.dataset.busy || amount.value === amount.dataset.saved)) return;
        confirmFor(form, action).then(function(ok) {
            if (!ok) return;
            // Serialize before disabling anything: disabled controls are
            // left out of FormData.
            var body = new URLSearchParams(new FormData(form));
            var btn = form.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            form.dataset.busy = '1';
            gwPost(form.action, body)
                .then(function(data) { apply(form, action, data); })
                .catch(function(err) {
                    if (action === 'owner') gwOwnerPicker.revert(form);  // show what is really saved
                    if (amount) amount.value = amount.dataset.saved || '';  // show what is really saved
                    flash(form.querySelector(action === 'owner' ? '.op' : 'input:not([type=hidden])'), false);
                    gwToast(host(form).dataset.username + ': ' + err.message, 'error');
                })
                .then(function() { if (btn) btn.disabled = false; delete form.dataset.busy; });
        });
    });
})();
