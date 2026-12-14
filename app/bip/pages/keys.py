"""/keys (admins): API keys belong to BIP's API (FastAPI, web/app/keys/page.tsx), which this Streamlit app does not
serve, so the page says so instead of listing keys."""
import streamlit as st

from bip import legacy, ui

ui.page_title("API keys", "A key lets a program or an MCP client use the API as you.")
if legacy.admins_only():
    st.html('<p class="bip-keys__note">API keys are not part of the Streamlit app: they belong to BIP’s own API, '
            'which this app does not serve.</p>'
            '<style>.bip-keys__note { font-size: var(--cs-type-size-2); color: var(--cs-color-text-secondary); }</style>')
