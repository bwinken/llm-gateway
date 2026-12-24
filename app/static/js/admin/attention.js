/* The strip of things needing attention at the top of /admin.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

/* The attention strip follows the tab: open on Overview, folded elsewhere.
   Once the admin opens or folds it by hand, that choice holds for the session. */
(function() {
    var box = document.getElementById('adminAttention');
    if (!box || box.tagName !== 'DETAILS') return;
    var KEY = 'adminAttention';
    function choice() { try { return sessionStorage.getItem(KEY); } catch (e) { return null; } }
    box.querySelector('summary').addEventListener('click', function() {
        setTimeout(function() { try { sessionStorage.setItem(KEY, box.open ? 'open' : 'closed'); } catch (e) {} }, 0);
    });
    window.addEventListener('gw:tab', function(e) {
        if (e.detail.bar !== 'adminTabs') return;
        var c = choice();
        box.open = c ? c === 'open' : e.detail.tab === 'overview';
    });
})();
/* Dismiss: an admin hides a block of the strip in this browser until what
   it lists changes. Kept in localStorage as a hash of what the block said
   (no account name is stored), so a new account, or one leaving the list,
   brings it back. Nothing is written on the server: what the admin is told
   is still read from the accounts as they are. */
(function() {
    var box = document.getElementById('adminAttention');
    if (!box) return;
    var countEl = box.querySelector('[data-att-count]');
    var restore = box.querySelector('[data-dismiss-restore]');
    var total = countEl ? parseInt(countEl.textContent, 10) || 0 : 0;
    function hash(text) {
        var h = 5381;
        for (var i = 0; i < text.length; i++) h = ((h << 5) + h + text.charCodeAt(i)) | 0;
        return String(h >>> 0);
    }
    function stored(name) { try { return localStorage.getItem('gw-dismiss:' + name); } catch (e) { return null; } }
    function store(name, value) {
        try { if (value) localStorage.setItem('gw-dismiss:' + name, value); else localStorage.removeItem('gw-dismiss:' + name); } catch (e) {}
    }
    function paint() {
        var hidden = 0, any = false;
        box.querySelectorAll('[data-dismiss]').forEach(function(block) {
            var name = block.dataset.dismiss;
            var off = stored(name) === hash(block.dataset.dismissSig || '');
            block.hidden = off;
            box.querySelectorAll('[data-dismiss-chip="' + name + '"]').forEach(function(c) { c.hidden = off; });
            if (off) { hidden += parseInt(block.dataset.dismissWeight, 10) || 0; any = true; }
        });
        if (restore) restore.hidden = !any;
        if (!countEl) return;
        var left = total - hidden;
        countEl.textContent = left > 0
            ? left + ' item' + (left === 1 ? '' : 's') + (any ? ' · some dismissed' : '')
            : 'Nothing else open';
    }
    box.querySelectorAll('[data-dismiss-btn]').forEach(function(btn) {
        btn.addEventListener('click', function() {
            var block = btn.closest('[data-dismiss]');
            store(block.dataset.dismiss, hash(block.dataset.dismissSig || ''));
            paint();
            gwToast('Dismissed in this browser until the list changes.');
        });
    });
    if (restore) restore.addEventListener('click', function(e) {
        e.preventDefault(); e.stopPropagation();   // it sits in the strip's summary line: do not fold the strip
        box.querySelectorAll('[data-dismiss]').forEach(function(block) { store(block.dataset.dismiss, null); });
        box.open = true;
        paint();
    });
    paint();
})();
function anomalyAction(id, action) {
    fetch('/admin/api/anomalies/' + id + '/' + action, { method: 'POST' })
        .then(function(r){ if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function(){
            var row = document.getElementById('anomaly-' + id);
            if (!row) return;
            if (action === 'resolve') { row.remove(); }
            else { row.classList.add('opacity-50'); var b = row.querySelector('button'); if (b && b.textContent === 'Ack') b.remove(); }
        })
        .catch(function(e){ gwToast('Anomaly update failed — ' + e.message, 'error'); });
}
