"""/news: the News page (app/pages/newsroom.py, every feature) inside the shell, as Next.js News.tsx."""
import datetime as dt

import streamlit as st

from bip import data, tools, ui

# Next.js keeps every choice in the URL (News.tsx KEYS: a shareable link, Home's watch-list card opens ?wl=<label>).
# A link the page has not applied yet sets the page's own session keys; after the run the choices are written back
# (defaults left out). Keys the link leaves out keep the session's value, as the classic page does across pages.
KEYS = ("q", "from", "to", "sort", "sector", "more", "wl")   # category: newsroom.py reads ?category= itself
FEED = 200
state = st.session_state
link = {k: ui.query(k) for k in KEYS if ui.query(k)}


def day(text: str):
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


if link != state.get("news-link"):
    state["news-link"] = link
    # only the values the page draws its widgets from: the page passes each widget its value (value= / index=), and
    # a widget whose own key was also set here made Streamlit print "created with a default value but also had its
    # value set via the Session State API" (a watch list link from the sidebar showed it). Each widget's old key is
    # dropped, so it starts from the page's value.
    if "q" in link:
        state.news_search = link["q"][:200]
        state.pop("news_search_input", None)
    if link.get("sort") in ("Latest", "Earliest"):
        state.news_sort_order = link["sort"]
        state.pop("news_sort_select", None)
    if "sector" in link:
        state.news_selected_sector = link["sector"]
        state.pop("news_sector_select", None)
    if "wl" in link:
        email = (state.get("auth_data") or {}).get("user_email", "")
        chosen = next((w for w in data.watchlists(email) if w["label"] == link["wl"]), None)
        if chosen:
            state.news_active_watchlist_id, state.news_active_watchlist_name = chosen["id"], chosen["name"]
            state.pop("news_watchlist_filter", None)
    # dates and extra feed batches apply after the page's first run has set its own (it resets both on a first visit)
    state["news-pending"] = {"from": day(link.get("from", "")), "to": day(link.get("to", "")),
                             "more": min(int(link["more"]), 40) if link.get("more", "").isdigit() else 0}

ui.page_title("News", "Company news by keyword, date, sector and watchlist")
tools.run("newsroom")

pending = state.pop("news-pending", None)
if pending and "date_from" in state:
    changed = False
    for key, name in (("from", "date_from"), ("to", "date_to")):
        if pending[key] and pending[key] != state[name]:
            state[name], changed = pending[key], True
    if pending["more"] and state.get("news_feed_shown", FEED) < FEED * (pending["more"] + 1):
        state.news_feed_shown, changed = FEED * (pending["more"] + 1), True
    if changed:
        st.rerun()

from data.repository import NewsRepository   # noqa: E402  (imported by the page's run above; cached)

newest = NewsRepository.get_news_date_range()["max_date"]
shown = {"q": state.get("news_search", ""),
         "from": str(state.date_from) if "date_from" in state and state.date_from != newest - dt.timedelta(days=7) else "",
         "to": str(state.date_to) if "date_to" in state and state.date_to != newest else "",
         "sort": "" if state.get("news_sort_order", "Latest") == "Latest" else state.news_sort_order,
         "sector": "" if state.get("news_selected_sector", "All") == "All" else state.news_selected_sector,
         "category": "" if state.get("news_selected_category", "All") == "All" else state.news_selected_category,
         "more": str(state.get("news_feed_shown", FEED) // FEED - 1) if state.get("news_feed_shown", FEED) > FEED else "",
         "wl": state.get("news_watchlist_filter", "") if state.get("news_active_watchlist_id") else ""}
shown = {k: v for k, v in {**shown, "ticker": ui.query("ticker")}.items() if v}
if shown != {k: ui.query(k) for k in (*KEYS, "category", "ticker") if ui.query(k)}:
    st.query_params.from_dict(shown)
    state["news-link"] = {k: v for k, v in shown.items() if k in KEYS}
