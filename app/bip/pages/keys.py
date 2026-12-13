"""/keys (admins): list, create and revoke BIP API keys (web/app/keys/page.tsx), through the functions BIP's
/api/v1/keys route calls (api/signin.py create_key, list_keys, revoke_key: a state file, not the database). A new key is
shown once, with a copy button; the server keeps only its fingerprint."""
from html import escape

import streamlit as st

from bip import data, legacy, ui

ui.page_title("API keys", ui.Html("A key lets a program or an MCP client use the API as you. "
                                  f'See the <a href="{escape(ui.href("/api-guide"))}">API guide</a>.'))
admin = legacy.admins_only()
if admin and data.REMOTE:                           # keys live on BIP (its state file), not in this app
    keys_page = escape(data.REMOTE + "/keys")
    st.html(f'<p class="bip-keys__note">API keys are made and revoked on BIP: <a href="{keys_page}" target="_blank" '
            f'rel="noopener">{keys_page}</a></p>')
elif admin:
    from api import signin
    with st.container(key="bip-keys"):
        made = st.session_state.get("keys-made")
        if made:
            with st.container(key="bip-keys-made"):
                st.html(f"<p><b>{escape(made['name'])}</b>: copy this key now. It is shown only once.</p>")
                st.code(made["key"], language=None, wrap_lines=True)
                if st.button("Done", key="keys-done", type="tertiary"):
                    del st.session_state["keys-made"]
                    st.rerun()
        with st.form("keys-new", clear_on_submit=True, border=False):
            name_col, button_col = st.columns([5, 1], vertical_alignment="bottom")
            name = name_col.text_input("Name for the new key", max_chars=60, placeholder="Name it after its tool, e.g. My Claude",
                                       label_visibility="collapsed")
            # clear_on_submit: a second click of the same submit arrives with no name, so one click makes one key
            if button_col.form_submit_button("Create key", type="primary", use_container_width=True) and name.strip():
                created = signin.create_key(st.session_state.auth_data["user_email"].lower(), name.strip())
                st.session_state["keys-made"] = {"key": created["key"], "name": created["name"]}
                st.session_state["keys-note"] = ""
                st.rerun()
        if st.session_state.get("keys-note"):
            st.html(f'<p class="bip-keys__note" role="status">{escape(st.session_state["keys-note"])}</p>')
        keys = signin.list_keys()
        if not keys:
            st.html('<p class="bip-keys__note">No keys yet.</p>')
        widths = [3, 3, 4, 2, 2]
        if keys:
            st.html('<div class="bip-keys__row bip-keys__head" role="row">'
                    + "".join(f"<span>{h}</span>" for h in ("Name", "Key", "Created", "Last used", "")) + "</div>")
        for key in keys:
            cells = st.columns(widths, vertical_alignment="center")
            cells[0].html(f'<b class="bip-keys__name">{escape(key["name"])}</b>')
            cells[1].html(f'<code>{escape(key.get("shown") or key["id"])}…</code>')
            cells[2].html(escape(key.get("created") or ""))
            cells[3].html(escape(key.get("last_used") or "Never"))
            if cells[4].button("Revoke", key=f"keys-revoke-{key['id']}", help=f"Revoke {key['name']}"):
                st.session_state["keys-note"] = (f'Revoked "{key["name"]}".' if signin.revoke_key(key["id"])
                                                 else f'"{key["name"]}" was already revoked.')
                st.rerun()
st.html("""<style>
.st-key-bip-keys { max-width: 768px; gap: var(--cs-space-3); }
.st-key-bip-keys-made { padding: var(--cs-space-4); border: 1px solid var(--cs-color-red-6); border-radius: var(--cs-radius-4);
  background: var(--cs-color-red-2); gap: var(--cs-space-2); }
.bip-keys__note { font-size: var(--cs-type-size-2); color: var(--cs-color-text-secondary); }
.bip-keys__head { display: grid; grid-template-columns: 3fr 3fr 4fr 2fr 2fr; gap: var(--cs-space-4); font-size: var(--cs-type-size-1);
  color: var(--cs-color-text-secondary); border-bottom: 1px solid var(--cs-color-border-subtle); padding-bottom: var(--cs-space-2); }
.st-key-bip-keys [data-testid="stHorizontalBlock"]:not(.stForm *) { border-bottom: 1px solid var(--cs-color-border-subtle);
  padding-block: var(--cs-space-1); font-size: var(--cs-type-size-2); }
.st-key-bip-keys button[kind="primaryFormSubmit"] { background: var(--cs-color-action-primary); color: var(--cs-color-action-primary-text); border: 0; }
.st-key-bip-keys button[kind="secondary"] { border: 1px solid var(--cs-color-border-strong); background: none; color: var(--cs-color-text-primary); }
.st-key-bip-keys [data-baseweb="base-input"] { background: transparent !important; }
.st-key-bip-keys code { font-size: var(--cs-type-size-1); }
.st-key-bip-keys [data-testid="stHorizontalBlock"] .stButton { display: flex; justify-content: flex-end; }
.st-key-bip-keys [data-testid="stHorizontalBlock"] .stButton button { padding-inline: var(--cs-space-3); white-space: nowrap; min-height: 32px; }
</style>""")
