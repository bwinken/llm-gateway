/* Reports → Export: the usage downloads.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

function downloadExport(btnId, path, fallbackName) {
    var from = document.getElementById('exportFrom').value;
    var to = document.getElementById('exportTo').value;
    var err = document.getElementById('exportError');
    err.classList.add('hidden');
    if (!from || !to) { err.textContent = 'Select both months.'; err.classList.remove('hidden'); return false; }
    if (from > to) { err.textContent = '"From" must be on or before "To".'; err.classList.remove('hidden'); return false; }
    var btn = document.getElementById(btnId);
    btn.disabled = true; btn.classList.add('opacity-50');
    var url = path + '?from=' + encodeURIComponent(from) + '&to=' + encodeURIComponent(to);
    fetch(url, { credentials: 'same-origin' }).then(function(r){
        if (!r.ok) return r.text().then(function(t){ throw new Error(t || ('HTTP ' + r.status)); });
        var disp = r.headers.get('Content-Disposition') || '';
        var m = disp.match(/filename="([^"]+)"/);
        var name = m ? m[1] : fallbackName.replace('{from}', from).replace('{to}', to);
        return r.blob().then(function(blob){ return {blob: blob, name: name}; });
    }).then(function(d){
        var a = document.createElement('a');
        a.href = URL.createObjectURL(d.blob);
        a.download = d.name;
        document.body.appendChild(a); a.click();
        setTimeout(function(){ URL.revokeObjectURL(a.href); a.remove(); }, 0);
    }).catch(function(e){
        err.textContent = 'Export failed: ' + (e.message || e);
        err.classList.remove('hidden');
    }).finally(function(){
        btn.disabled = false; btn.classList.remove('opacity-50');
    });
    return false;
}

function submitExport(e) {
    e.preventDefault();
    return downloadExport('exportBtn', '/admin/api/export/usage.xlsx', 'usage_{from}_to_{to}.xlsx');
}

function submitExportCsv() {
    return downloadExport('exportCsvBtn', '/admin/api/export/user-backend-costs.csv', 'user_backend_costs_{from}_to_{to}.csv');
}
