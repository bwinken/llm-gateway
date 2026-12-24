/* Clients → Client setup: the editor.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

/* ── Client setup ──
   One card per variable. Each shows what accounts really get (the
   default and the options per tier, resolved by the server), and opens
   into an editor. The editor edits the parsed JSON document and writes
   it into the one textarea that is posted, keeping every key it does not
   know (_readme, _notes...). While the admin edits, the text is sent to
   POST /admin/client-settings/check (validates, resolves, writes
   nothing) so the cards and the status line follow the edit. The server
   is the only validator. */
(function() {
    var card = document.getElementById('client-setup');
    if (!card) return;
    var form = document.getElementById('cs-form'), box = form.querySelector('textarea');
    var root = document.getElementById('cs-editor'), views = document.getElementById('cs-views');
    var resetBtn = document.getElementById('cs-reset'), statusLine = document.getElementById('cs-check');
    var dirtyMark = document.getElementById('cs-dirty');
    var TIERS = JSON.parse(document.getElementById('adminPageData').textContent).setupTiers;
    var TIER_LABEL = { everyone: 'Everyone', azure: 'Azure', aws: 'AWS', both: 'Azure + AWS' };
    var ACCOUNTS = ['local', 'azure', 'aws', 'both'];
    var ACCOUNT_LABEL = { local: 'Local only', azure: 'Azure', aws: 'AWS', both: 'Azure + AWS' };
    var MANY = 12;                       // options shown before "+ N more"
    var doc = null, mode = 'form';
    var open = new Set();                // the fields whose editor is open
    var shown = new Set();               // the fields whose "what accounts get" is unfolded
    var resolved = {};                   // account -> field name -> what it is offered
    var stale = false;                   // the last check failed: resolved is the last valid text's
    var painters = [];                   // one per card: repaints its "what accounts get"
    var dirty = false, timer = null, seq = 0;

    function el(tag, attrs, kids) {
        var n = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function(k) {
            if (k === 'text') n.textContent = attrs[k];
            else if (k === 'class') n.className = attrs[k];
            else if (k.slice(0, 2) === 'on') n.addEventListener(k.slice(2), attrs[k]);
            else n.setAttribute(k, attrs[k]);
        });
        (kids || []).forEach(function(c) { if (c) n.appendChild(c); });
        return n;
    }
    function input(value, onInput, attrs) {
        var a = Object.assign({ type: 'text', class: 'gw-input text-xs py-1 px-2 w-full' }, attrs || {});
        var n = el('input', a);
        n.value = value == null ? '' : value;
        n.addEventListener('input', function() { onInput(n.value); });
        return n;
    }
    function small(text, cls) { return el('span', { class: 'text-[11px] ' + (cls || 'text-t4'), text: text }); }
    function caption(text) { return el('div', { class: 'text-[11px] text-t4 font-semibold uppercase tracking-wider mb-1', text: text }); }
    function btn(text, onClick, title, cls) {
        return el('button', { type: 'button', class: 'gw-btn gw-btn-ghost text-xs px-2 py-0.5 ' + (cls || ''), text: text, title: title || text, 'aria-label': title || text, onclick: onClick });
    }
    // A value as {tier: value}, and back (everyone alone = plain).
    function tiers(v) { return v != null && typeof v === 'object' && !Array.isArray(v) ? v : (v == null ? {} : { everyone: v }); }
    function untier(t) {
        var keys = TIERS.filter(function(k) { return k in t; });
        if (!keys.length) return undefined;
        if (keys.length === 1 && keys[0] === 'everyone') return t.everyone;
        var out = {}; keys.forEach(function(k) { out[k] = t[k]; }); return out;
    }

    // ── What accounts get: the server's answer, per card ──
    function chip(option, isDefault) {
        var kids = [];
        if (isDefault) kids.push(el('span', { text: '✓', 'aria-hidden': 'true' }));
        kids.push(el('span', { class: 'font-mono', text: option.value }));
        if (option.label && option.label !== option.value) kids.push(el('span', { class: 'text-t3', text: option.label }));
        var title = (isDefault ? 'The default. ' : '') + (option.description || '') + (option.backend ? ' (' + option.backend + ')' : '');
        return el('span', {
            class: 'inline-flex items-center gap-1.5 rounded px-1.5 py-0.5 text-[11px] ' + (isDefault ? 'text-t1' : 'text-t2'),
            style: isDefault ? 'background:rgb(var(--gw-ab) / 0.16);border:1px solid rgb(var(--gw-ab) / 0.55)' : 'background:rgb(var(--gw-t1) / 0.06);border:1px solid transparent',
            title: title.trim()
        }, kids);
    }
    function offerRow(label, offer) {
        var right;
        if (!offer) {
            right = small('Not offered: no option applies to these accounts.');
        } else {
            var byValue = {};
            offer.options.forEach(function(o) { byValue[o.value] = o; });
            var others = offer.options.filter(function(o) { return o.value !== offer['default']; });
            // One line: the default first (✓), then what can be picked instead.
            var list = el('div', { class: 'flex flex-wrap items-center gap-1' });
            function fill(all) {
                list.textContent = '';
                list.appendChild(chip(byValue[offer['default']] || { value: offer['default'] }, true));
                list.appendChild(small(others.length ? 'or' : 'the only value', 'text-t4 px-1'));
                (all ? others : others.slice(0, MANY)).forEach(function(o) { list.appendChild(chip(o, false)); });
                if (!all && others.length > MANY) list.appendChild(btn('+ ' + (others.length - MANY) + ' more', function() { fill(true); }, 'Show every option'));
            }
            fill(false);
            right = list;
        }
        return el('div', { class: 'flex items-start gap-3' }, [
            el('span', { class: 'text-xs text-t2 font-semibold w-28 flex-shrink-0 pt-0.5', text: label }),
            el('div', { class: 'flex-1 min-w-0' }, [right])
        ]);
    }
    function paintOffers(node, f) {
        node.textContent = '';
        node.style.opacity = stale ? '0.5' : '';
        node.appendChild(caption(stale ? 'What accounts get (before the problem below)' : 'What accounts get: ✓ default, or one of the options'));
        var name = (f.name || '').trim();
        // Tiers that get the same thing share a row.
        var groups = [], bySig = {};
        ACCOUNTS.forEach(function(a) {
            var offer = (resolved[a] || {})[name] || null;
            var sig = offer ? JSON.stringify([offer['default'], offer.options.map(function(o) { return o.value; })]) : '-';
            if (!(sig in bySig)) { bySig[sig] = { accounts: [], offer: offer }; groups.push(bySig[sig]); }
            bySig[sig].accounts.push(a);
        });
        groups.forEach(function(g) {
            var label = g.accounts.length === ACCOUNTS.length ? 'All accounts'
                : g.accounts.map(function(a) { return ACCOUNT_LABEL[a]; }).join(', ');
            node.appendChild(offerRow(label, g.offer));
        });
    }
    // One line in place of the table: the default (one, or how many differ by access) and
    // how many options there are to pick from.
    function paintSummary(node, f) {
        node.textContent = '';
        node.style.opacity = stale ? '0.5' : '';
        var name = (f.name || '').trim();
        var offers = ACCOUNTS.map(function(a) { return (resolved[a] || {})[name] || null; });
        if (offers.every(function(o) { return !o; })) {
            node.appendChild(small(stale ? 'Not checked yet: fix the problem below.' : 'Not offered to any account.'));
            return;
        }
        var defaults = [];
        offers.forEach(function(o) { var d = o ? o['default'] : null; if (d != null && defaults.indexOf(String(d)) === -1) defaults.push(String(d)); });
        var counts = offers.filter(Boolean).map(function(o) { return o.options.length; });
        var lo = Math.min.apply(null, counts), hi = Math.max.apply(null, counts);
        node.appendChild(el('span', { class: 'text-t4', text: 'Default ' }));
        if (defaults.length === 1) node.appendChild(el('code', { class: 'font-mono text-t1', text: defaults[0] }));
        else node.appendChild(el('span', { class: 'text-t2', text: defaults.length + ' different by access' }));
        node.appendChild(el('span', { class: 'text-t4', text: ' · ' + (lo === hi ? lo : lo + '–' + hi) + ' option' + (hi === 1 ? '' : 's') + (offers.some(function(o) { return !o; }) ? ' · not for every account' : '') }));
    }
    function setResolved(preview) {
        resolved = {};
        preview.forEach(function(p) {
            resolved[p.account] = {};
            p.fields.forEach(function(f) { resolved[p.account][f.name] = f; });
        });
        stale = false;
        painters.forEach(function(paint) { paint(); });
    }

    // ── The editor of one field ──
    // One tiered block: a row per tier key present, "+ tier" to add one.
    function tiered(field, key, editOne, emptyValue, note) {
        var wrap = el('div', { class: 'space-y-1.5' });
        function draw() {
            wrap.textContent = '';
            var t = tiers(field[key]);
            TIERS.forEach(function(tier) {
                if (!(tier in t)) return;
                wrap.appendChild(el('div', { class: 'flex items-start gap-2' }, [
                    el('span', { class: 'text-[11px] text-t3 w-20 pt-1.5 flex-shrink-0', text: TIER_LABEL[tier] }),
                    el('div', { class: 'flex-1 min-w-0' }, [editOne(t[tier], function(v) { t[tier] = v; field[key] = untier(t); })]),
                    btn('×', function() { delete t[tier]; field[key] = untier(t); draw(); touch(); }, 'Remove the ' + TIER_LABEL[tier] + ' value')
                ]));
            });
            var missing = TIERS.filter(function(k) { return !(k in t); });
            if (missing.length) {
                var pickTier = el('select', { class: 'gw-input text-[11px] py-0.5 px-1', 'aria-label': 'Add a value for a tier' },
                    [el('option', { value: '', text: Object.keys(t).length ? '+ a different value for…' : '+ set a value for…' })].concat(
                        missing.map(function(k) { return el('option', { value: k, text: TIER_LABEL[k] }); })));
                pickTier.addEventListener('change', function() {
                    if (!pickTier.value) return;
                    t[pickTier.value] = emptyValue(); field[key] = untier(t); draw();
                });
                wrap.appendChild(el('div', { class: 'flex flex-wrap items-center gap-2' }, [pickTier, note && !Object.keys(t).length ? small(note) : null]));
            }
        }
        draw();
        return wrap;
    }
    function choiceOptions(list, set) {
        var wrap = el('div', { class: 'space-y-1' });
        function draw() {
            wrap.textContent = '';
            list.forEach(function(opt, i) {
                var o = typeof opt === 'object' ? opt : { value: opt };
                list[i] = o;
                wrap.appendChild(el('div', { class: 'grid gap-1.5', style: 'grid-template-columns: 7rem 10rem 1fr auto' }, [
                    input(o.value, function(v) { o.value = v; set(list); }, { placeholder: 'value', class: 'gw-input text-xs font-mono py-1 px-2 w-full' }),
                    input(o.label, function(v) { if (v) o.label = v; else delete o.label; set(list); }, { placeholder: 'label' }),
                    input(o.description, function(v) { if (v) o.description = v; else delete o.description; set(list); }, { placeholder: 'description (optional)' }),
                    btn('×', function() { list.splice(i, 1); set(list); draw(); touch(); }, 'Remove this option')
                ]));
            });
            wrap.appendChild(btn('+ option', function() { list.push({ value: '' }); set(list); draw(); }, 'Add an option'));
        }
        draw();
        return wrap;
    }
    function modelOptions(list, set) {
        return input((list || []).join(', '), function(v) {
            set(v.split(',').map(function(x) { return x.trim(); }).filter(Boolean));
        }, { placeholder: 'model aliases, comma-separated', class: 'gw-input text-xs font-mono py-1 px-2 w-full', list: 'cs-models' });
    }
    function editor(f, onHead) {
        var isModel = f.type === 'model';
        var type = el('select', { class: 'gw-input text-xs py-1 px-2 w-full', 'aria-label': 'Type' }, [
            el('option', { value: 'model', text: 'model: pick one of the gateway\'s models' }),
            el('option', { value: 'choice', text: 'choice: pick one of the values listed here' })
        ]);
        type.value = f.type || 'choice';
        type.addEventListener('change', function() { f.type = type.value; delete f.options; redraw(); });
        var desc = el('textarea', { rows: '2', class: 'gw-input text-xs py-1 px-2 w-full', placeholder: 'What the variable is for (required)', 'aria-label': 'Description' });
        desc.value = f.description || '';
        desc.addEventListener('input', function() { f.description = desc.value; onHead(); });
        var mono = 'gw-input text-xs font-mono py-1 px-2 w-full';
        var dflt = tiered(f, 'default', function(v, set) {
            return input(v, set, isModel ? { list: 'cs-models', class: mono, placeholder: 'model alias' } : { class: mono, placeholder: 'one of the option values' });
        }, function() { return ''; }, isModel ? 'Not set: the gateway\'s fallback LLM is suggested.' : 'A choice needs a default.');
        var opts = tiered(f, 'options', function(v, set) {
            return isModel ? modelOptions(v, set) : choiceOptions(Array.isArray(v) ? v : [], set);
        }, function() { return []; }, isModel ? 'Not set: every chat model the account can see.' : 'A choice needs options.');
        return el('div', { class: 'space-y-3 pt-3', style: 'border-top:1px solid rgb(var(--gw-t1) / 0.06)' }, [
            el('div', { class: 'grid grid-cols-1 md:grid-cols-3 gap-3' }, [
                el('div', {}, [caption('Variable'), input(f.name, function(v) { f.name = v; onHead(); }, { placeholder: 'ENV_VARIABLE_NAME', class: mono, 'aria-label': 'Variable name' })]),
                el('div', {}, [caption('Label'), input(f.label, function(v) { if (v) f.label = v; else delete f.label; onHead(); }, { placeholder: 'Shown to the user', 'aria-label': 'Label' })]),
                el('div', {}, [caption('Type'), type])
            ]),
            el('div', {}, [caption('Description'), desc]),
            el('div', { class: 'grid grid-cols-1 lg:grid-cols-2 gap-4' }, [
                el('div', {}, [caption('Default'), dflt]),
                el('div', {}, [caption('Options'), opts])
            ]),
            small('A value for Everyone applies to all accounts; add one for Azure, AWS or Azure + AWS only where those accounts should get something else (the most specific wins).')
        ]);
    }

    function fieldCard(f, i, fields) {
        var isOpen = open.has(f);
        var name = el('span', { class: 'font-mono text-sm text-t1 font-semibold break-all' });
        var label = el('span', { class: 'text-xs text-t3' });
        var desc = el('p', { class: 'text-xs text-t4' });
        function head() {
            name.textContent = f.name || '(no name yet)';
            label.textContent = f.label || '';
            desc.textContent = f.description || '';
        }
        head();
        var expanded = isOpen || shown.has(f);
        var offers = el('div', { class: 'rounded-md px-3 py-2 space-y-2', style: 'background:rgb(var(--gw-n1))' });
        var summary = el('p', { class: 'text-xs', 'data-cs-summary': '' });
        painters.push(function() { paintOffers(offers, f); paintSummary(summary, f); });
        paintOffers(offers, f); paintSummary(summary, f);
        var details = isOpen ? null : btn(expanded ? 'Hide' : 'Details', function() {
            if (shown.has(f)) shown.delete(f); else shown.add(f); draw();
        }, expanded ? 'Hide what each kind of account gets' : 'Show what each kind of account gets', 'text-t3');
        return el('div', { class: 'rounded-lg p-3 space-y-2', style: 'background:rgb(var(--gw-t1) / 0.02);border:1px solid ' + (isOpen ? 'rgb(var(--gw-ab) / 0.45)' : 'rgb(var(--gw-t1) / 0.06)'), 'data-cs-field': '' }, [
            el('div', { class: 'flex flex-wrap items-center gap-2' }, [
                name, label,
                el('span', { class: 'gw-badge gw-badge-muted', text: f.type === 'model' ? 'model' : 'choice' }),
                el('span', { class: 'flex-1' }),
                details,
                btn(isOpen ? 'Done' : 'Edit', function() { if (isOpen) open.delete(f); else open.add(f); draw(); }, isOpen ? 'Close the editor' : 'Edit this field', 'text-ab'),
                btn('↑', function() { if (i) { fields.splice(i - 1, 0, fields.splice(i, 1)[0]); redraw(); } }, 'Move up'),
                btn('↓', function() { if (i < fields.length - 1) { fields.splice(i + 1, 0, fields.splice(i, 1)[0]); redraw(); } }, 'Move down'),
                btn('Remove', function() {
                    gwConfirm('Remove the field ' + (f.name || '(unnamed)') + '? Nothing is saved until you press Save.', { okLabel: 'Remove', danger: true })
                        .then(function(yes) { if (yes) { fields.splice(i, 1); redraw(); } });
                }, 'Remove this field', 'text-ar')
            ]),
            desc, expanded ? offers : summary,
            isOpen ? editor(f, head) : null
        ]);
    }

    function draw() {
        root.textContent = '';
        painters = [];
        var fields = doc.fields;
        if (!fields.length) root.appendChild(el('p', { class: 'text-xs text-t4', text: 'No fields: a tool is offered nothing to set.' }));
        fields.forEach(function(f, i) { root.appendChild(fieldCard(f, i, fields)); });
        root.appendChild(btn('+ Add a variable', function() {
            var f = { name: '', label: '', description: '', type: 'choice', default: '', options: [] };
            fields.push(f); open.add(f);
            redraw();
            var last = root.querySelectorAll('[data-cs-field]');
            last[last.length - 1].querySelector('input').focus();
        }, 'Add a variable', 'px-3 py-1'));
    }
    function redraw() { draw(); touch(); }

    // ── The two views of the one text ──
    function setMode(m) {
        if (m === 'form' && !load()) return;   // the JSON does not parse: stay
        if (m === 'json' && mode === 'form') write();
        mode = m;
        views.querySelectorAll('[data-cs-view]').forEach(function(b) {
            var on = b.dataset.csView === m;
            b.classList.toggle('gw-chtab-on', on); b.setAttribute('aria-selected', on);
        });
        root.classList.toggle('hidden', m !== 'form');
        box.classList.toggle('hidden', m !== 'json');
    }
    function load() {
        try {
            var parsed = JSON.parse(box.value);
            if (!parsed || !Array.isArray(parsed.fields)) throw new Error('the document needs a "fields" list');
            doc = parsed;
        } catch (err) {
            gwToast('The JSON cannot be shown as a form: ' + err.message, 'error');
            return false;
        }
        open = new Set();
        draw();
        return true;
    }
    function write() {
        // Keep the key order a person reads: name, label, description, type, default, options.
        var ORDER = ['name', 'label', 'description', 'type', 'default', 'options'];
        var out = Object.assign({}, doc, { fields: doc.fields.map(function(f) {
            var o = {};
            ORDER.forEach(function(k) { if (f[k] !== undefined && f[k] !== '') o[k] = f[k]; });
            Object.keys(f).forEach(function(k) { if (ORDER.indexOf(k) < 0) o[k] = f[k]; });
            return o;
        }) });
        box.value = JSON.stringify(out, null, 2) + '\n';
    }

    // ── Following an edit: ask the server what the text would offer ──
    function say(text, ok) {
        statusLine.textContent = text;
        statusLine.className = 'text-xs ' + (ok ? 'text-ag' : 'text-ar');
    }
    function sayUnknown(models) {
        var unknown = document.getElementById('cs-unknown');
        unknown.textContent = models.length ? 'Not a chat model of this gateway, so skipped for every account: ' + models.join(', ') : '';
        unknown.classList.toggle('hidden', !models.length);
    }
    function setDirty(on) {
        dirty = on;
        dirtyMark.classList.toggle('hidden', !on);
    }
    function touch() {
        setDirty(true);
        clearTimeout(timer);
        timer = setTimeout(check, 350);
    }
    function check() {
        if (mode === 'form') write();
        var data = new FormData();
        data.append('settings', box.value);
        var mine = ++seq;
        gwPost('/admin/client-settings/check', data).then(function(reply) {
            if (mine !== seq) return;
            setResolved(reply.preview);
            sayUnknown(reply.unknown_models);
            say('✓ Valid: ' + reply.fields + (reply.fields === 1 ? ' variable.' : ' variables.') + ' Not saved yet.', true);
        }).catch(function(err) {
            if (mine !== seq) return;
            stale = true;
            painters.forEach(function(paint) { paint(); });
            say('Cannot be saved yet: ' + err.message, false);
        });
    }
    function saved(data) {
        clearTimeout(timer); seq++;
        box.value = data.text;
        if (mode === 'form') load();
        setResolved(data.preview);
        sayUnknown(data.unknown_models);
        setDirty(false);
        say('', true);
        resetBtn.classList.toggle('hidden', !data.customized);
        document.getElementById('cs-error').classList.add('hidden');
        var source = document.getElementById('cs-source');
        source.textContent = data.customized
            ? 'Stored in ' + source.dataset.path + '; editing that file by hand works too and applies at the next request.'
            : 'Showing the shipped example. Saving creates ' + source.dataset.path + ', which you can also edit by hand.';
    }

    setResolved(JSON.parse(document.getElementById('adminPageData').textContent).setupPreview);
    views.classList.remove('hidden');
    views.addEventListener('click', function(e) {
        var b = e.target.closest('[data-cs-view]');
        if (b) setMode(b.dataset.csView);
    });
    if (load()) setMode('form'); else setMode('json');
    form.addEventListener('input', touch);
    form.addEventListener('change', touch);
    window.addEventListener('beforeunload', function(e) { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        if (mode === 'form') write();
        gwPost(form.action, new FormData(form)).then(function(data) {
            saved(data);
            gwToast('Client setup saved: ' + data.fields + (data.fields === 1 ? ' variable.' : ' variables.'), 'ok');
        }).catch(function(err) { say('Not saved: ' + err.message, false); gwToast(err.message, 'error'); });
    });
    resetBtn.addEventListener('click', function() {
        gwConfirm('Remove your client settings file and offer the shipped example again?', { okLabel: 'Reset', danger: true }).then(function(yes) {
            if (!yes) return;
            gwPost('/admin/client-settings/reset', new FormData()).then(function(data) {
                saved(data);
                gwToast('Client setup reset to the shipped example.', 'ok');
            }).catch(function(err) { gwToast(err.message, 'error'); });
        });
    });
})();
