def add_changes(frame, frequency):
    """Add yoy_pct and pop_pct for level series (skips percent and ratio measures)."""
    frame = frame.copy()
    frame["period_date"] = pd.to_datetime(frame["period_date"])
    frame["yoy_pct"] = np.nan
    frame["pop_pct"] = np.nan
    levels = (frame.measure_kind == "value") & ~frame.unit.isin(NO_CHANGE_UNITS)
    base = frame.loc[levels, SERIES_KEY + ["period_date", "value"]]
    for column, offset in (("yoy_pct", pd.DateOffset(years=1)), ("pop_pct", PERIOD_STEP[frequency])):
        prior = base.assign(period_date=base.period_date + offset).rename(columns={"value": "prior"})
        merged = frame.loc[levels, SERIES_KEY + ["period_date", "value"]].merge(prior, on=SERIES_KEY + ["period_date"], how="left")
        valid = merged.prior.notna() & (merged.prior != 0) & merged.value.notna()
        change = np.where(valid, (merged.value - merged.prior) / merged.prior.abs() * 100, np.nan)
        frame.loc[levels, column] = np.clip(np.round(change, 4), -9_999_999_999, 9_999_999_999)
    frame["period_date"] = frame.period_date.dt.date
    return frame
