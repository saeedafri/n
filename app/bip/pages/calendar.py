"""/calendar: the Calendar page (app/pages/calendar.py, every feature) inside the shell, as Next.js Calendar.tsx with
web/src/sector/legacy.css (the published calendar CSS recoloured with the design tokens, both themes)."""
import streamlit as st

from bip import tools, ui

# legacy.css "Calendar, both themes" on the Streamlit page's own markup; the grid is FullCalendar in an iframe (FRAME)
CSS = """
{page} { --muted: var(--cs-color-text-secondary); }
{page} .st-key-ec_cal_card { background: transparent !important; padding-top: 8px !important; }
{page} .st-key-ec_cal_card::before { display: none !important; }
{page} .st-key-ec_cal_card iframe { background: var(--pv-card) !important; border-color: var(--cs-color-border-subtle) !important; box-shadow: var(--cs-color-elevation-1) !important; color-scheme: normal; }
{page} :is(.ec-cal-toolbar-title, .ec-cal-stats b, .ec-detail-title, .ec-detail-val, .ec-ym-name, .ec-year-foot b) { color: var(--cs-color-text-primary) !important; }
{page} :is(.cal-caption, .ec-filter-label, .ec-event-count, .ec-no-data, .ec-detail-sub, .ec-detail-key, .ec-filter-section-label, .ec-filter-hint,
  .ec-cal-stats, .ec-cal-stat-lbl, .ec-cal-legend, .ec-ym-wk span, .ec-ym-daynum, .ec-ym-more, .ec-year-foot) { color: var(--muted) !important; }
{page} div[data-testid="stSelectbox"] label p, {page} [data-testid="stExpander"] summary p { color: var(--muted) !important; }
{page} .ec-vdiv { background: var(--cs-color-border-subtle) !important; }
{page} .stButton button { background: var(--pv-card); border-color: var(--cs-color-border); color: var(--cs-color-text-primary); }
{page} .stButton button:hover { border-color: var(--cs-color-border-strong-hover); color: var(--cs-color-text-primary); }
{page} :is(.st-key-ec_filters_toggle button[kind="secondary"], .st-key-ec_cal_prev button, .st-key-ec_cal_next button, .st-key-ec_open_email_alerts button) {
  background: var(--pv-card) !important; border-color: var(--cs-color-border) !important; color: var(--muted) !important; }
{page} :is(.st-key-ec_filters_toggle button[kind="primary"], .st-key-ec_filters_toggle button[kind="secondary"] .stMarkdownBadge, .ec-fbadge) {
  background: var(--cs-color-action-neutral) !important; border-color: var(--cs-color-action-neutral) !important; color: var(--cs-color-action-neutral-text) !important; }
{page} .st-key-ec_filters_toggle button[kind="primary"] .stMarkdownBadge { background: var(--cs-color-action-neutral-text) !important; color: var(--cs-color-action-neutral) !important; }
{page} :is(div[class*="st-key-ec_chip_q_"] button, .ec-yf-q, .ec-ym-badge) { background: var(--cs-color-neutral-3) !important; color: var(--cs-color-neutral-11) !important; border-color: transparent !important; }
{page} .st-key-ec_reset_filters button { background: transparent !important; color: var(--muted) !important; }
{page} .st-key-ec_view_switch { background: var(--cs-color-surface-selected) !important; }
{page} div[class*="st-key-ec_view_"] button[kind="secondary"] { background: transparent !important; color: var(--muted) !important; border-color: transparent !important; }
{page} div[class*="st-key-ec_view_"] button[kind="primary"] { background: var(--pv-card) !important; color: var(--cs-color-text-primary) !important; box-shadow: var(--cs-color-elevation-1) !important; border-color: transparent !important; }
{page} :is(div[class*="st-key-ec_exp_type_"], div[class*="st-key-ec_exp_q_"]) button[kind="secondary"] { background: var(--pv-canvas) !important; color: var(--muted) !important; }
{page} div[class*="st-key-ec_exp_type_"] button[kind="secondary"]::before { background: var(--cs-color-neutral-7) !important; }
{page} div[class*="st-key-ec_exp_q_"] button[kind="primary"] { background: var(--cs-color-neutral-3) !important; box-shadow: inset 0 0 0 1px var(--cs-color-neutral-7) !important; color: var(--cs-color-text-primary) !important; }
{page} :is(.cal-grid, .st-key-ec_filter_expand, .ec-detail-card, .ec-ym-card) { background: var(--pv-card) !important; border-color: var(--cs-color-border-subtle) !important; }
{page} :is(.cal-grid, .st-key-ec_filter_expand, .ec-detail-card) { box-shadow: var(--cs-color-elevation-1) !important; }
{page} :is(.cal-exp-col, .ec-detail-row, .ec-ym-head, .ec-ym-day, .st-key-ec_filter_expand [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]) { border-color: var(--cs-color-border-subtle) !important; }
{page} .ec-ym-head { background: var(--pv-canvas) !important; }
{page} .ec-ym-day.today .ec-ym-daynum { color: var(--cs-color-red-11) !important; }
{page} :is(.ec-ym-card.cur, .ec-ym-day.today) { border-color: var(--cs-color-brand-red) !important; }
{page} :is(.st-key-ec_chip_type_earnings button, .st-key-ec_exp_type_earnings button[kind="primary"]) { --ink2: var(--cs-color-blue-12); --tint: var(--cs-color-blue-3); --bar: var(--cs-color-blue-8); }
{page} :is(.st-key-ec_chip_type_ipo button, .st-key-ec_exp_type_ipo button[kind="primary"]) { --ink2: var(--cs-color-green-12); --tint: var(--cs-color-green-3); --bar: var(--cs-color-green-8); }
{page} :is(.st-key-ec_chip_type_ma button, .st-key-ec_exp_type_ma button[kind="primary"]) { --ink2: var(--cs-color-purple-12); --tint: var(--cs-color-purple-3); --bar: var(--cs-color-purple-8); }
{page} :is(.st-key-ec_chip_type_delisted button, .st-key-ec_exp_type_delisted button[kind="primary"]) { --ink2: var(--cs-color-red-12); --tint: var(--cs-color-red-3); --bar: var(--cs-color-brand-red); }
{page} :is(div[class*="st-key-ec_chip_type_"] button, div[class*="st-key-ec_exp_type_"] button[kind="primary"]) { background: var(--tint) !important; color: var(--ink2) !important; border-color: transparent !important; }
{page} :is(div[class*="st-key-ec_chip_type_"] button, div[class*="st-key-ec_exp_type_"] button[kind="primary"])::before { background: var(--bar) !important; }
{page} .ec-ym-evtk[style*="38BDF8" i], {page} .ec-ym-evtk[style*="blue"] { color: var(--cs-color-blue-11) !important; }
{page} .ec-ym-evtk[style*="6EE7B7" i], {page} .ec-ym-evtk[style*="green"] { color: var(--cs-color-green-11) !important; }
{page} .ec-ym-evtk[style*="C4B5FD" i], {page} .ec-ym-evtk[style*="purple"] { color: var(--cs-color-purple-11) !important; }
{page} .ec-ym-evtk[style*="D62E2F" i], {page} .ec-ym-evtk[style*="red"] { color: var(--cs-color-red-11) !important; }
{page} .ec-detail-card a { color: var(--cs-color-link) !important; }
{page} .ec-dot-earnings { background: var(--cs-color-blue-8) !important; }
{page} .ec-dot-ipo { background: var(--cs-color-green-8) !important; }
{page} .ec-dot-ma { background: var(--cs-color-purple-8) !important; }
{page} .ec-dot-delisted { background: var(--cs-color-brand-red) !important; }
{page} .st-key-ec_toolbar_row { flex-wrap: wrap !important; height: auto; row-gap: var(--cs-space-3); }
{page} .st-key-ec_view_switch { flex-wrap: nowrap !important; width: auto !important; flex-shrink: 0 !important; }
{page} div[class*="st-key-ec_view_"] button { padding-inline: 12px !important; }
{page} .st-key-ec_toolbar_right { flex-wrap: wrap; justify-content: flex-end; gap: var(--cs-space-3) var(--cs-space-6); min-width: 0; flex-shrink: 1 !important; }
"""

# inside the FullCalendar iframe (month, year and list views): legacy.css's .fc rules
FRAME = """
#bip-frame, #bip-frame .fc, #bip-frame .fc-popover { background: var(--pv-card) !important; border-color: var(--cs-color-border-subtle) !important; font-family: Inter, system-ui, sans-serif !important; }
#bip-frame .fc { --fc-border-color: var(--cs-color-border-subtle); --fc-page-bg-color: var(--pv-card); --fc-neutral-bg-color: var(--pv-canvas); --fc-list-event-hover-bg-color: var(--cs-color-surface-raised-hover); }
#bip-frame :is(.fc-daygrid-day, .fc-daygrid-day-frame, .fc-scrollgrid-section > td, .fc-list) { background: var(--pv-card) !important; }
#bip-frame :is(.fc-daygrid-day, .fc-list-table, .fc-theme-standard td, .fc-theme-standard th, .fc-scrollgrid) { border-color: var(--cs-color-border-subtle) !important; }
#bip-frame :is(.fc-theme-standard .fc-col-header-cell, .fc-popover-header, .fc-list-day-cushion, .fc-day-other .fc-daygrid-day-frame,
  .fc-daygrid-day.fc-day-sat:not(.fc-day-other) .fc-daygrid-day-frame, .fc-daygrid-day.fc-day-sun:not(.fc-day-other) .fc-daygrid-day-frame) { background: var(--pv-canvas) !important; }
#bip-frame :is(.fc-col-header-cell-cushion, .fc-col-header-cell.fc-day-sat .fc-col-header-cell-cushion, .fc-col-header-cell.fc-day-sun .fc-col-header-cell-cushion,
  .fc-daygrid-day-number, .fc-day-other .fc-daygrid-day-number, .fc-day-sat:not(.fc-day-other) .fc-daygrid-day-number,
  .fc-day-sun:not(.fc-day-other) .fc-daygrid-day-number, .fc-daygrid-more-link, .fc-list-event-time, .fc-multimonth-title, .fc-multimonth-header) { color: var(--cs-color-text-secondary) !important; }
#bip-frame :is(.fc-list-day-cushion, .fc-popover-header, .fc-list-event-title, .fc-list-day-text, .fc-list-day-side-text) { color: var(--cs-color-text-primary) !important; }
#bip-frame .fc-daygrid-day.fc-day-today { background: color-mix(in srgb, var(--cs-color-brand-red) 6%, transparent) !important; box-shadow: inset 0 2px 0 0 var(--cs-color-brand-red) !important; }
#bip-frame .fc-daygrid-day.fc-day-today .fc-daygrid-day-number { color: var(--cs-color-red-11) !important; }
#bip-frame .fc-list-event:hover td { background: var(--cs-color-surface-raised-hover) !important; }
#bip-frame :is(.fc-event.ec-type-earnings, .fc-list-event.ec-type-earnings) { --ink: var(--cs-color-blue-11); --ink2: var(--cs-color-blue-12); --tint: var(--cs-color-blue-3); --bar: var(--cs-color-blue-8); }
#bip-frame :is(.fc-event.ec-type-ipo, .fc-list-event.ec-type-ipo) { --ink: var(--cs-color-green-11); --ink2: var(--cs-color-green-12); --tint: var(--cs-color-green-3); --bar: var(--cs-color-green-8); }
#bip-frame :is(.fc-event.ec-type-ma, .fc-list-event.ec-type-ma) { --ink: var(--cs-color-purple-11); --ink2: var(--cs-color-purple-12); --tint: var(--cs-color-purple-3); --bar: var(--cs-color-purple-8); }
#bip-frame :is(.fc-event.ec-type-delisted, .fc-list-event.ec-type-delisted) { --ink: var(--cs-color-red-11); --ink2: var(--cs-color-red-12); --tint: var(--cs-color-red-3); --bar: var(--cs-color-brand-red); }
#bip-frame .fc-event[class*="ec-type-"] { background: var(--tint) !important; border-left-color: var(--bar) !important; }
#bip-frame .fc-list-event[class*="ec-type-"] { border-left-color: var(--bar) !important; }
#bip-frame .fc-event[class*="ec-type-"] .fc-event-title { color: var(--ink) !important; }
#bip-frame .fc-event[class*="ec-type-"] .fc-event-title::first-line { color: var(--ink2) !important; }
#bip-frame :is(.fc-event.ec-card .fc-event-title, .fc-list-event.ec-card .fc-list-event-title)::after { background: var(--cs-color-neutral-3) !important; color: var(--cs-color-neutral-11) !important; }
#bip-frame :is(.fc-event.ec-badge-ipo .fc-event-title, .fc-list-event.ec-badge-ipo .fc-list-event-title)::after { background: var(--cs-color-green-3) !important; color: var(--cs-color-green-11) !important; }
#bip-frame :is(.fc-event.ec-badge-ma .fc-event-title, .fc-list-event.ec-badge-ma .fc-list-event-title)::after { background: var(--cs-color-purple-3) !important; color: var(--cs-color-purple-11) !important; }
"""

ui.page_title("Calendar", "Earnings, IPOs, mergers and acquisitions, and delistings")
tools.run("calendar", CSS, {'iframe[title^="streamlit_calendar"]': FRAME})
# the classic header recorded the page it drew (navigation.render_header); calendar.py resets its filters whenever that
# is not "earnings_calendar" (a fresh visit), so with the header left out every click would reset them
st.session_state["_active_page"] = "earnings_calendar"
