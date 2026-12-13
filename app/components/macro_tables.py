"""Macro Data's table views (app/pages/macros.py main → render_view): Retail inflation, Goods imports and BEA tables.

Each shows lines × periods the way BEA's interactive tables do: a Table / Chart switch, picking a table row opens its
chart, and Modify-style choices for units (millions or billions), frequency and dates. The numbers come from
macros/retail_calcs.py (reproducing the analysts' workbooks) and the stored BEA tables, through data/macros_service.py.
"""
from datetime import date

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from data import macros_service as service
from utils.server_logger import log_structured_error

KEY = 'macros_view_'
RED, INK, MUTED, BLUE = '#D62E2F', '#2D2A29', '#6B7280', '#2563EB'
FREQUENCIES = {'M': 'Monthly', 'Q': 'Quarterly', 'A': 'Annual'}
# How many periods a table opens on, as BEA's tables do: about a year of months, two years of quarters, ten years.
OPENING = {'M': 13, 'Q': 8, 'A': 10}
UNIT_SCALES = {'Millions of dollars': 1, 'Billions of dollars': 1000}
INDENT = ' '


def segments(label, options, key, **kwargs):
    """A segmented control that stays on its choice: clicking the chosen segment again would otherwise clear it."""
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    previous = st.session_state[key]

    def keep():
        if st.session_state[key] is None:
            st.session_state[key] = previous

    return st.segmented_control(label, options, key=key, on_change=keep, **kwargs) or previous


def period_label(iso, frequency):
    moment = date.fromisoformat(iso[:10])
    if frequency == 'Q':
        return f'{moment.year} Q{(moment.month - 1) // 3 + 1}'
    return str(moment.year) if frequency == 'A' else moment.strftime('%b %Y')


def choose_periods(key, periods, frequency):
    """Start and end selectboxes over `periods` (ISO dates, oldest first); returns the chosen slice."""
    if not periods:
        return []
    left, right = st.columns(2)
    labels = {p: period_label(p, frequency) for p in periods}
    for name in ('start', 'end'):
        if st.session_state.get(f'{key}_{name}') not in periods:
            st.session_state.pop(f'{key}_{name}', None)
    first = left.selectbox('Start', periods, index=max(0, len(periods) - OPENING.get(frequency, 13)),
                           format_func=labels.get, key=f'{key}_start')
    last = right.selectbox('End', periods, index=len(periods) - 1, format_func=labels.get, key=f'{key}_end')
    if first > last:
        first, last = last, first
    return [p for p in periods if first <= p <= last]


def table_view(key, rows, periods, frequency, value_name, decimals=1):
    """Lines × periods with a Table / Chart switch. Picking a row in the table opens that line's chart.

    rows: [{'label', 'values': {iso: value}, 'indent': 0, 'unit': ''}], already scaled to the chosen units."""
    show_key, line_key, count_key = f'{key}_show', f'{key}_line', f'{key}_picks'
    # Each pick gets a fresh table widget, so coming back to Table starts with no row selected (a selection
    # cannot be cleared through session state).
    table_key = f"{key}_table_{st.session_state.get(count_key, 0)}"
    labels = [r['label'] for r in rows]
    if st.session_state.get(line_key) not in labels:
        st.session_state.pop(line_key, None)

    def open_chart():  # runs before the next run draws any widget, so it may set the switch and the line
        chosen = st.session_state[table_key].selection.rows
        if chosen:
            st.session_state[line_key] = labels[chosen[0]]
            st.session_state[show_key] = 'Chart'
            st.session_state[count_key] = st.session_state.get(count_key, 0) + 1

    show = segments('Show', ['Table', 'Chart'], show_key, label_visibility='collapsed')
    columns = [period_label(p, frequency) for p in periods]
    has_units = any(r.get('unit') for r in rows)
    if show == 'Table':
        frame = pd.DataFrame([{'Line': INDENT * r.get('indent', 0) + r['label'], **({'Units': r.get('unit', '')} if has_units else {}),
                               **{c: None if r['values'].get(p) is None else round(r['values'][p], decimals)
                                  for c, p in zip(columns, periods)}} for r in rows])
        st.caption(f'{value_name} · Select a row to chart that line')
        # As on BEA's tables: picking a line switches to its chart.
        st.dataframe(frame, hide_index=True, width='stretch', height=min(38 + 35 * len(rows), 640),
                     on_select=open_chart, selection_mode='single-row', key=table_key,
                     column_config={'Line': st.column_config.TextColumn('Line', pinned=True, width='large'),
                                    **{c: st.column_config.NumberColumn(c, format='localized') for c in columns}})
        return
    label = st.selectbox('Line', labels, key=line_key)
    row = rows[labels.index(label)]
    values = [row['values'].get(p) for p in periods]
    fig = go.Figure(go.Scatter(x=columns, y=values, mode='lines+markers', line=dict(color=RED, width=2),
                               marker=dict(color=RED, size=6), connectgaps=False,
                               hovertemplate=f'%{{x}}: %{{y:,.{decimals}f}}<extra></extra>'))
    fig.update_layout(height=360, margin=dict(l=0, r=16, t=24, b=0), paper_bgcolor='white', plot_bgcolor='white',
                      showlegend=False, font=dict(family='Roboto, Arial', color='#526174'),
                      yaxis=dict(title=row.get('unit') or value_name, gridcolor='#edf0f4', zeroline=False),
                      xaxis=dict(type='category', showgrid=False))
    st.plotly_chart(fig, width='stretch', key=f'{key}_chart')
    if any(v is None for v in values):
        st.caption('Gaps are periods with no published value.')


def signature(datasets, source, code):
    return next((r.get('content_signature') for r in datasets if r['source'] == source and r['code'] == code), None)


def release_note(datasets, source, code, release_date):
    info = next((r for r in datasets if r['source'] == source and r['code'] == code), {})
    released, upcoming = release_date(info.get('released_at')), release_date(info.get('next_release_at'), with_time=True)
    return f"Latest data released on {released or '—'} · " + (f'Next data release on {upcoming}' if upcoming else 'Next release not yet scheduled')


def render_retail_inflation(datasets, release_date):
    months = service.retail_inflation(version=signature(datasets, 'bls', 'cu'))
    if not months:
        st.info('No CPI data is loaded yet.')
        return
    known = [m for m in months if m['headline'] is not None]
    latest = known[-1]
    month = latest['period'].strftime('%B %Y')
    k1, k2, k3 = st.columns(3)
    k1.metric(f'Retail-specific inflation, {month}', f"{latest['headline']:.1f}%",
              help='Coresight estimate: 12-month CPI changes of retail categories weighted by their share of retail sales')
    k2.metric(f'Total CPI, {month}', '—' if latest['all_items'] is None else f"{latest['all_items']:.1f}%")
    gap = None if latest['all_items'] is None else latest['headline'] - latest['all_items']
    k3.metric('Retail vs total CPI', '—' if gap is None else f'{gap:+.1f} pts')
    periods = [m['period'].isoformat() for m in months]
    fig = go.Figure([go.Scatter(x=[period_label(p, 'M') for p in periods], y=[m[field] for m in months], name=name,
                                mode='lines', line=dict(color=color, width=2), connectgaps=False,
                                hovertemplate='%{x}: %{y:.1f}%<extra>' + name + '</extra>')
                     for field, name, color in (('headline', 'Retail-specific inflation (Coresight est.)', RED),
                                                ('all_items', 'Total CPI', BLUE))])
    fig.update_layout(height=320, margin=dict(l=0, r=16, t=24, b=0), paper_bgcolor='white', plot_bgcolor='white',
                      legend=dict(orientation='h', y=1.12, x=0), font=dict(family='Roboto, Arial', color='#526174'),
                      yaxis=dict(title='12-month change (%)', gridcolor='#edf0f4', zeroline=True, zerolinecolor='#d9dde3'),
                      xaxis=dict(type='category', showgrid=False))
    st.plotly_chart(fig, width='stretch', key=KEY + 'retail_trend')
    missing = [m['period'].strftime('%b %Y') for m in months if m['headline'] is None]
    st.caption('BLS CPI-U, U.S. city average, not seasonally adjusted, 12-month changes · weights: each category\'s share '
               'of retail sales (the analysts\' "Categories vs. Retail" tab) · ' + release_note(datasets, 'bls', 'cu', release_date)
               + (f" · No estimate for {', '.join(missing)}: BLS published no October 2025 CPI, so neither it nor"
                  " October 2026 has a 12-month change" if missing else ''))
    measure = segments('Measure', ['12-month change (%)', 'Contribution (pts)'], KEY + 'retail_measure')
    field = 'change' if measure.startswith('12') else 'contribution'
    rows = [{'label': r['category'], 'values': {}} for r in months[-1]['rows']]
    for m, iso in zip(months, periods):
        for row, item in zip(rows, m['rows']):
            row['values'][iso] = item[field]
    rows.append({'label': 'Retail-specific inflation (Coresight est.)', 'values': {p: m['headline'] for m, p in zip(months, periods)}})
    if field == 'change':
        rows.append({'label': 'Total CPI', 'values': {p: m['all_items'] for m, p in zip(months, periods)}})
    shown = choose_periods(KEY + 'retail', periods, 'M')
    table_view(KEY + 'retail', rows, shown, 'M', measure, decimals=2 if field == 'contribution' else 1)
    rules = sorted({(m['period'].year, m['weight_year'], m['video_rule'], m['rules_carried_forward']) for m in months})
    st.caption('Weights by year: ' + '; '.join(f"{y}: {w} shares{', video & audio averaged with IT' if v == 'average' else ''}"
                                               f"{' (carried forward)' if c else ''}" for y, w, v, c in rules)
               + ' · Reproduces the analysts\' workbook; the method is under analyst review.')


def render_imports(datasets, release_date):
    lines = service.imports(version=signature(datasets, 'census', 'FT900'))
    if not lines:
        st.info('No FT-900 trade data is loaded yet.')
        return
    groups = [r['category'] for r in lines if r['level'] == 1]
    c1, c2, c3 = st.columns([3, 2, 2])
    group = c1.selectbox('End-use group', ['All groups', *groups], key=KEY + 'imports_group')
    measure = c2.selectbox('Measure', ['Value', 'Year-on-year (%)', 'Change on two years earlier (%)'], key=KEY + 'imports_measure')
    unit = c3.selectbox('Units', list(UNIT_SCALES), key=KEY + 'imports_units', disabled=measure != 'Value')
    # All groups: the totals and the six end-use groups; one group: the totals, that group and its commodity lines.
    chosen = [r for r in lines if r['level'] == 0 or (r['level'] == 1 if group == 'All groups' else r['group'] == group)]
    periods = sorted({p.isoformat() for r in lines for p in r['values']})
    years = {'Year-on-year (%)': 1, 'Change on two years earlier (%)': 2}.get(measure)
    rows = []
    for r in chosen:
        values = r['values'] if not years else {p: (None if v is None else 100 * v) for p, v in service.retail_calcs.change_on_earlier(r['values'], years).items()}
        scale = UNIT_SCALES[unit] if not years else 1
        rows.append({'label': r['category'], 'indent': r['level'],
                     'values': {p.isoformat(): (None if v is None else v / scale) for p, v in values.items()}})
    st.caption(f'US Census FT-900, Exhibit 8: imports of goods by end-use category and commodity, seasonally adjusted · '
               + release_note(datasets, 'census', 'FT900', release_date)
               + (' · Choose an end-use group to see its commodity lines' if group == 'All groups' else ''))
    shown = choose_periods(KEY + 'imports', periods, 'M')
    value_name = unit if not years else measure
    table_view(KEY + 'imports', rows, shown, 'M', value_name, decimals=1 if years or unit != 'Millions of dollars' else 0)
    st.caption('Totals and end-use groups carry Census\'s later revisions; commodity lines are as first revised. '
               'A blank change means the earlier value is missing or zero ("(-)" in the release).')


def render_bea_table(datasets, release_date):
    version = signature(datasets, 'bea', 'NIPA')
    tables = service.bea_tables(version=version)
    if not tables:
        st.info('No BEA tables are loaded yet.')
        return
    ids = [t['id'] for t in tables]
    titles = {t['id']: t['title'] for t in tables}
    if st.session_state.get(KEY + 'bea_table') not in ids:
        st.session_state[KEY + 'bea_table'] = 'T20600' if 'T20600' in ids else ids[0]   # the table the research team linked
    c1, c2, c3 = st.columns([5, 2, 2])
    table_id = c1.selectbox('Table', ids, format_func=titles.get, key=KEY + 'bea_table')
    lines = service.bea_table(table_id, version=version)
    if not lines:
        st.info('This table has no stored values.')
        return
    stored = [f for f in 'MQA' if any(f in line['values'] for line in lines)]
    frequency = c2.selectbox('Frequency', stored, format_func=FREQUENCIES.get, key=f'{KEY}bea_freq_{table_id}')
    unit = c3.selectbox('Units', list(UNIT_SCALES), index=1, key=KEY + 'bea_units',
                        help='Dollar lines only; rates, indexes, chained-dollar and per-capita lines keep their own units')
    rows = []
    for line in lines:
        values = line['values'].get(frequency, {})
        millions = line['scale'] == 'millions' and 'Chained' not in line['title']
        scale = UNIT_SCALES[unit] if millions else 1
        rows.append({'label': f"{line['line']}. {line['title']}", 'unit': unit if millions else (line['unit'] or line['scale'] or ''),
                     'values': {p: (None if v is None else v / scale) for p, v in values.items()}})
    periods = sorted({p for r in rows for p in r['values']})
    st.caption(f'Bureau of Economic Analysis, {titles[table_id]} · ' + release_note(datasets, 'bea', 'NIPA', release_date))
    shown = choose_periods(f'{KEY}bea_{table_id}_{frequency}', periods, frequency)
    table_view(f'{KEY}bea_{table_id}', rows, shown, frequency, unit, decimals=1)


VIEWS = {'Retail inflation': render_retail_inflation, 'Goods imports': render_imports, 'BEA tables': render_bea_table}


def render_view(view, datasets, release_date):
    """Draw one of the table views; a failed read shows an error instead of breaking the page."""
    try:
        with st.spinner(f'Loading {view.lower()}…'):
            VIEWS[view](datasets, release_date)
    except Exception as exc:
        log_structured_error(exc, page='macros', component='macro_tables.render_view', operation='render_view', context=view)
        st.error(f'{view} could not be loaded. Check the staging warehouse connection and retry.')
