"""/market-data: the Market data dashboard (app/pages/market_data.py, every feature) inside the shell, as Next.js
MarketData.tsx (web/src/components/legacy-market.css): the company picker line under the page title, text tabs with
the red underline on the current one, the page's tables and charts on the design tokens."""
from bip import tools, ui

CSS = """
/* md.css's colour variables (the statement tables' first column, header and totals) on the tokens, as MarketData.tsx tokenSheet */
{page} { --white: var(--pv-card); --light-grey: var(--pv-canvas); --black: var(--cs-color-text-primary); --dark-grey: var(--cs-color-text-secondary);
  --border-light: var(--cs-color-border-subtle); --border-medium: var(--cs-color-border-subtle); }
{page} .row-grey-separator td { border-bottom-color: var(--cs-color-border-strong) !important; }
{page} .company-header-section { padding: 0 !important; margin: 0 0 var(--cs-space-5) !important; align-items: center !important; }
{page} .company-header-section .section-title { display: none !important; }
{page} .company-name-dropdown { color: var(--cs-color-text-primary) !important; }
{page} .company-documents-btn { background: var(--cs-color-brand-red) !important; color: #fff !important; }
{page} .company-documents-btn:hover { background: var(--cs-color-red-10) !important; }
/* tabs (components/toolbar.py render_tabs): one row of text tabs, the current one underlined in red */
{page} [data-testid="stHorizontalBlock"]:has(.st-key-tab_key_stats, .st-key-tab_company_profile) { gap: var(--cs-space-5) !important; flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; padding-top: 10px; margin-top: -10px; }
{page} [data-testid="stHorizontalBlock"]:has(.st-key-tab_key_stats, .st-key-tab_company_profile) > [data-testid="stColumn"] { flex: 0 0 auto !important; width: auto !important; min-width: 0 !important; }
{page} [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] [class*="st-key-tab_"] button[kind="tertiary"] {
  min-height: 42px; padding: 0 2px; border: 0 !important; border-radius: 0; background: transparent !important; box-shadow: none !important; color: var(--cs-color-text-secondary) !important; }
{page} [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] [class*="st-key-tab_"] button[kind="tertiary"]:hover { color: var(--cs-color-text-primary) !important; }
{page} [class*="st-key-tab_"] button[kind="tertiary"] p { white-space: nowrap; font-size: var(--cs-type-size-3); }
{page} [data-testid="stMarkdownContainer"] div[style*="border-bottom: 2px solid"][style*="height: 42px"] {
  color: var(--cs-color-text-primary) !important; font-weight: 500 !important; font-size: var(--cs-type-size-3) !important; border-bottom-color: var(--cs-color-brand-red) !important; padding: 0 2px; }
{page} .tabs-hr-wrapper hr { border-top: 1px solid var(--cs-color-border-subtle) !important; }
/* the "Testing in Progress" row above the tabs: drawn on the Forecasting tab itself, so the tabs can take their own widths */
{page} [data-testid="stHorizontalBlock"]:has(div[style*="-14px"]):not(:has(button)) { display: none !important; }
{page} .st-key-tab_forecasting button { position: relative; overflow: visible; }
{page} .st-key-tab_forecasting button::before { content: "Testing in Progress"; position: absolute; top: -8px; left: 50%; transform: translateX(-50%);
  white-space: nowrap; font-size: 9px; font-weight: 700; letter-spacing: .3px; color: var(--cs-color-red-11); }
/* narrow main column (up to 1366 wide): wide tables scroll inside their box; the stock quote stacks above its chart */
{page} :has(> table.comp-table) { overflow-x: auto !important; }
@media (max-width: 1365px) {
  {page} [data-testid="stHorizontalBlock"]:has(.sq-table-box) { flex-direction: column; }
  {page} [data-testid="stHorizontalBlock"]:has(.sq-table-box) > [data-testid="stColumn"] { width: 100% !important; flex: 1 1 auto !important; }
}
"""

ui.page_title("Market data", "Statements, ratios, estimates and the stock quote for one company")
tools.run("market_data", CSS)
