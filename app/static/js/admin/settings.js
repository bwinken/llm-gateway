/* The cards' forms: limits, IP allowlist, model changes, client rules and
   mail, Guardrails, auto mode review, weekly reports.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

/* ── Settings forms that confirm first (data-confirm) ──
   A confirmed form is sent with form.submit(), which does not fire
   another submit event. */
(function() {
    var ASK = {
        'concurrency': function(f) {
            return f.mode.value === 'enforce'
                ? { text: 'Enforce the concurrency limit? Accounts over ' + f.limit.value + ' local or ' + f.cloud_limit.value + ' cloud in-flight requests will get 429 responses.', okLabel: 'Enforce', danger: true }
                : null;
        },
        'default-limit': function(f) {
            return { text: 'Set the default daily limit to $' + f.new_default.value + '? Every account below this floor (except $0 accounts) is raised to it.', okLabel: 'Apply' };
        }
    };
    document.addEventListener('submit', function(e) {
        var form = e.target, ask = form.dataset && ASK[form.dataset.confirm];
        if (!ask) return;
        var q = ask(form);
        if (!q) return;
        e.preventDefault();
        gwConfirm(q.text, q).then(function(ok) { if (ok) { saveAdminScroll(); form.submit(); } });
    });
})();

/* ── Cloud Budget Fallback: saved on change ── */
(function() {
    var fbForm = document.getElementById('cloud-budget-fallback-form');
    if (!fbForm) return;
    var box = fbForm.querySelector('input[name="enabled"]');
    var state = document.getElementById('cloud-budget-fallback-state');
    function paintFallback(on) {
        box.checked = on;
        state.textContent = on ? 'Enabled — falls back to on-prem'
                               : 'Disabled — 429 when cloud budget is spent';
        state.style.color = on ? 'rgb(var(--gw-av))' : '';
    }
    box.addEventListener('change', function() {
        var wanted = box.checked;
        // Post the wanted state itself instead of serializing the form:
        // the box is disabled while the save is in flight, and a
        // disabled control is left out of FormData, which the endpoint
        // would read as "unchecked".
        var body = new URLSearchParams({ enabled: wanted ? 'on' : 'off' });
        box.disabled = true;
        gwPost(fbForm.action, body)
            .then(function(data) { paintFallback(!!data.cloud_budget_fallback); })
            .catch(function(err) {
                paintFallback(!wanted);
                gwToast('Save failed — ' + err.message, 'error');
            })
            .then(function() { box.disabled = false; });
    });
    fbForm.addEventListener('submit', function(e) { e.preventDefault(); });
})();

/* ── IP Allowlist: every form posts as JSON (errors become a toast instead
   of a JSON page), then the page reloads to show the new list. ── */
(function() {
    var card = document.getElementById('ip-allowlist');
    if (!card) return;
    card.addEventListener('submit', function(e) {
        var form = e.target, kind = form.dataset.ipForm;
        if (!kind) return;
        e.preventDefault();
        var ask = null;
        if (kind === 'settings' && form.mode.value === 'enforce') {
            ask = { text: 'Enforce the IP allowlist? API requests from addresses without an active rule will get 403.', okLabel: 'Enforce', danger: true };
        } else if (kind === 'end') {
            ask = { text: 'End access for ' + form.dataset.cidr + ' now?', okLabel: 'End', danger: true };
        }
        (ask ? gwConfirm(ask.text, ask) : Promise.resolve(true)).then(function(ok) {
            if (!ok) return;
            var btn = form.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            gwPost(form.action, new FormData(form))
                .then(function() { saveAdminScroll(); window.location.reload(); })
                .catch(function(err) {
                    gwToast('IP allowlist — ' + err.message, 'error');
                    if (btn) btn.disabled = false;
                });
        });
    });
})();

/* ── Model changes: model rows are added and removed in place; forms post
   as JSON, then the page reloads. ── */
(function() {
    var card = document.getElementById('model-changes');
    if (!card) return;
    function addRow(rows) {
        var row = document.getElementById('mc-row-template').content.firstElementChild.cloneNode(true);
        rows.appendChild(row);
        return row;
    }
    card.addEventListener('click', function(e) {
        var add = e.target.closest ? e.target.closest('[data-mc-add]') : null;
        if (add) {
            addRow(add.closest('form').querySelector('[data-mc-rows]')).querySelector('input').focus();
            return;
        }
        var remove = e.target.closest ? e.target.closest('[data-mc-remove]') : null;
        if (remove) {
            var rows = remove.closest('[data-mc-rows]');
            remove.closest('[data-mc-row]').remove();
            if (!rows.querySelector('[data-mc-row]')) addRow(rows);     // always one line to fill in
        }
    });
    card.addEventListener('submit', function(e) {
        var form = e.target, kind = form.dataset.mcForm, ref = form.dataset.ref;
        if (!kind) return;
        e.preventDefault();
        var data = new FormData(form), ask = null;
        if (kind === 'mail') {
            var again = form.querySelector('input[name="again"]').checked;
            data.set('only_unmailed', again ? 'off' : 'on');      // explicit: an unchecked box is absent from FormData
            data.delete('again');
            ask = { text: 'Mail ' + ref + ' to ' + (again ? 'every account it is for, again' : 'every account it is for that was not mailed yet') + '? Accounts that said they switched are left out.', okLabel: 'Send' };
        } else if (kind === 'mail-to') {
            ask = { text: 'Mail ' + ref + ' to ' + form.to.value.trim() + '?', okLabel: 'Send' };
        } else if (kind === 'shown' && form.enabled.value === 'off') {
            ask = { text: 'Stop showing ' + ref + '? It leaves every dashboard, its script and the API at once, and nobody else is mailed about it. You can show it again later.', okLabel: 'Stop showing', danger: true };
        } else if (kind === 'create') {
            // Explicit on|off: an unchecked box is absent from FormData.
            data.set('shown', form.querySelector('input[name="shown"]').checked ? 'on' : 'off');
        }
        (ask ? gwConfirm(ask.text, ask) : Promise.resolve(true)).then(function(ok) {
            if (!ok) return;
            var btn = form.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            gwPost(form.action, data)
                .then(function(reply) {
                    if (kind !== 'mail' && kind !== 'mail-to') { saveAdminScroll(); window.location.reload(); return; }
                    var skipped = (reply.skipped || []).length ? ' Left out (said they switched): ' + reply.skipped.join(', ') + '.' : '';
                    gwToast(reply.queued
                        ? reply.queued + ' account' + (reply.queued === 1 ? '' : 's') + ' queued: ' + reply.batch + ' mails every ' + reply.interval_minutes + ' min.' + skipped
                        : 'Nobody to mail.' + (skipped || ' Everyone was mailed already or said they switched.'), reply.queued ? 'ok' : 'info');
                    if (reply.queued) { saveAdminScroll(); setTimeout(function() { window.location.reload(); }, 1500); }
                    else if (btn) btn.disabled = false;
                })
                .catch(function(err) {
                    gwToast('Model change — ' + err.message, 'error');
                    if (btn) btn.disabled = false;
                });
        });
    });
})();

/* ── Client rules: forms post as JSON, then the page reloads; the test
   mail button posts the form as it stands (saved or not). ── */
(function() {
    var card = document.getElementById('client-rules');
    if (!card) return;
    // Checkboxes travel as explicit on|off: an unchecked box is absent from FormData.
    function formData(form) {
        var data = new FormData(form);
        ['enabled'].forEach(function(name) {
            var box = form.querySelector('input[type="checkbox"][name="' + name + '"]');
            if (box) data.set(name, box.checked ? 'on' : 'off');
        });
        return data;
    }
    card.addEventListener('submit', function(e) {
        var form = e.target, kind = form.dataset.crForm, rule = form.dataset.rule;
        if (!kind) return;
        e.preventDefault();
        // A rule whose fix is a setting is not turned on without one (the server refuses it too).
        if (kind === 'save' && form.hasAttribute('data-needs-patch') && form.querySelector('input[name="enabled"]').checked) {
            var box = form.querySelector('textarea[name="patch"]');
            if (!box.value.trim()) {
                gwToast(rule + ' tells people to change a setting: fill in the Everyone box of its settings patch before turning it on.', 'error');
                box.classList.add('um-flash-err');
                setTimeout(function() { box.classList.remove('um-flash-err'); }, 1800);
                box.focus();
                return;
            }
        }
        var ask = null;
        if (kind === 'monthly' && form.dataset.on === 'off') {
            ask = { text: 'Turn the monthly reminder on? From now on, on the 1st of every month, everyone who still has something open gets one mail about all of it. Nothing is sent today unless today is the 1st.', okLabel: 'Turn on' };
        } else if (kind === 'reset') {
            ask = { text: 'Reset ' + rule + ' to its built-in defaults? Your wording, patch and mail settings for it are dropped; its list of accounts is kept.', okLabel: 'Reset', danger: true };
        } else if (kind === 'mail-all') {
            ask = { text: 'Mail ' + form.dataset.count + ' account(s) with something open under any rule? Each gets one mail covering everything it has open.', okLabel: 'Send' };
        } else if (kind === 'mail') {
            ask = { text: 'Mail ' + form.dataset.count + ' account(s) with a ' + rule + ' violation? Each gets one mail covering everything it has open, not only ' + rule + '.', okLabel: 'Send' };
        } else if (kind === 'save' && form.querySelector('select[name="action"]').value === 'remind'
                   && form.querySelector('input[name="enabled"]').checked) {
            ask = { text: 'Remind in the terminal? The first violating request of each account each day will fail once with this message.', okLabel: 'Save' };
        }
        (ask ? gwConfirm(ask.text, ask) : Promise.resolve(true)).then(function(ok) {
            if (!ok) return;
            var btn = form.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            gwPost(form.getAttribute('action'), formData(form))
                .then(function(r) {
                    if (kind === 'mail' || kind === 'mail-all') gwToast(r.queued > r.batch
                        ? 'Queued ' + r.queued + ' accounts. ' + r.batch + ' go out now, the rest ' + r.batch + ' every ' + r.interval_minutes + ' min.'
                        : 'Sending to ' + r.queued + ' account(s) now.', 'ok');
                    saveAdminScroll();
                    setTimeout(function() { window.location.reload(); }, kind === 'mail' || kind === 'mail-all' ? 1500 : 0);
                })
                .catch(function(err) {
                    gwToast('Client rules — ' + err.message, 'error');
                    if (btn) btn.disabled = false;
                });
        });
    });
    card.addEventListener('click', function(e) {
        var btn = e.target.closest('[data-cr-test]');
        if (!btn) return;
        var form = btn.closest('form'), out = form.querySelector('[data-cr-test-result]');
        btn.disabled = true;
        out.className = 'text-xs font-mono text-t4';
        out.textContent = 'Sending…';
        // A rule's own button posts its form as it stands; the combined one names its URL.
        gwPost(btn.getAttribute('data-cr-test') || form.getAttribute('action') + '/mail-test', formData(form))
            .then(function(r) {
                out.className = 'text-xs font-mono ' + (r.ok ? 'text-ag' : 'text-ar');
                out.textContent = r.ok ? 'Sent to ' + r.to + (r.rules ? ' (' + r.rules.join(', ') + ')' : '') : 'Failed — ' + r.detail;
            })
            .catch(function(err) {
                out.className = 'text-xs font-mono text-ar';
                out.textContent = 'Failed — ' + err.message;
            })
            .then(function() { btn.disabled = false; });
    });
})();

/* ── Client rules: the mail log. The first page is rendered by the
   server; filter, search and paging fetch the JSON and rebuild the rows
   with textContent (addresses and error text are never parsed as HTML). ── */
(function() {
    var box = document.getElementById('client-mail-log');
    if (!box) return;
    var rows = document.getElementById('mail-log-rows'), count = document.getElementById('mail-log-count');
    var q = document.getElementById('mail-log-q'), status = document.getElementById('mail-log-status');
    var prev = document.getElementById('mail-log-prev'), next = document.getElementById('mail-log-next');
    var page = 1, pages = JSON.parse(document.getElementById('adminPageData').textContent).mailPages, seq = 0;
    function cell(cls, text) {
        var td = document.createElement('td');
        td.className = cls;
        if (text != null) td.textContent = text;
        return td;
    }
    function span(cls, text) {
        var el = document.createElement('span');
        el.className = cls;
        el.textContent = text;
        return el;
    }
    function paint(data) {
        page = data.page; pages = data.pages;
        rows.textContent = '';
        data.rows.forEach(function(m) {
            var tr = document.createElement('tr');
            tr.appendChild(cell('font-mono text-xs text-t3 whitespace-nowrap', m.at));
            var who = cell('text-sm');
            if (m.username) {
                var a = document.createElement('a');
                a.href = '?q=' + encodeURIComponent(m.username) + '#users';
                a.className = 'font-mono text-t1 hover:underline';
                a.textContent = m.username;
                who.appendChild(a);
            } else who.appendChild(span('text-t4', '—'));
            tr.appendChild(who);
            tr.appendChild(cell('font-mono text-xs text-t2', m.address));
            tr.appendChild(cell('font-mono text-xs text-t3', m.rules.join(', ') || '—'));
            var why = cell('text-xs text-t3 whitespace-nowrap', m.kind);
            if (m.actor) { why.appendChild(document.createTextNode(' ')); why.appendChild(span('text-t4', 'by ' + m.actor)); }
            tr.appendChild(why);
            var st = cell('text-xs');
            st.title = m.subject;
            st.appendChild(span(m.ok ? 'text-ag' : 'text-ar', m.ok ? 'sent' : 'failed'));
            if (!m.ok && m.error) { st.appendChild(document.createTextNode(' ')); st.appendChild(span('text-t3', '· ' + m.error)); }
            tr.appendChild(st);
            rows.appendChild(tr);
        });
        if (!data.rows.length) {
            var empty = document.createElement('tr'), td = cell('text-xs text-t4', 'No mail matches.');
            td.colSpan = 6;
            empty.appendChild(td);
            rows.appendChild(empty);
        }
        count.textContent = data.total + (data.total === 1 ? ' mail' : ' mails') + (pages > 1 ? ' · page ' + page + ' of ' + pages : '');
        prev.disabled = page <= 1;
        next.disabled = page >= pages;
    }
    function load(toPage) {
        var mine = ++seq;
        var url = '/admin/client-rules/mail-log?page=' + toPage + '&status=' + encodeURIComponent(status.value)
            + '&q=' + encodeURIComponent(q.value.trim());
        fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
            .then(function(resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            })
            .then(function(data) { if (mine === seq) paint(data); })   // a slower, older answer never overwrites a newer one
            .catch(function(err) { gwToast('Mail log — ' + err.message, 'error'); });
    }
    var typing = null;
    q.addEventListener('input', function() {
        clearTimeout(typing);
        typing = setTimeout(function() { load(1); }, 250);
    });
    status.addEventListener('change', function() { load(1); });
    prev.addEventListener('click', function() { if (page > 1) load(page - 1); });
    next.addEventListener('click', function() { if (page < pages) load(page + 1); });
})();

/* ── Guardrails: the category editor, what each scope's settings mean now, Test ── */
(function() {
    var form = document.getElementById('guardrails-form');
    if (!form) return;
    var titles = {dlp: 'DLP', conduct: 'Conduct'};
    function paintRules() {
        form.querySelectorAll('select.guardrails-rule').forEach(function(sel) { sel.dataset.guardrailsRule = sel.value; });
    }
    // The cell of a group in a scope: its mode and failure handling.
    function cell(group, scope) {
        var box = form.querySelector('[data-guardrails-group="' + group + '"] [data-guardrails-cell="' + scope + '"]');
        return {
            box: box,
            mode: box.querySelector('[data-guardrails-mode]').value,
            failure: box.querySelector('[data-guardrails-failure]'),
            note: box.querySelector('[data-guardrails-note]')
        };
    }
    function paintScopes() {
        form.querySelectorAll('[data-guardrails-scope]').forEach(function(shared) {
            var scope = shared.dataset.guardrailsScope;
            var cells = Object.keys(titles).map(function(group) { var c = cell(group, scope); c.group = group; return c; });
            var blocking = cells.filter(function(c) { return c.mode === 'block'; });
            var on = cells.filter(function(c) { return c.mode !== 'off'; });
            cells.forEach(function(c) {
                var other = cells.filter(function(o) { return o !== c; })[0];
                var text = '', warn = false;
                // Only Block can refuse: under the other modes failure handling decides nothing.
                c.failure.classList.toggle('opacity-50', c.mode !== 'block');
                if (c.mode === 'off') {
                    text = 'Off: ' + titles[c.group] + ' asks the judge nothing here.';
                } else if (c.mode === 'monitor') {
                    text = 'Monitor: ' + titles[c.group] + ' refuses nothing here. A category set to block is recorded as a flag.';
                    if (other.mode === 'block') text += ' The request still waits for the judge: ' + titles[other.group] + ' blocks here, and one call serves both.';
                } else {
                    text = 'Block: the request waits for the judge and is refused when ' + titles[c.group] + '\'s policy is broken. ';
                    if (c.failure.value === 'closed') {
                        text += 'Fails closed: while the judge does not answer, this traffic is refused with a 503.';
                        warn = true;
                    } else {
                        text += 'Fails open: while the judge does not answer, ' + titles[c.group] + ' lets this traffic through unjudged.';
                        if (other.mode === 'block' && other.failure.value === 'closed') text += ' ' + titles[other.group] + ' fails closed here, so it is refused all the same.';
                    }
                }
                c.note.textContent = text;
                c.note.className = 'text-[11px] mt-1 ' + (warn ? 'text-aa' : 'text-t4');
            });
            var stream = shared.querySelector('[data-guardrails-stream]');
            var every = shared.querySelector('[data-guardrails-every]');
            var images = shared.querySelector('input[value="images"]');
            var note = shared.querySelector('[data-guardrails-scope-note]');
            var names = on.map(function(c) { return titles[c.group] + ' (' + c.mode + ')'; }).join(' + ');
            var text = on.length ? 'Judged here: ' + names + (on.length > 1 ? ', in one call.' : '.') : 'Off: no group is on here, nothing is judged.';
            if (stream) {
                stream.classList.toggle('opacity-50', !blocking.length);
                every.classList.toggle('opacity-50', !blocking.length || stream.value !== 'live');
                if (blocking.length) {
                    text += stream.value === 'hold'
                        ? ' Streams are held: the client sees nothing until the whole answer is judged.'
                        : stream.value === 'live'
                        ? ' Streams are judged as they come, every ' + (every.value || '?') + ' chunks, and cut at the first verdict that blocks; what was sent before stays sent.'
                        : ' Streams are judged at their end: a streamed answer is never refused, only flagged.';
                } else if (on.length) {
                    text += ' No group blocks here: a stream is delivered, then judged.';
                }
            }
            if (on.length && images && images.checked && !form.querySelector('[data-guardrails-vision]').checked) {
                text += ' Images are ticked, but the judge is not marked as reading images: they pass unjudged.';
            }
            note.textContent = text;
        });
    }
    form.addEventListener('change', function(e) {
        if (e.target.matches('select.guardrails-rule')) paintRules();
        if (e.target.closest('[data-guardrails-scope], [data-guardrails-cell]') || e.target.matches('[data-guardrails-vision]')) paintScopes();
    });
    form.addEventListener('click', function(e) {
        var remove = e.target.closest('[data-guardrails-remove]');
        if (remove) remove.closest('[data-guardrails-cat]').remove();
        var add = e.target.closest('[data-guardrails-add]');
        if (add) {
            // Each group has its own table and its own empty row: the row says which group it is.
            var group = add.closest('[data-guardrails-group]');
            var rows = group.querySelector('[data-guardrails-categories]');
            rows.appendChild(group.querySelector('[data-guardrails-category-template]').content.cloneNode(true));
            paintRules();
            var added = rows.querySelector('[data-guardrails-cat]:last-child input[name="cat_name"]');
            if (added) added.focus();
        }
    });
    paintRules();
    paintScopes();

    // Saved in place: a refused value is a toast and the form keeps what was typed
    // (a plain POST would answer with the error alone and lose every edit).
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        var save = form.querySelector('button[type="submit"]');
        save.disabled = true;
        var values = new FormData(form);
        // The sample is for Test only: an image is not uploaded to save the settings.
        ['test_scope', 'test_text', 'test_image'].forEach(function(name) { values.delete(name); });
        gwPost(form.action, values)
            .then(function() { saveAdminScroll(); location.reload(); })
            .catch(function(err) { save.disabled = false; gwToast(err.message, 'error'); });
    });

    var btn = document.getElementById('guardrails-test');
    var out = document.getElementById('guardrails-test-result');
    btn.addEventListener('click', function() {
        btn.disabled = true;
        // Classes, not style.color: Tailwind runs with important: true.
        out.className = 'text-xs font-mono mt-2 text-t4';
        out.textContent = 'Asking the judge…';
        gwPost('/admin/guardrails/test', new FormData(form))
            .then(function(r) {
                var cats = (r.categories || []).join(', ');
                var does = r.failed_closed ? 'refused, 503 (fails closed)'
                    : r.action === 'block' ? 'refused, 400'
                    : r.action === 'flag' ? 'served and flagged' : 'served';
                // What each group decided: "DLP block, Conduct pass".
                var groups = Object.keys(r.groups || {}).map(function(g) { return titles[g] + ' ' + r.groups[g]; }).join(', ');
                out.className = 'text-xs font-mono mt-2 ' + (!r.ok ? 'text-ar' : r.action === 'pass' ? 'text-ag' : 'text-aa');
                out.textContent = (r.ok ? '' : 'No verdict — ') + r.status
                    + (cats ? ' (' + cats + ')' : '')
                    + ' → ' + (r.mode === 'off' ? 'this scope is Off; with both groups in Block it would be: ' : '') + does
                    + (groups && !r.failed_closed ? ' [' + groups + ']' : '')
                    + (r.client_message ? ' · the client is told: “' + r.client_message + '”' : '')
                    + (r.reason ? ' · ' + r.reason : '')
                    + (r.detail ? ' · ' + r.detail : '')
                    + (r.reply ? ' · the reply began: ' + r.reply : '')
                    + (r.images ? ' · ' + r.images + ' image shown to the judge' : '')
                    + ((r.refused_fields || []).length ? ' · the judge\'s server refused ' + r.refused_fields.join(', ') + ': asked without' : '')
                    + ((r.server_said || []).length ? ' · the judge\'s server said: ' + r.server_said.join(' | ') : '')
                    + (r.thought ? ' · the model thought before it answered'
                        + (r.thinking_asked ? '' : ', though thinking is off here: the switch did not reach it (set its server\'s own in Extra request fields, or leave room in Judge max tokens)') : '')
                    + (r.latency_ms != null ? ' · ' + r.latency_ms + ' ms' : '');
            })
            .catch(function(err) {
                out.className = 'text-xs font-mono mt-2 text-ar';
                out.textContent = 'Failed — ' + err.message;
            })
            .then(function() { btn.disabled = false; });
    });
})();

/* ── Auto mode review: saved in place; Test judges with the form's values. ── */
(function() {
    var form = document.getElementById('tool-review-form');
    if (!form) return;
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        var save = form.querySelector('button[type="submit"]');
        save.disabled = true;
        var values = new FormData(form);
        values.delete('test_command');
        gwPost(form.action, values)
            .then(function() { saveAdminScroll(); location.reload(); })
            .catch(function(err) { save.disabled = false; gwToast(err.message, 'error'); });
    });
    var btn = document.getElementById('tool-review-test');
    var out = document.getElementById('tool-review-result');
    function test() {
        btn.disabled = true;
        out.className = 'text-xs mt-2 text-t4';
        out.textContent = 'Asking the model…';
        gwPost('/admin/tool-review/test', new FormData(form))
            .then(function(r) {
                var does = { allow: 'Allow: it runs', ask: 'Ask: the person is asked', deny: 'Deny: it does not run',
                             none: 'No decision: Claude Code goes on as without the hook' }[r.decision];
                out.className = 'text-xs mt-2 ' + (r.decision === 'allow' ? 'text-ag' : r.decision === 'deny' || r.problem ? 'text-ar' : 'text-aa');
                out.textContent = does + (r.problem ? ' (' + r.problem + ')' : '') + (r.reason ? '. ' + r.reason : '')
                    + (r.by === 'model' ? ' · ' + r.latency_ms + ' ms' : ' · decided by the gateway’s rules, without the model');
            })
            .catch(function(err) { out.className = 'text-xs mt-2 text-ar'; out.textContent = 'Failed: ' + err.message; })
            .then(function() { btn.disabled = false; });
    }
    btn.addEventListener('click', test);
    form.test_command.addEventListener('keydown', function(e) { if (e.key === 'Enter') { e.preventDefault(); test(); } });
})();

/* ── Keep the scroll position across the settings forms' round-trips ──
   Settings forms (and app creation) still POST and redirect to /admin;
   everything in the Users tab is in place and never leaves the page. */
var Y_KEY = 'adminScroll';
function saveAdminScroll() {
    try { sessionStorage.setItem(Y_KEY, JSON.stringify({ y: window.scrollY, t: Date.now() })); } catch (e) {}
}
(function() {
    document.addEventListener('submit', function(e) {
        var f = e.target;
        if (f.dataset.action || f.id === 'umSearch' || f.id === 'exportForm') return;
        saveAdminScroll();
    }, true);
    var saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(Y_KEY)); sessionStorage.removeItem(Y_KEY); } catch (e) {}
    // 30 s freshness window: a stale save must not yank the viewport
    // when the admin comes back to this page later.
    if (saved && typeof saved.y === 'number' && Date.now() - saved.t < 30000) window.scrollTo(0, saved.y);
})();

/* ── Weekly reports: save a schedule, send one now ── */
(function() {
    var card = document.getElementById('weekly-reports');
    if (!card) return;
    function body(form) {
        var data = new FormData();
        // An unchecked box is left out of FormData: say on / off outright.
        data.set('enabled', form.querySelector('[name="enabled"]').checked ? 'on' : 'off');
        ['weekday', 'send_time', 'recipients'].forEach(function(name) {
            data.set(name, form.querySelector('[name="' + name + '"]').value);
        });
        return data;
    }
    function paint(form, r) {
        form.querySelector('[name="recipients"]').value = r.recipients.join(', ');
        var status = form.querySelector('[data-report-status]');
        status.textContent = (r.next ? 'Next: ' + r.next : 'Off') + (r.last_detail ? ' · ' + r.last_detail : '');
    }
    card.querySelectorAll('form[data-report]').forEach(function(form) {
        form.addEventListener('submit', function(e) {
            e.preventDefault();
            gwPost(form.action, body(form)).then(function(r) {
                paint(form, r);
                gwToast(form.dataset.title + (r.enabled ? ' saved: next mail ' + r.next + '.' : ' saved: off.'), 'ok');
            }).catch(function(err) { gwToast(err.message, 'error'); });
        });
    });
    card.addEventListener('click', function(e) {
        var btn = e.target.closest('[data-report-send]');
        if (!btn) return;
        var form = btn.closest('form'), to = btn.getAttribute('data-report-send');
        var ask = to === 'recipients'
            ? gwConfirm('Send the ' + form.dataset.title.toLowerCase() + ' about last week to its saved recipients now?', { okLabel: 'Send' })
            : Promise.resolve(true);
        ask.then(function(yes) {
            if (!yes) return;
            var data = new FormData();
            data.set('to', to);
            btn.disabled = true;
            gwToast('Building the report…', 'info');
            gwPost(form.action + '/send', data).then(function(r) {
                if (r.ok) gwToast('Sent to ' + r.to.join(', ') + (r.detail ? ' (' + r.detail + ')' : '') + '.', 'ok');
                else gwToast('Not sent: ' + r.detail, 'error');
            }).catch(function(err) { gwToast(err.message, 'error'); })
              .then(function() { btn.disabled = false; });
        });
    });
})();
