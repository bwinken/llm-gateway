/* Overview: spend per day and daily active users.
   Loaded by admin.html, where its place in the page matters; what the
   server knows comes from the page's #adminPageData. */

(function(){
    // Stacked per backend; the day's total (the sum of the three) is in the
    // tooltip footer, not a fourth colour. Drawn again in another theme's colours.
    var raw = JSON.parse(document.getElementById('adminPageData').textContent).spend;
    var ctx = document.getElementById('spendChart');
    if (!ctx) return;
    var last = raw.length - 1, chart = null;
    function series(key, label, name) {
        return {
            label: label, data: raw.map(function(d){ return d[key]; }), stack: 'spend',
            backgroundColor: raw.map(function(_, i){ return i === last ? gwColor(name) : gwColor(name, 0.7); }),
            borderRadius: 2, barPercentage: 0.75,
        };
    }
    function draw() {
        if (chart) chart.destroy();
        chart = new Chart(ctx, {
            type: 'bar',
            data: {
                labels: raw.map(function(d){ return d.date.slice(5); }),
                datasets: [series('vllm', 'On-prem', 'ag'), series('azure', 'Azure', 'av'), series('bedrock', 'AWS', 'ao')]
            },
            options: {
                responsive: true, maintainAspectRatio: false,
                interaction: { mode: 'index', intersect: false },
                plugins: {
                    legend: { display: false },
                    tooltip: Object.assign(gwChartTip(), {
                        callbacks: {
                            title: function(items){ var i = items[0].dataIndex; return raw[i].date + (i === last ? ' · today' : ''); },
                            label: function(c){ return ' ' + c.dataset.label + '  ' + gwMoney(c.parsed.y); },
                            footer: function(items){ return 'Total  ' + gwMoney(raw[items[0].dataIndex].total); }
                        }
                    })
                },
                scales: {
                    x: { stacked: true, grid: { display: false }, border: { display: false },
                         ticks: { color: gwColor('t3'), font: { size: 11, family: 'Roboto' }, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 } },
                    // A floor under the axis width: Chart.js measures (and caches) the
                    // labels before the mono font is in, and cut off the "$".
                    y: { stacked: true, beginAtZero: true, grid: { color: gwColor('n4', 0.6) }, border: { display: false },
                         afterFit: function(scale){ scale.width = Math.max(scale.width, 52); },
                         ticks: { color: gwColor('t3'), font: { size: 11, family: 'Roboto' }, callback: function(v){ return '$' + v; } } }
                }
            }
        });
    }
    draw();
    window.addEventListener('gw:theme', draw);
})();

(function(){
    var raw = JSON.parse(document.getElementById('adminPageData').textContent).dau;
    var ctx = document.getElementById('dauChart');
    if (!ctx) return;
    var chart = null;
    function draw() {
        if (chart) chart.destroy();
        chart = new Chart(ctx, {
            type: 'bar',
            data: {
                labels: raw.map(function(d){ return d.date.slice(5); }),
                datasets: [{
                    data: raw.map(function(d){ return d.dau; }),
                    backgroundColor: gwColor('ab', 0.45),
                    hoverBackgroundColor: gwColor('ab', 0.75),
                    borderRadius: 3,
                    barPercentage: 0.7,
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false },
                    tooltip: Object.assign(gwChartTip(), {
                        callbacks: { label: function(c){ return c.parsed.y + ' active users'; } }
                    })
                },
                scales: {
                    x: {
                        grid: { display: false },
                        ticks: { color: gwColor('t3'), font: { size: 11, family: 'Roboto' }, maxRotation: 0, autoSkip: true, maxTicksLimit: 5 },
                        border: { display: false }
                    },
                    y: {
                        beginAtZero: true,
                        grid: { color: gwColor('n4', 0.6) },
                        ticks: { color: gwColor('t3'), font: { size: 11, family: 'Roboto' }, precision: 0 },
                        border: { display: false }
                    }
                }
            }
        });
    }
    draw();
    window.addEventListener('gw:theme', draw);
})();
