"""/api-guide: how to read the market data from your own programs (REST with an API key) or from an AI assistant (MCP)
(web/app/api-guide/page.tsx). The API and MCP server are BIP's (FastAPI); this Streamlit app serves neither, so the
examples name BIP's site: BIP_API_SITE (e.g. https://cip-stg.coresight.com/bip), else a placeholder as Next.js shows
before it knows its own origin."""
import os
from html import escape

import streamlit as st

from bip import ui

site = escape(os.environ.get("BIP_API_SITE") or os.environ.get("BIP_REMOTE") or "https://<this-site>")   # remote mode: the API is BIP's on CIP STG
keys = escape(ui.href("/keys"))

ui.page_title("API guide")
st.html(f"""<div class="bip-guide">
<p>Everything on the Market Data page can be read by your own programs. You need an API key: an admin makes one
on the <a href="{keys}">Keys</a> page. Send it with every request:</p>
<pre>Authorization: Bearer &lt;key&gt;</pre>

<h2>REST</h2>
<ul>
<li><code>GET /api/v1/companies</code>: every company, <code>[{{"t": ticker, "n": name}}]</code></li>
<li><code>GET /api/v1/md/{{ticker}}/{{tab}}.{{period}}</code>: a tab as published, e.g. <code>/api/v1/md/M/income_statement.annual</code></li>
<li><code>GET /api/v1/md/{{ticker}}/{{tab}}?period=&amp;units=&amp;sort=&amp;start=&amp;end=&amp;currency=&amp;conversion=</code>: the same tab with other settings (the first request can take a few seconds)</li>
<li><code>GET /api/v1/freshness</code>: when each data source last changed and what is being rebuilt</li>
</ul>
<p>Tabs: <code>company_profile, key_stats, income_statement, balance_sheet, cash_flow, ratios, estimates,
forecasting, segment_data, ratings</code>. Periods: <code>annual</code>, <code>quarterly</code>, or <code>na</code> for
Company Profile and Additional Data (<code>ratings</code>). Each answer has <code>tables</code>: the tables as plain text cells.</p>
<pre>curl -H "Authorization: Bearer $BIP_KEY" \\
  {site}/api/v1/md/M/income_statement.annual</pre>

<h2>MCP (Claude and other AI assistants)</h2>
<p>The MCP server is at <code>POST {site}/mcp</code> (Streamable HTTP) and takes the same key. Its tools:</p>
<ul>
<li><code>list_companies</code>: the companies and their tickers</li>
<li><code>get_view</code>: one Market Data tab of one company, its tables as the page shows them</li>
<li><code>freshness</code>: how up to date the data is</li>
<li><code>search_transcripts</code>, <code>get_transcript</code>: earnings call passages for a keyword; one call, speaker by speaker</li>
<li><code>filing_search</code>: a company's filing for a fiscal year, its reported metrics and the passages matching a keyword</li>
<li><code>screen_companies</code>, <code>screen_key_devs</code>, <code>screen_people</code>: the three Screening modes</li>
<li><code>calendar_events</code>: earnings calendar events for a year (EPS actual, forecast, beat or miss)</li>
<li><code>search_news</code>: News for a search and date range</li>
</ul>
<p>With an admin's key, three more tools read the server (read only, nothing can be changed):</p>
<ul>
<li><code>server_status</code>: build, uptime, every readiness component, RAM and CPU of each process (nginx, API,
scheduler, search copy, app worker, data-update jobs), load, free memory, data freshness, the builder's queue</li>
<li><code>recent_errors</code>: the last error lines of the API, engine, nginx and container logs, filtered</li>
<li><code>request_stats</code>: requests per minute, p50/p95/p99, by route and by who answered, over the last N minutes</li>
</ul>
<p>An admin's key may also <code>GET</code> <code>/api/v1/admin/metrics</code>,
<code>/api/v1/admin/metrics/download</code> and <code>/api/v1/logs?source=api|engine|nginx|container</code>; never
the Keys page or the console.</p>
<p>Claude Code:</p>
<pre>claude mcp add --transport http bip {site}/mcp \\
  --header "Authorization: Bearer &lt;key&gt;"</pre>
<p>Other clients: add a remote (HTTP) MCP server with URL <code>{site}/mcp</code> and the header above.</p>
</div>
<style>
.bip-guide {{ max-width: 768px; font-size: 15px; line-height: 1.75; color: var(--cs-color-text-primary); }}
.bip-guide h2 {{ margin: var(--cs-space-7) 0 var(--cs-space-2); font-size: var(--cs-type-size-5); font-weight: 700; }}
.bip-guide p + p, .bip-guide ul + p {{ margin-top: var(--cs-space-2); }}
.bip-guide ul {{ list-style: disc; padding-left: 1.25rem; }}
.bip-guide a {{ color: var(--cs-color-brand-red); text-decoration: underline; }}
.bip-guide code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9em; }}
.bip-guide pre {{ margin: var(--cs-space-3) 0 0; overflow-x: auto; border-radius: var(--cs-radius-3); padding: var(--cs-space-3) var(--cs-space-4);
  background: var(--cs-color-text-primary); color: var(--cs-color-surface-page); font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px; line-height: 1.6; white-space: pre; }}
</style>""")
