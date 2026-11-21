// tools/fetch_prices.js  (strategy B, data fetch v1)
// Run in the built-in browser on a page at https://query1.finance.yahoo.com/ :
//   step 1: execute this whole file (defines window.fetchB)
//   step 2: execute  await window.fetchB('YYYY-MM')   with the plan month
// Returns one string: "SHA256:<hex>\n<payload JSON>". Save the payload JSON exactly,
// byte for byte, to runs/YYYY-MM/prices.json; run.py recomputes the hash and refuses
// to plan if it differs.
window.fetchB = async (asof) => {
  const TICKERS = ['AAPL','ABBV','ABT','ACN','ADBE','AIG','AMD','AMGN','AMT','AMZN','AVGO','AXP','BA','BAC','BKNG','BLK','BMY','BRK-B','C','CAT','CHTR','CL','CMCSA','COF','COP','COST','CRM','CSCO','CVS','CVX','DE','DHR','DIS','DUK','EMR','FDX','GD','GE','GILD','GM','GOOGL','GS','HD','HON','IBM','INTC','INTU','ISRG','JNJ','JPM','KO','LIN','LLY','LMT','LOW','MA','MCD','MDLZ','MDT','MET','META','MMM','MO','MRK','MS','MSFT','NEE','NFLX','NKE','NOW','NVDA','ORCL','PEP','PFE','PG','PLTR','PM','PYPL','QCOM','RTX','SBUX','SCHW','SO','SPG','T','TGT','TMO','TMUS','TSLA','TXN','UBER','UNH','UNP','UPS','USB','V','VZ','WFC','WMT','XOM','SPY','DKK=X'];
  const ym = (y, m) => `${y}-${String(m).padStart(2, '0')}`;
  const [Y, Mo] = asof.split('-').map(Number);
  const back = (k) => { const t = (Y * 12 + (Mo - 1)) - k; return ym(Math.floor(t / 12), (t % 12) + 1); };
  const months = [asof, back(1), back(12)];
  const p1 = Math.floor(Date.UTC(Y - 2, Mo - 1, 1) / 1000);
  const p2 = Math.floor(Date.now() / 1000) + 86400;
  const rows = {};
  for (const t of TICKERS) {
    const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(t)}?period1=${p1}&period2=${p2}&interval=1d&events=div%2Csplit&includeAdjustedClose=true`;
    let r = null;
    for (let attempt = 0; attempt < 3 && !r; attempt++) {
      try { const resp = await fetch(url); if (resp.ok) r = await resp.json(); } catch (e) {}
      if (!r) await new Promise(res => setTimeout(res, 1500));
    }
    const res = r && r.chart && r.chart.result && r.chart.result[0];
    if (!res || !res.timestamp) { rows[t] = null; continue; }
    const ts = res.timestamp, adj = res.indicators.adjclose[0].adjclose, cl = res.indicators.quote[0].close;
    const off = res.meta.gmtoffset || 0;
    const lastOf = {};   // month -> [date, adj, close] of the last bar with a price in that month
    for (let i = 0; i < ts.length; i++) {
      if (adj[i] == null || !(adj[i] > 0)) continue;
      const d = new Date((ts[i] + off) * 1000).toISOString().slice(0, 10);
      lastOf[d.slice(0, 7)] = [d, adj[i], cl[i]];
    }
    const g = (m) => lastOf[m] || null;
    rows[t] = { d: g(months[0]) && g(months[0])[0],
                a: months.map(m => g(m) ? Number(g(m)[1].toPrecision(8)) : null),
                c: g(months[0]) && g(months[0])[2] != null ? Number(g(months[0])[2].toPrecision(8)) : null };
    await new Promise(res => setTimeout(res, 200));
  }
  const payload = JSON.stringify({ v: 1, asof: asof, months: months, fetched_utc: new Date().toISOString(), rows: rows });
  const h = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(payload))))
    .map(b => b.toString(16).padStart(2, '0')).join('');
  return 'SHA256:' + h + '\n' + payload;
};
'fetchB defined';
