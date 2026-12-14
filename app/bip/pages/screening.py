"""/screening: the Screening page (app/pages/screening.py, every feature) inside the shell, as Next.js Screening.tsx."""
import streamlit as st

from bip import tools, ui

TITLES = {"Companies": "Company screening", "Key Devs": "Key developments screening", "People": "People screening",
          "Equities": "Equity screening", "Fixed Income": "Fixed income screening", "Transactions": "Transaction screening",
          "Projects/Portfolios": "Project and portfolio screening"}

CSS = """
@media (min-width: 1280px) { {page} :is(.st-key-scr_wl_manage_btn, .st-key-scr_pal_browse_saved) button p { white-space: nowrap; } }
/* Saved Screenings sits in a narrow column: the button takes its text's width, right-aligned (Next.js fits it) */
{page} .st-key-scr_pal_browse_saved { display: flex; justify-content: flex-end; }
{page} .st-key-scr_pal_browse_saved button { width: max-content !important; min-width: max-content; padding-inline: var(--cs-space-3); }
/* Screen For wraps at narrow widths ([role] twice to outrank screening.py's own nowrap rule) */
{page} .stRadio div[role="radiogroup"][role] { flex-wrap: wrap !important; row-gap: var(--cs-space-3) !important; }
{page} .stButton button p { word-break: normal; overflow-wrap: normal; }
{page} [role="radiogroup"] label p { white-space: nowrap; }
/* below 1440 Edit / Manage, Show Results and Clear All sit in columns narrower than their labels with Streamlit's
   padding (Edit / Manage ran past its border, Show Results wrapped): one line, edge to edge, as Next.js shows them */
@media (max-width: 1439px) {
  {page} [data-testid="stColumn"]:not(:has(.st-key-scr_pal_browse_saved)) .stButton button { padding-inline: 2px !important; }
  {page} [data-testid="stColumn"] .stButton button p { white-space: nowrap; }
}
"""

# Next.js keeps the mode in the URL (Screening.tsx URL_MODE): ?mode= opens that mode; a switch rewrites it, and a
# coming-soon mode drops it
MODES = {"companies": "Companies", "keydevs": "Key Devs", "people": "People"}
state = st.session_state
link = ui.query("mode")
if link in MODES and state.get("scr-mode-link") != link:
    state["scr-mode-link"] = link
    state.scr_screen_for = state["scr-mode-shown"] = MODES[link]
    state.pop("scr_screen_for_radio", None)   # the radio takes it from scr_screen_for (index=); setting both made Streamlit warn

# the results grids (AG Grid, an iframe) on the tokens, so they follow the theme as Next.js's grid does
GRID = """
#bip-frame, #bip-frame [class*="ag-theme"] { background: var(--pv-card) !important;
  --ag-background-color: var(--pv-card); --ag-odd-row-background-color: var(--pv-card); --ag-foreground-color: var(--cs-color-text-primary);
  --ag-data-color: var(--cs-color-text-primary); --ag-secondary-foreground-color: var(--cs-color-text-secondary);
  --ag-header-background-color: var(--pv-canvas); --ag-header-foreground-color: var(--cs-color-text-secondary);
  --ag-border-color: var(--cs-color-border-subtle); --ag-row-border-color: var(--cs-color-border-subtle);
  --ag-row-hover-color: var(--cs-color-surface-raised-hover); --ag-selected-row-background-color: var(--cs-color-red-3);
  --ag-checkbox-background-color: var(--pv-card); --ag-checkbox-unchecked-color: var(--cs-color-border-strong);
  --ag-checkbox-checked-color: var(--cs-color-brand-red); --ag-input-border-color: var(--cs-color-border-strong);
  --ag-control-panel-background-color: var(--pv-card); --ag-menu-background-color: var(--pv-card); color: var(--cs-color-text-primary); }
#bip-frame :is(.ag-root-wrapper, .ag-row, .ag-row-odd, .ag-row-even, .ag-center-cols-viewport, .ag-body-viewport, .ag-popup, .ag-menu, .ag-filter, .ag-tooltip) {
  background-color: var(--pv-card) !important; color: var(--cs-color-text-primary) !important; border-color: var(--cs-color-border-subtle) !important; }
#bip-frame :is(.ag-header, .ag-header-row, .ag-header-cell, .ag-pinned-left-header) { background-color: var(--pv-canvas) !important; color: var(--cs-color-text-secondary) !important; border-color: var(--cs-color-border-subtle) !important; }
#bip-frame :is(.ag-cell, .ag-header-cell-text, .ag-cell-value) { color: var(--cs-color-text-primary) !important; }
#bip-frame .ag-cell:not(.ag-cell-focus) { border-top-color: transparent !important; border-bottom-color: transparent !important; border-left-color: transparent !important; }
#bip-frame .ag-row-hover, #bip-frame .ag-row:hover { background-color: var(--cs-color-surface-raised-hover) !important; }
#bip-frame .ag-row-selected { background-color: var(--cs-color-red-3) !important; }
#bip-frame .ag-cell a { color: var(--cs-color-link) !important; }
#bip-frame :is(input, .ag-input-field-input) { background: var(--cs-color-surface-page) !important; color: var(--cs-color-text-primary) !important; }
"""

ui.page_title("Screening", TITLES.get(state.get("scr_screen_for"), TITLES["Companies"]))
tools.run("screening", CSS, {'iframe[title="st_aggrid.AgGrid.agGrid"]': GRID})

mode = state.get("scr_screen_for", "Companies")
if state.get("scr-mode-shown", "Companies") != mode:
    state["scr-mode-shown"] = mode
    state["scr-mode-link"] = next((k for k, v in MODES.items() if v == mode), "")
    if state["scr-mode-link"]:
        st.query_params["mode"] = state["scr-mode-link"]
    else:
        st.query_params.pop("mode", None)
