"""Authenticated macros page: stored source data as a card grid, one series in detail, and its complete Excel."""
from datetime import date
from html import escape
import re

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components

# Staging-only until released. A typed /macros URL runs this file even when main.py
# leaves it unregistered, so the page refuses here, before any Macros module loads.
from core.auth_environment import macros_enabled
if not macros_enabled():
    st.switch_page("pages/home.py")
    st.stop()

from components.macro_tables import VIEWS, render_view, segments
from components.navigation import render_header, render_coresight_footer, render_platform_heading
from components.styles import hide_sidebar, render_styles, set_page_layout
from core.auth_manager import require_auth
from data import macros_service as service
from utils.server_logger import log_structured_error

SOURCES = {'census': 'US Census Bureau', 'bls': 'Bureau of Labor Statistics (BLS)',
           'bea': 'Bureau of Economic Analysis (BEA)', 'fred': 'Federal Reserve Economic Data (FRED)'}
ADJUSTMENTS = {1: 'Seasonally adjusted', 0: 'Not seasonally adjusted'}
UNITS = {'MLN$': 'Millions of dollars', 'PCT': 'Percent', 'RATIO': 'Ratio', 'K': 'Thousands',
         'DOL': 'Dollars', 'MO': 'Months', 'PERSONS': 'Persons', 'UNITS': 'Units'}
# Census shortens these words in its category names.
ABBREVIATIONS = {'Mat.': 'Materials', 'mat.': 'materials', 'Equip.': 'Equipment', 'equip.': 'equipment',
                 'Access.': 'Accessories', 'access.': 'accessories', 'Acc.': 'Accessories', 'incl.': 'including',
                 'Gen.': 'General', 'Agric.': 'Agricultural', 'ex': 'excluding'}
ABBREVIATION = re.compile(r'(?<!\w)(' + '|'.join(map(re.escape, ABBREVIATIONS)) + r')(?=[\s,]|$)')
FREQUENCIES = {'M': 'Monthly', 'Q': 'Quarterly', 'A': 'Annual', 'S': 'Half-yearly', 'W': 'Weekly', 'D': 'Daily'}
# Months the detail opens on: the last two years, or ten for annual series (two annual values say little).
OPENING_MONTHS = {'A': 120}
KEY = 'macros_'
# Same palette as the rest of the platform: brand red, ink, muted; market_data's up/down/flat.
RED, INK, MUTED, BORDER = '#D62E2F', '#2D2A29', '#6B7280', '#E5E5E5'
# Card border and shadow used by the earnings calls, filings and calendar cards.
SHADOW = '0 2px 12px rgba(0,0,0,.07),0 1px 3px rgba(0,0,0,.05)'
UP, DOWN = '#059669', '#DC2626'

CSS = f'''<style>
.macros-totals{{margin:-14px 0 18px;font-size:14px;color:{MUTED};font-variant-numeric:tabular-nums}}
.macros-totals b{{color:{INK};font-weight:600}}
.macros-scope{{margin:4px 0 2px;padding:16px 20px;border:1px solid {BORDER};border-radius:12px;background:#fff;box-shadow:{SHADOW};font-size:14px;color:{MUTED};line-height:1.6}}
.macros-scope b{{display:block;margin-bottom:6px;font-family:'Montserrat',sans-serif;color:{INK};font-size:18px;font-weight:700;line-height:1.25}}
.macros-section{{display:flex;align-items:baseline;gap:12px;margin:22px 0 2px}}
.macros-section-title{{font-family:'Montserrat',sans-serif;font-size:18px;font-weight:700;color:#323232}}
.macros-section-note{{font-size:14px;color:{MUTED};font-variant-numeric:tabular-nums}}
.st-key-macros_grid{{display:grid!important;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));align-items:stretch!important;gap:16px!important}}
.st-key-macros_grid>div{{width:auto!important;min-width:0}}
[class*="st-key-macros_card_"]{{position:relative;height:100%;gap:0!important}}
[class*="st-key-macros_card_"] :is([data-testid="stElementContainer"],[data-testid="stMarkdown"],[data-testid="stMarkdown"]>div,[data-testid="stMarkdownContainer"]){{height:100%;margin-bottom:0!important}}
[class*="st-key-macros_card_"] [data-testid="stElementContainer"]:has([data-testid="stButton"]){{position:absolute;inset:0;width:100%!important;z-index:1;margin:0;animation:none!important;transform:none!important}}
[class*="st-key-macros_card_"] [data-testid="stButton"],[class*="st-key-macros_card_"] [data-testid="stButton"] button{{width:100%!important;height:100%!important}}
[class*="st-key-macros_card_"] [data-testid="stButton"] button{{opacity:0;cursor:pointer;border:0;padding:0}}
.macros-card{{box-sizing:border-box;height:100%;display:flex;flex-direction:column;padding:16px 16px 12px;background:#fff;border:1px solid {BORDER};border-radius:12px;box-shadow:{SHADOW};transition:border-color .2s ease,box-shadow .2s ease,background-color .2s ease}}
[class*="st-key-macros_card_"]:hover .macros-card{{background:rgba(214,46,47,.025);border-color:rgba(214,46,47,.3);box-shadow:0 10px 28px rgba(17,24,39,.08)}}
[class*="st-key-macros_card_"]:has(button:focus-visible) .macros-card{{outline:2px solid {RED};outline-offset:2px}}
.macros-card.is-selected,[class*="st-key-macros_card_"]:hover .macros-card.is-selected{{border-color:{RED};box-shadow:inset 0 0 0 1px {RED},0 10px 28px rgba(214,46,47,.10)}}
.macros-card-title{{font-size:14px;font-weight:600;line-height:1.3;color:{INK};display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;text-wrap:pretty}}
.macros-card-meta{{margin-top:4px;font-size:13px;line-height:1.45;color:{MUTED};overflow-wrap:anywhere}}
.macros-card-figures{{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;margin-top:auto;padding-top:14px}}
.macros-card-value{{font-size:24px;font-weight:700;line-height:1.1;color:{INK};font-variant-numeric:tabular-nums;white-space:nowrap;transition:color .2s ease}}
[class*="st-key-macros_card_"]:hover .macros-card-value,.macros-card.is-selected .macros-card-value{{color:{RED}}}
.macros-card-unit{{margin-top:4px;font-size:13px;color:{MUTED};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:16em}}
.macros-card-change{{flex:none;text-align:right;font-size:14px;font-weight:600;line-height:1.1;font-variant-numeric:tabular-nums;color:{MUTED}}}
.macros-card-change.up{{color:{UP}}}.macros-card-change.down{{color:{DOWN}}}
.macros-card-change span{{display:block;margin-top:4px;font-size:12px;font-weight:400;color:{MUTED}}}
.macros-spark{{display:block;width:100%;height:48px;margin-top:14px;overflow:visible}}
.macros-spark polyline{{fill:none;stroke:{RED};stroke-width:1.75;stroke-linejoin:round;stroke-linecap:round;vector-effect:non-scaling-stroke}}
.macros-spark path{{fill:rgba(214,46,47,.07);stroke:none}}
.macros-spark line{{stroke:{RED};stroke-width:6;stroke-linecap:round;vector-effect:non-scaling-stroke}}
.macros-card-span{{display:flex;justify-content:space-between;margin-top:6px;font-size:12px;color:{MUTED};font-variant-numeric:tabular-nums}}
.macros-card-empty{{height:48px;margin-top:14px;display:flex;align-items:center;font-size:13px;color:{MUTED}}}
.macros-detail{{margin:34px 0 14px;padding-top:22px;border-top:1px solid {BORDER};scroll-margin-top:16px}}
.macros-detail-title{{font-family:'Montserrat',sans-serif;font-size:22px;font-weight:700;color:#323232;line-height:1.25;text-wrap:balance}}
.macros-detail-meta{{margin-top:6px;font-size:14px;color:{MUTED};line-height:1.6}}
.st-key-macros_kpis [data-testid="stMetric"]{{padding:16px 20px;background:#fff;border:1px solid {BORDER};border-radius:12px;box-shadow:{SHADOW}}}
.st-key-macros_kpis [data-testid="stMetricValue"]{{font-size:24px;font-variant-numeric:tabular-nums}}
[data-testid="stDataFrame"]{{font-variant-numeric:tabular-nums}}
button[title="Search"],button[aria-label="Search"]{{display:none!important}}
/* The app hides scrollbars everywhere; this one must show, or nothing says the chart scrolls sideways. */
.st-key-macros_chart_scroll{{overflow-x:auto;overflow-y:hidden;overscroll-behavior-x:contain;scrollbar-width:thin;scrollbar-color:#CBCACA transparent;padding-bottom:6px}}
.st-key-macros_scripts{{position:fixed!important;left:-9999px;width:0;height:0}}
@media(prefers-reduced-motion:reduce){{.macros-card,.macros-card-value{{transition:none}}}}
</style>'''


def reset_selection():
    for key in ('after', 'previous', 'series', 'excel_job'):
        st.session_state.pop(KEY + key, None)


def reset_dataset():
    reset_selection()
    st.session_state.pop(KEY + 'sector', None)


def reset_source():
    reset_dataset()
    st.session_state.pop(KEY + 'dataset', None)


def choose_series(series_id):
    st.session_state[KEY + 'series'] = series_id
    st.session_state[KEY + 'clicks'] = st.session_state.get(KEY + 'clicks', 0) + 1
    st.session_state[KEY + 'scroll'] = st.session_state[KEY + 'clicks']


def _iso(value):
    return str(value)[:10] if value else '—'


def sector_label(name):
    """'442: Building Mat. and Garden Equip.' -> 'Building Materials and Garden Equipment (442)'."""
    code, separator, text = name.partition(': ')
    if separator and re.fullmatch(r'[0-9A-Z][0-9A-Z,]*', code):
        name = f'{text} ({code})'
    return ABBREVIATION.sub(lambda m: ABBREVIATIONS[m.group(1)], name)


def release_date(value, with_time=False):
    if not value:
        return None
    moment = pd.Timestamp(value).tz_localize('UTC').tz_convert('America/New_York')
    return moment.strftime('%b %-d, %Y, %-I:%M %p ET' if with_time else '%b %-d, %Y')


def number(value):
    """Stored values to four decimals without trailing zeros: 748220.0 -> '748,220', 239.283 -> '239.283'."""
    return f'{value:,.4f}'.rstrip('0').rstrip('.')


def period_label(value, frequency):
    moment = date.fromisoformat(str(value)[:10])
    if frequency == 'Q':
        return f'Q{(moment.month - 1) // 3 + 1} {moment.year}'
    if frequency == 'S':
        return f'H{1 if moment.month <= 6 else 2} {moment.year}'
    if frequency == 'A':
        return str(moment.year)
    return moment.strftime('%b %-d, %Y' if frequency in ('W', 'D') else '%b %Y')


def year_change(points, unit_kind):
    """Latest year-on-year change: stored % for levels; difference against the same month a year earlier for rates."""
    last = points[-1]
    if unit_kind not in ('rate', 'ratio'):
        return last.get('yoy_pct'), '%'
    moment = date.fromisoformat(last['date'][:10])
    prior = moment.replace(year=moment.year - 1).isoformat()
    earlier = next((p['value'] for p in points if p['date'][:10] == prior), None)
    return (None if earlier is None else last['value'] - earlier), ' pp' if unit_kind == 'rate' else ' pts'


def month_label(month):
    """'2026-10' -> 'October 2026', the Key Stats date format."""
    return date.fromisoformat(month + '-01').strftime('%B %Y')


def opening_start(months, frequency):
    """Index of the first month the detail opens on: within the last two years (ten for annual) of `months`."""
    def index(month):
        return int(month[:4]) * 12 + int(month[5:7])
    newest = index(months[-1])
    return next(i for i, month in enumerate(months) if index(month) > newest - OPENING_MONTHS.get(frequency, 24))


def label_sides(values):
    """Print a value under its dot at a dip (the line arrives from above there), over it everywhere else."""
    sides = []
    for i, value in enumerate(values):
        neighbours = [v for v in values[max(i - 1, 0):i] + values[i + 1:i + 2] if pd.notna(v)]
        dip = pd.notna(value) and neighbours and value < min(neighbours)
        sides.append('bottom center' if dip else 'top center')
    return sides


def keep_choice(key, options):
    """Forget a stored widget choice the new options no longer hold, so the widget falls back to its default."""
    if key in st.session_state and st.session_state[key] not in options:
        del st.session_state[key]


def sparkline(points, frequency):
    values = [p['value'] for p in points]
    low, high = min(values), max(values)
    spread = (high - low) or 1
    step = 100 / (len(values) - 1)
    coords = [(round(i * step, 2), round(36 - (v - low) / spread * 32, 2)) for i, v in enumerate(values)]
    line = ' '.join(f'{x},{y}' for x, y in coords)
    end_x, end_y = coords[-1]
    first, last = period_label(points[0]['date'], frequency), period_label(points[-1]['date'], frequency)
    label = f'Trend {first} to {last}: low {number(low)}, high {number(high)}'
    return (f'<svg class="macros-spark" viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label="{escape(label)}">'
            f'<path d="M0,40 L{line.replace(" ", " L")} L100,40 Z"/><polyline points="{line}"/>'
            f'<line x1="{end_x}" y1="{end_y}" x2="{end_x}" y2="{end_y}"/></svg>'
            f'<div class="macros-card-span"><span>{escape(first)}</span><span>{escape(last)}</span></div>')


def card_html(row, trend, title, selected):
    unit = UNITS.get(row.get('unit'), row.get('unit')) or 'Published units'
    adjustment = ADJUSTMENTS.get(row.get('sa'))
    points = (trend or {}).get('points') or []
    frequency = (trend or {}).get('frequency') or row.get('frequency')
    # Non-Census titles can repeat within a sector (BEA table lines, BLS monthly vs half-yearly); the code tells them apart.
    code = row.get('code') if row.get('source') != 'census' else None
    meta = ' · '.join(filter(None, [adjustment, FREQUENCIES.get(frequency, frequency), code]))
    if points:
        value, period = number(points[-1]['value']), period_label(points[-1]['date'], frequency)
        change, suffix = year_change(points, row.get('unit_kind'))
    else:
        value, period, change, suffix = '—', 'No stored values', None, '%'
    change = None if change is None else round(change, 2) + 0.0  # + 0.0 turns -0.0 into 0.0
    tone = '' if not change else ' up' if change > 0 else ' down'
    shown = '—' if change is None else f'{change:{"+" if change else ""},.2f}{suffix}'
    chart = sparkline(points, frequency) if len(points) > 1 else '<div class="macros-card-empty">Not enough stored values for a trend</div>'
    return (f'<div class="macros-card{" is-selected" if selected else ""}">'
            f'<div class="macros-card-title" title="{escape(title)}">{escape(title)}</div>'
            f'<div class="macros-card-meta">{escape(meta)}</div>'
            f'<div class="macros-card-figures"><div><div class="macros-card-value">{escape(value)}</div>'
            f'<div class="macros-card-unit" title="{escape(unit)}">{escape(unit)} · {escape(period)}</div></div>'
            f'<div class="macros-card-change{tone}">{escape(shown)}<span>Year-on-year</span></div></div>'
            f'{chart}</div>')


def _render_export(job_id, selection):
    # A fragment can rerun independently of the page; authenticate before any download.
    if not require_auth(redirect_to='login', page='macros'):
        st.stop()
    job = service.export_worker().get(job_id)
    if not job:
        st.warning('This export is no longer available. Prepare it again.')
        return
    if job['status'] in ('queued', 'running'):
        st.info('Preparing the complete selected-series workbook. You can keep browsing.')
        return
    if job['status'] == 'failed':
        st.error('Excel export failed. ' + job.get('error', 'Please retry.'))
        return
    manifest = job['manifest']
    st.caption(f"Excel ready: {manifest['observation_count']:,} observations · "
               f"{manifest['first_period']} to {manifest['last_period']} · stored values, YoY and period growth.")
    with open(job['path'], 'rb') as file:
        st.download_button('Download selected series Excel', file,
                           file_name=f"macros_{job['source']}_{job['series_id']}.xlsx",
                           mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                           key=KEY + 'download_' + job_id, on_click='ignore')


def main():
    st.set_page_config(page_title='Macro Data', layout='wide')
    if not require_auth(redirect_to='login', page='macros'):
        st.stop()
    hide_sidebar()
    render_styles()
    set_page_layout(body_padding="0 20px", max_content_width="1440px")
    render_header(full_width=True, current_page='macros')
    st.markdown(CSS, unsafe_allow_html=True)
    render_platform_heading('Macro Data')
    try:
        with st.spinner('Loading stored macro coverage…'):
            all_datasets = service.coverage()
    except Exception as exc:
        log_structured_error(exc, page='macros', component='main', operation='load_coverage')
        st.error('Macro data is unavailable. Check the staging warehouse connection and retry.')
        if st.button('Retry', key=KEY + 'retry'):
            service.coverage.clear()
            st.rerun()
        return
    if not all_datasets:
        st.info('No macro datasets are loaded yet.')
        return
    st.markdown(f'<div class="macros-totals"><b>{len({r["source"] for r in all_datasets})}</b> sources · '
                f'<b>{len(all_datasets)}</b> datasets / programs · <b>{sum(r["series_count"] or 0 for r in all_datasets):,}</b> series · '
                f'<b>{sum(r["observation_count"] or 0 for r in all_datasets):,}</b> observations</div>', unsafe_allow_html=True)
    # Source data = the card grid below; the others are table views (components/macro_tables.py). ?view=<name> opens one.
    views = ['Source data', *VIEWS]
    linked_view = st.query_params.get('view')
    if linked_view in views and st.session_state.get(KEY+'link_view') != linked_view:
        st.session_state[KEY+'view'] = st.session_state[KEY+'link_view'] = linked_view
    view = segments('View', views, KEY+'view', label_visibility='collapsed')
    if view != 'Source data':
        render_view(view, all_datasets, release_date)
        render_coresight_footer(full_width=True, stick_to_bottom=True)
        return
    c1, c2, c3 = st.columns([1.3, 3, 3.7])
    available_sources = [s for s in SOURCES if any(r['source'] == s for r in all_datasets)]
    linked_source = st.query_params.get('source')
    linked_dataset = st.query_params.get('dataset')
    linked_scope = (linked_source, linked_dataset)
    if linked_source in available_sources and st.session_state.get(KEY+'link_scope') != linked_scope:
        reset_source()
        st.session_state[KEY+'source'] = linked_source
        st.session_state[KEY+'link_scope'] = linked_scope
    source = c1.selectbox('Source', available_sources, format_func=SOURCES.get, key=KEY+'source', on_change=reset_source)
    datasets = {r['code']: r for r in all_datasets if r['source'] == source}
    if st.session_state.get(KEY+'dataset') not in datasets:
        wanted = st.query_params.get('dataset') if st.query_params.get('source') == source else None
        default_dataset = {'census':'MARTS','bls':'cu','bea':'NIPA','fred':'FRED'}.get(source)
        st.session_state[KEY+'dataset'] = wanted if wanted in datasets else default_dataset if default_dataset in datasets else next(iter(datasets))
    dataset = c2.selectbox('Dataset / program', list(datasets), format_func=lambda code: f"{datasets[code]['name']} ({code})", key=KEY+'dataset', on_change=reset_dataset)
    info = datasets[dataset]
    version = info.get('content_signature')
    try:
        sector_rows = service.sectors(source, dataset, version=version)
    except Exception as exc:
        log_structured_error(exc, page='macros', component='main', operation='load_sectors', context=f'{source}/{dataset}')
        st.error('Sectors could not be loaded. Retry or choose another dataset.')
        return
    sector_names = {r['code']: r['name'] for r in sector_rows}
    sector = None
    if sector_names:
        if st.session_state.get(KEY+'sector') not in sector_names:
            st.session_state[KEY+'sector'] = next(iter(sector_names))
        sector = c3.selectbox('Sector', list(sector_names), format_func=lambda code: sector_label(sector_names[code]), key=KEY+'sector', on_change=reset_selection)
    released = release_date(info.get('released_at'))
    upcoming = release_date(info.get('next_release_at'), with_time=True)
    latest = f"{info['released_period']} data" if info.get('released_period') else 'Latest data'
    releases = f"{latest} released on {released or '—'} · " + (f'Next data release on {upcoming}' if upcoming else 'Next data release not yet scheduled')
    st.markdown(f'<div class="macros-scope"><b>{escape(SOURCES[source])} / {escape(info["name"])}</b>{info["series_count"]:,} series · {info["observation_count"]:,} observations · Available {_iso(info["first_period"])} to {_iso(info["last_period"])}<br>{escape(releases)}</div>', unsafe_allow_html=True)
    after = st.session_state.get(KEY+'after', 0)
    try:
        result = service.browse(source, dataset, after, sector, version=version)
    except Exception as exc:
        log_structured_error(exc, page='macros', component='main', operation='browse_series', context=f'{source}/{dataset}/{sector}')
        st.error('Series could not be loaded. Retry or choose another source.')
        return
    rows = result['rows']
    if not rows:
        st.info('No series are stored for this sector. Choose another sector.')
        return
    by_id = {r['id']: r for r in rows}
    # A measure stored both ways is one card (its seasonally adjusted series); the unadjusted twin opens from the detail.
    twins = result.get('twins') or {}
    trends = result.get('trends') or {}
    previous = st.session_state.get(KEY+'previous', [])
    if st.session_state.get(KEY+'series') not in by_id:
        st.session_state[KEY+'series'] = next((sid for sid, row in by_id.items() if row.get('sa') == 1), next(iter(by_id)))
    series_id = st.session_state[KEY+'series']

    def series_label(row):
        if source != 'census':
            return f"{row['title']} · {row['code']}"
        place = '' if row.get('geo_code') == 'US' else f" · {row['geo_desc']}"
        return f"{row['measure_desc']}{place} · {ADJUSTMENTS.get(row['sa'])}"

    def card_title(row):
        if source != 'census':
            return row['title']
        return row['measure_desc'] + ('' if row.get('geo_code') == 'US' else f" · {row['geo_desc']}")

    paged = bool(previous) or result['has_more']
    page_note = f"{len(rows)} shown" + (f" · Page {len(previous)+1}" if paged else '') + ' · Select a card to open its history'
    st.markdown(f'<div class="macros-section"><span class="macros-section-title">Series</span><span class="macros-section-note">{escape(page_note)}</span></div>', unsafe_allow_html=True)
    with st.container(key=KEY+'grid'):
        for sid in by_id:
            with st.container(key=f'{KEY}card_{sid}'):
                st.markdown(card_html(by_id[sid], trends.get(sid) or trends.get(str(sid)), card_title(by_id[sid]), sid == series_id), unsafe_allow_html=True)
                st.button(series_label(by_id[sid]), key=f'{KEY}open_{sid}', on_click=choose_series, args=(sid,))
    if paged:
        p1, p2, _ = st.columns([1, 1, 8])
        if p1.button('Previous', disabled=not previous, key=KEY+'prev', width='stretch'):
            st.session_state[KEY+'after'] = previous[-1]
            st.session_state[KEY+'previous'] = previous[:-1]
            st.session_state.pop(KEY+'series', None)
            st.rerun()
        if p2.button('Next', disabled=not result['has_more'], key=KEY+'next', width='stretch'):
            st.session_state[KEY+'previous'] = [*previous, after]
            st.session_state[KEY+'after'] = result['next_after']
            st.session_state.pop(KEY+'series', None)
            st.rerun()

    twin = twins.get(series_id) or twins.get(str(series_id))
    adjust_key = f'{KEY}adjust_{source}_{series_id}'
    meta = twin if twin and st.session_state.get(adjust_key) == 0 else by_id[series_id]
    detail_id = meta['id']
    unit = UNITS.get(meta.get('unit'), meta.get('unit')) or 'Published units'
    adjustment_name = ADJUSTMENTS.get(meta.get('sa'))
    detail_meta = ' · '.join(filter(None, [adjustment_name, unit, meta['code'], f"Series available: {_iso(meta['first_period'])} to {_iso(meta['last_period'])}"]))
    st.markdown(f'<div class="macros-detail"><div class="macros-detail-title" role="heading" aria-level="2">{escape(card_title(meta))}</div>'
                f'<div class="macros-detail-meta">{escape(detail_meta)}</div></div>', unsafe_allow_html=True)
    scripts = st.container(key=KEY+'scripts')  # held off-screen so the script frames take no space
    click = st.session_state.pop(KEY+'scroll', None)
    if click:
        # Bring the opened series into view once per card click; the counter makes each click a new script.
        with scripts:
            components.html(f"<script>/*{click}*/const d=parent.document.querySelector('.macros-detail');"
                            "if(d)d.scrollIntoView({behavior:parent.matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth',block:'start'});</script>", height=0)
    try:
        with st.spinner('Loading selected series…'):
            payload = service.history(source, detail_id, version=version)
    except Exception as exc:
        log_structured_error(exc, page='macros', component='main', operation='load_history', context=f'{source}/{detail_id}')
        st.error('The selected history could not be loaded. Retry the connection.')
        return
    points = pd.DataFrame(payload['points'])
    if points.empty:
        st.info('This series has no observations.')
        return
    points['date'] = pd.to_datetime(points['date'])
    freqs = sorted(dict.fromkeys(points['frequency']), key=service.fineness)
    # Keys follow the card, not the adjustment, so switching SA/NSA keeps the frequency and months where both have them.
    slots = iter(st.columns(4))
    freq_key = f'{KEY}freq_{source}_{series_id}'
    keep_choice(freq_key, freqs)
    frequency = next(slots).selectbox('Frequency', freqs, format_func=lambda f: FREQUENCIES.get(f, f), key=freq_key)
    if twin:
        next(slots).selectbox('Adjustment', [1, 0], format_func=ADJUSTMENTS.get, key=adjust_key)
    elif meta.get('sa') in ADJUSTMENTS:  # stored one way only: shown, not offered (as Key Stats does with Period Type)
        next(slots).selectbox('Adjustment', [meta['sa']], format_func=ADJUSTMENTS.get, disabled=True, key=adjust_key + '_only')
    shown = points[points.frequency == frequency]
    # As on Key Stats: start and end are stored months, shown as "October 2026". Opens on the last two years.
    months = sorted(shown.date.dt.strftime('%Y-%m').unique())
    scope = f'{source}_{series_id}_{frequency}'
    for key in (f'{KEY}start_{scope}', f'{KEY}end_{scope}'):
        keep_choice(key, months)
    first = next(slots).selectbox('Start date', months, index=opening_start(months, frequency), format_func=month_label, key=f'{KEY}start_{scope}')
    last = next(slots).selectbox('End date', months, index=len(months) - 1, format_func=month_label, key=f'{KEY}end_{scope}')
    if first > last:
        st.error('Start date must be before end date')
        return
    start = end = None
    if (first, last) != (months[0], months[-1]):
        start, end = date.fromisoformat(first + '-01'), pd.Period(last, 'M').end_time.date()
        shown = shown[(shown.date.dt.date >= start) & (shown.date.dt.date <= end)]
    if shown.empty:
        st.info('No observations match this frequency and date range.')
        return
    numeric = shown.dropna(subset=['value']).sort_values('date')
    rate = meta.get('unit_kind') in ('rate', 'ratio')
    ycol, pcol = ('yoy_diff', 'pop_diff') if rate else ('yoy_pct', 'pop_pct')
    if 'published_pct' in shown and shown['published_pct'].notna().any():
        pcol = 'published_pct'
    pop_name = {'M':'Month-on-month','Q':'Quarter-on-quarter','A':'Annual change','S':'Half-year change'}.get(frequency,'Prior-period change')
    if numeric.empty:
        st.info('Values are withheld for this selection. Source flags remain available below.')
    else:
        latest = numeric.iloc[-1]
        growth_unit = ' percentage points' if meta.get('unit_kind') == 'rate' else ' ratio points' if rate else '%'
        with st.container(key=KEY+'kpis'):
            k1, k2, k3 = st.columns(3)
            k1.metric('Latest value', number(latest.value))
            def growth(column):
                value = latest.get(column)
                if pd.isna(value):
                    return '—'
                value = round(value, 2) + 0.0  # + 0.0 turns -0.0 into 0.0
                return f'{value:{"+" if value else ""},.2f}{growth_unit}'
            k2.metric('Year-on-year', growth(ycol))
            k3.metric(pop_name + (' (as published)' if pcol == 'published_pct' else ''), growth(pcol))
        # One tick, one dot and one printed value per stored period. A calendar axis drew days between monthly
        # values (Sep 6, Sep 13, …) that do not exist.
        series = shown.sort_values('date')
        periods = [period_label(d, frequency) for d in series.date]
        values = [number(v) if pd.notna(v) else '' for v in series.value]
        # Each period gets a fixed width that fits its printed value, so a longer range widens the chart and it
        # scrolls sideways instead of squeezing the values together.
        # ponytail: one SVG point per period; fine for the stored M/Q/S/A series, a daily series would want a cap.
        step = max(44, 6 * max(map(len, values)) + 8)
        chart_width = len(periods) * step + 80
        hint = ' · Scroll the chart sideways for earlier values' if chart_width > 1280 else ''  # 1280 = desktop content width
        st.caption(f"{period_label(latest.date, frequency)} · {SOURCES[source]} · {unit}{hint}")
        low, high = numeric.value.min(), numeric.value.max()
        span = (high - low) or abs(high) * 0.02 or 1
        fig = go.Figure(go.Scatter(
            x=periods, y=series.value, mode='lines+markers+text', text=values, textposition=label_sides(list(series.value)),
            textfont=dict(size=11, color=INK, shadow='1px 1px 2px #fff, -1px -1px 2px #fff, 1px -1px 2px #fff, -1px 1px 2px #fff'), cliponaxis=False,
            line=dict(color=RED, width=2), marker=dict(color=RED, size=7), hovertemplate='%{y:,.4~f}<extra></extra>'))
        fig.update_layout(height=340,margin=dict(l=0,r=16,t=24,b=0),paper_bgcolor='white',plot_bgcolor='white',showlegend=False,hovermode='x unified',
                          font=dict(family='Roboto, Arial',color='#526174'),
                          yaxis=dict(title=unit, gridcolor='#edf0f4', zeroline=False, range=[low - span * 0.2, high + span * 0.3]),
                          xaxis=dict(type='category', showgrid=False, range=[-0.5, len(periods) - 0.5], tickmode='array',
                                     tickvals=periods, ticktext=['<br>'.join(p.rsplit(' ', 1)) for p in periods]))
        with st.container(key=KEY+'chart_scroll'):
            # Streamlit sizes the plot from its element container, so that is what gets the minimum width.
            st.markdown(f'<style>.st-key-macros_chart_scroll [data-testid="stElementContainer"]:has([data-testid="stPlotlyChart"]){{min-width:{chart_width}px}}</style>', unsafe_allow_html=True)
            st.plotly_chart(fig, width='stretch', key=KEY+'chart')
        with scripts:  # open the chart on the newest values; reruns for a new series, adjustment or range
            components.html(f"<script>/*{detail_id}{scope}{first}{last}*/let n=0;(function end(){{const b=parent.document.querySelector('.st-key-macros_chart_scroll');"
                            "if(b&&b.scrollWidth>b.clientWidth+1){b.scrollLeft=b.scrollWidth}else if(n++<50){setTimeout(end,100)}})();</script>", height=0)
    st.markdown('<div class="macros-section"><span class="macros-section-title">Historical data</span>'
                '<span class="macros-section-note">Newest first, for the chosen months. Excel keeps every stored frequency of this series within those months.</span></div>', unsafe_allow_html=True)
    cols=[c for c in ['date','frequency','value',ycol,pcol] if c in shown]
    if 'flags' in shown and shown['flags'].notna().any():
        cols.append('flags')
    table=shown[cols].sort_values('date',ascending=False).copy()
    table['date']=table.date.dt.strftime('%Y-%m-%d')
    table['frequency']=table.frequency.map(lambda f: FREQUENCIES.get(f, f))
    labels={'date':'Period','frequency':'Frequency','value':'Value','yoy_pct':'Year-on-year (%)','pop_pct':f'{pop_name} (%)','published_pct':f'{pop_name} (%, as published)','yoy_diff':'Year-on-year difference','pop_diff':f'{pop_name} difference','flags':'Source flags'}
    st.dataframe(table, column_config={
        'date':st.column_config.TextColumn('Period'),
        'frequency':st.column_config.TextColumn('Frequency'),
        'flags':st.column_config.TextColumn('Source flags'),
        **{c:st.column_config.NumberColumn(labels[c],format='localized' if c=='value' else '%.2f') for c in cols if c not in ('date','frequency','flags')},
    }, hide_index=True,width="stretch",height=320)
    selection=(source,dataset,detail_id,str(start),str(end))
    if st.button('Prepare selected series Excel',type='primary',key=KEY+'prepare'):
        try:
            job=service.export_worker().submit(source,dataset,detail_id,start,end,payload.get('companions',()))
            st.session_state[KEY+'excel_job']=(selection,job)
        except Exception as exc:
            st.error(str(exc))
    saved=st.session_state.get(KEY+'excel_job')
    if saved and saved[0]==selection:
        current=service.export_worker().get(saved[1])
        running=bool(current and current['status'] in ('queued','running'))
        @st.fragment(run_every='1s' if running else None)
        def progress():
            _render_export(saved[1],selection)
            now=service.export_worker().get(saved[1])
            if running and now and now['status'] in ('ready','failed'):
                st.rerun()
        progress()
    render_coresight_footer(full_width=True, stick_to_bottom=True)


main()
