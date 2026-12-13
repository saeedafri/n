"""/home: the old Home; the new one covers it (Next.js redirects /home to /)."""
import streamlit as st

st.switch_page("bip/pages/home.py", query_params=st.query_params.to_dict())
