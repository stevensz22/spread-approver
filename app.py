import math
import os
import re
import requests
import streamlit as st

# Must be the very first Streamlit command
st.set_page_config(page_title="Credit Spread Approver", layout="wide")


def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, default).strip()


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {"raw_text": getattr(resp, "text", "")}


def _parse_float(raw) -> float | None:
    try:
        val = float(raw)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _parse_int(raw, default: int = 1, lo: int = 1, hi: int = 10) -> int:
    val = _parse_float(raw)
    if val is None:
        return default
    return max(lo, min(hi, int(val)))


def _is_valid_iso_date(val: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(val or "").strip()))


def _normalize_gh_repo(raw: str) -> str:
    repo = raw.strip().rstrip("/")
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if repo.lower().startswith(prefix):
            repo = repo[len(prefix):]
    if repo.endswith(".git"):
        repo = repo[:-4]
    return repo.strip("/")


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


# Sync Streamlit Cloud secrets into os.environ before importing webull_client
for _k in ("WEBULL_APP_KEY", "WEBULL_APP_SECRET", "WEBULL_ACCOUNT_ID", "ACCOUNT_EQUITY"):
    _val = get_secret(_k)
    if _val:
        os.environ[_k] = _val

from scanner import scan_put_credit_spreads
from webull_client import (
    MAX_CONTRACTS,
    TERMINAL_ORDER_STATUSES,
    api_cancel_option,
    api_get_open_orders,
    api_place_option,
    api_preview_option,
    build_put_credit_spread_order,
    cancel_matching_gtc_orders,
    check_portfolio_guardrails,
    extract_list,
    fmt_strike,
    get_portfolio_summary,
    get_trade_client,
    is_regular_market_hours,
)


@st.cache_data(ttl=180, show_spinner=False)
def cached_scan(tickers: tuple[str, ...], width: float, min_credit_ratio: float, red_day_only: bool):
    return scan_put_credit_spreads(
        list(tickers),
        width=width,
        min_credit_ratio=min_credit_ratio,
        red_day_only=red_day_only,
    )


@st.cache_data(ttl=45, show_spinner=False)
def cached_portfolio_summary(acct_id: str, use_sandbox: bool) -> dict:
    client = get_trade_client(use_sandbox=use_sandbox)
    return get_portfolio_summary(client, acct_id)


def trigger_walk_workflow(inputs: dict) -> tuple[bool, str]:
    gh_pat = get_secret("GH_PAT")
    gh_repo = _normalize_gh_repo(get_secret("GH_REPO"))
    gh_branch = get_secret("GH_BRANCH", "main") or "main"
    if not gh_pat or not gh_repo or "/" not in gh_repo:
        return False, "Missing or invalid GH_PAT / GH_REPO (expected 'username/spread-approver') in Streamlit Secrets."

    url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/walk_order.yml/dispatches"
    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {gh_pat}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": gh_branch, "inputs": {k: str(v) for k, v in inputs.items()}},
            timeout=15,
        )
    except Exception as exc:
        return False, f"GitHub connection error: {exc}"

    if resp.status_code in (200, 201, 204):
        return True, "Background walker started. Lock your phone—watch Telegram for fill + 50% GTC alerts."
    return False, f"GitHub API error {resp.status_code}: {resp.text[:240]}"


def _format_open_order_label(o: dict) -> str:
    legs = o.get("legs") or []
    o_sym = (o.get("symbol") or (legs[0].get("symbol") if legs else "") or "?").upper()
    exp = str((legs[0].get("option_expire_date") if legs else "") or "")[:10]
    strikes = []
    for l in legs:
        s = _parse_float(l.get("strike_price") or l.get("option_exercise_price"))
        if s is not None:
            strikes.append(s)
    strike_txt = ""
    if len(strikes) == 2:
        strikes.sort(reverse=True)
        strike_txt = f" {fmt_strike(strikes[0])}P/{fmt_strike(strikes[1])}P"
    elif len(strikes) == 1:
        strike_txt = f" {fmt_strike(strikes[0])}P"
    exp_txt = f" {exp}" if exp else ""
    intent = o.get("position_intent") or o.get("side") or "?"
    return (
        f"{o_sym}{exp_txt}{strike_txt} | {intent} | "
        f"Limit ${o.get('limit_price')} | {o.get('time_in_force')} | {o.get('status')}"
    )


st.title("$2 Max Profit Credit Spread Approver")

account_id = get_secret("WEBULL_ACCOUNT_ID")
creds_ready = all(get_secret(k) for k in ("WEBULL_APP_KEY", "WEBULL_APP_SECRET", "WEBULL_ACCOUNT_ID"))
gh_ready = bool(get_secret("GH_PAT") and "/" in _normalize_gh_repo(get_secret("GH_REPO")))
market_open = is_regular_market_hours()

if not creds_ready:
    st.warning("Add WEBULL_APP_KEY, WEBULL_APP_SECRET, and WEBULL_ACCOUNT_ID in Streamlit Secrets before placing orders.")
if not gh_ready:
    st.warning("Add GH_PAT and GH_REPO (e.g. stevensz22/spread-approver) in Streamlit Secrets to launch background price walking.")
if not market_open:
    st.warning("US options market is currently closed (regular hours: Mon–Fri 9:30 AM – 4:00 PM ET, excluding NYSE holidays). Quotes may be stale.")

# --- Sidebar Controls ---
with st.sidebar:
    st.header("Max Profit Rules ($2 Wide)")
    watchlist = st.multiselect(
        "Watchlist",
        ["SPY", "QQQ", "IWM", "XLF", "XLE", "GLD"],
        default=["SPY", "QQQ", "IWM", "XLF", "XLE", "GLD"],
    )
    spread_width_opt = st.selectbox("Spread Width ($)", [2.0, 5.0], index=0)
    min_credit_ratio = st.slider("Min Credit / Width (%)", 20, 40, 28) / 100.0
    red_day_only = st.toggle("Red-Day Pullbacks Only", value=False)
    sandbox_mode = st.toggle("Sandbox Mode (paperTrade)", value=True)
    allow_after_hours = st.toggle("Allow After-Hours Testing", value=False)
    run_scan = st.button("Scan Watchlist Now", type="primary", width="stretch")
    if st.button("Refresh Portfolio Gauge", disabled=not creds_ready, width="stretch"):
        cached_portfolio_summary.clear()
        st.rerun()

if not sandbox_mode:
    st.error("⚠️ LIVE TRADING MODE ACTIVE — Orders will be sent to your LIVE Webull account!")

# Clear cached open orders if user switched between Sandbox and Live
if st.session_state.get("open_orders_env") != sandbox_mode:
    st.session_state.open_orders = []
    st.session_state.open_orders_env = sandbox_mode

orders_locked = (not creds_ready) or ((not market_open) and (not allow_after_hours))

# --- Top Portfolio Risk Gauge (cached 45s for smooth mobile UI; live check always runs before orders) ---
try:
    if creds_ready:
        summary = cached_portfolio_summary(account_id, sandbox_mode)
        m1, m2, m3 = st.columns(3)
        m1.metric(
            "Buying Power Used (50% Cap)",
            f"${summary['current_max_risk']:.0f} / ${summary['bp_limit']:.0f}",
        )
        m2.metric(
            "Open + Pending Spreads",
            f"{summary['open_spreads']} / {summary['max_open_spreads']}",
        )
        m3.metric(
            "Correlated Index (SPY/QQQ/IWM/XLF)",
            f"{summary['correlated_count']} / {summary['max_correlated']}",
        )
except Exception as exc:
    st.caption(f"Live portfolio gauge unavailable: {exc}")

st.divider()

qp = st.query_params

# =========================================================================
# MODE 1: 21 DTE CLOSE OR 2x EMERGENCY LOSS CLOSE (from Telegram deep-link)
# =========================================================================
if qp.get("mode") == "close_21dte" and all(k in qp for k in ("ticker", "exp", "short", "long", "debit")):
    sym = str(qp["ticker"]).strip().upper()
    exp = str(qp["exp"]).strip()[:10]
    short_k = _parse_float(qp["short"])
    long_k = _parse_float(qp["long"])
    raw_debit = _parse_float(qp["debit"])
    qty = _parse_int(qp.get("qty", "1"), default=1, lo=1, hi=10)

    if (
        not sym
        or not _is_valid_iso_date(exp)
        or None in (short_k, long_k, raw_debit)
        or short_k <= long_k
        or long_k <= 0
    ):
        st.error("Invalid close deep-link parameters.")
        if st.button("Back to Scanner", width="stretch"):
            st.query_params.clear()
            st.rerun()
        st.stop()

    spread_w = max(0.50, round(short_k - long_k, 2))
    est_debit = clamp(raw_debit, 0.01, spread_w)
    close_key = f"close_px_{sym}_{exp}_{short_k:.2f}_{long_k:.2f}"

    reason = str(qp.get("reason", "21dte"))
    banner = {
        "emergency_2x": "🚨 Emergency 2x Loss Exit",
        "21dte_win": "🟢 21 DTE Winner — Close & Lock In",
        "21dte_loss": "🔴 21 DTE Controlled Exit (No Credit Roll)",
    }.get(reason, "Close Open Vertical Spread")

    st.subheader(banner)
    st.info(f"Target Position: **{sym} {exp} {fmt_strike(short_k)}P / {fmt_strike(long_k)}P** (x{qty})")
    close_px = st.number_input(
        "Buy-to-Close Limit Debit ($)",
        min_value=0.01,
        max_value=spread_w,
        value=est_debit,
        step=0.01,
        format="%.2f",
        key=close_key,
    )

    c_exec, c_back = st.columns(2)
    if c_exec.button("Cancel Old GTC & Close Spread Now", type="primary", disabled=orders_locked, width="stretch"):
        try:
            client = get_trade_client(use_sandbox=sandbox_mode)
            with st.spinner("Confirming cancellation of resting 50% GTC..."):
                cancel_info = cancel_matching_gtc_orders(client, account_id, sym, exp, short_k, long_k)

            if cancel_info["already_filled"]:
                cached_portfolio_summary.clear()
                st.success("Your resting 50% GTC order just filled! Position is already closed—no new order submitted.")
            elif cancel_info["still_pending"]:
                st.warning(
                    f"Cancel request sent, but Webull has not confirmed it yet ({', '.join(cancel_info['still_pending'])}). "
                    f"Wait a few seconds and tap again so orders do not overlap."
                )
            else:
                close_order = build_put_credit_spread_order(
                    symbol=sym,
                    expire_date=exp,
                    short_strike=short_k,
                    long_strike=long_k,
                    limit_price=close_px,
                    qty=qty,
                    is_closing=True,
                    tif="DAY",
                )
                res = api_place_option(client, account_id, [close_order])
                if res.status_code in (200, 201):
                    cached_portfolio_summary.clear()
                    st.success(
                        f"Confirmed {len(cancel_info['canceled'])} GTC cancel(s) and submitted "
                        f"BUY_TO_CLOSE DAY limit @ ${close_px:.2f}."
                    )
                else:
                    st.error(f"Close failed ({res.status_code}): {res.text}")
        except Exception as exc:
            st.error(f"Close error: {exc}")

    if c_back.button("Back to Scanner", width="stretch"):
        st.query_params.clear()
        st.rerun()
    st.stop()

# =========================================================================
# MODE 2: 21 DTE ROLL DOWN & OUT / ROLL OUT (2-Step Broker-Verified Roll)
# =========================================================================
if qp.get("mode") == "roll_21dte" and all(k in qp for k in ("ticker", "exp", "short", "long", "new_exp", "new_short", "new_long", "net_credit")):
    sym = str(qp["ticker"]).strip().upper()
    old_exp = str(qp["exp"]).strip()[:10]
    new_exp = str(qp["new_exp"]).strip()[:10]
    old_short = _parse_float(qp["short"])
    old_long = _parse_float(qp["long"])
    new_short = _parse_float(qp["new_short"])
    new_long = _parse_float(qp["new_long"])
    raw_old_debit = _parse_float(qp.get("debit", "0.50"))
    raw_new_credit = _parse_float(qp.get("new_credit", "0.60"))
    raw_net_credit = _parse_float(qp["net_credit"])
    qty = _parse_int(qp.get("qty", "1"), default=1, lo=1, hi=10)

    if (
        not sym
        or not _is_valid_iso_date(old_exp)
        or not _is_valid_iso_date(new_exp)
        or None in (old_short, old_long, new_short, new_long, raw_old_debit, raw_new_credit, raw_net_credit)
        or old_short <= old_long
        or new_short <= new_long
        or old_long <= 0
        or new_long <= 0
    ):
        st.error("Invalid roll deep-link parameters.")
        if st.button("Back to Scanner", width="stretch"):
            st.query_params.clear()
            st.rerun()
        st.stop()

    old_w = max(0.50, round(old_short - old_long, 2))
    old_debit = clamp(raw_old_debit, 0.01, old_w)
    new_w = max(0.50, round(new_short - new_long, 2))
    new_max_credit = max(0.15, round(new_w - 0.05, 2))
    init_new_credit = clamp(raw_new_credit, 0.10, new_max_credit)
    net_credit = max(0.01, round(raw_net_credit, 2))

    roll_sig = f"{sym}_{old_exp}_{old_short:.2f}_{new_exp}_{new_short:.2f}"
    r_close_key = f"roll_close_{roll_sig}"
    r_start_key = f"roll_start_{roll_sig}"
    r_floor_key = f"roll_floor_{roll_sig}"

    st.subheader("🔄 21 DTE Roll for Net Credit (2-Step Execution)")
    st.info(
        f"**Step 1 — Close:** {sym} {old_exp} {fmt_strike(old_short)}P/{fmt_strike(old_long)}P (~${old_debit:.2f} debit)  \n"
        f"**Step 2 — Open:** {sym} {new_exp} {fmt_strike(new_short)}P/{fmt_strike(new_long)}P (~${init_new_credit:.2f} credit)  \n"
        f"**Target Net Credit:** +${net_credit:.2f} | Qty: x{qty}"
    )

    c1, c2, c3 = st.columns(3)
    close_old_px = c1.number_input(
        "Step 1 Close Limit Debit ($)",
        min_value=0.01,
        max_value=old_w,
        value=old_debit,
        step=0.01,
        format="%.2f",
        key=r_close_key,
    )
    new_start_px = c2.number_input(
        "Step 2 New Start Credit ($)",
        min_value=0.10,
        max_value=new_max_credit,
        value=init_new_credit,
        step=0.01,
        format="%.2f",
        key=r_start_key,
    )
    if r_floor_key in st.session_state:
        st.session_state[r_floor_key] = clamp(st.session_state[r_floor_key], 0.05, new_start_px)
    new_floor_px = c3.number_input(
        "Step 2 New Hard Floor ($)",
        min_value=0.05,
        max_value=new_start_px,
        value=clamp(round(new_start_px - 0.04, 2), 0.05, new_start_px),
        step=0.01,
        format="%.2f",
        key=r_floor_key,
    )

    st.caption("Run Step 1 first, confirm the closing spread fills in Webull, then tap Step 2 to walk the new 45–60 DTE spread (prevents double buying-power usage):")
    b1, b2 = st.columns(2)
    if b1.button("Step 1: Cancel GTC & Close Old Spread", type="primary", disabled=orders_locked, width="stretch"):
        try:
            client = get_trade_client(use_sandbox=sandbox_mode)
            with st.spinner("Confirming cancellation of old 50% GTC..."):
                cancel_info = cancel_matching_gtc_orders(client, account_id, sym, old_exp, old_short, old_long)

            if cancel_info["already_filled"]:
                cached_portfolio_summary.clear()
                st.success("Your resting 50% GTC just filled! Position is already closed—you can tap Step 2 for a fresh entry.")
            elif cancel_info["still_pending"]:
                st.warning(
                    f"Old GTC cancel is still pending ({', '.join(cancel_info['still_pending'])}). "
                    f"Wait a few seconds and tap Step 1 again."
                )
            else:
                close_order = build_put_credit_spread_order(
                    sym, old_exp, old_short, old_long, close_old_px, qty, is_closing=True, tif="DAY"
                )
                c_res = api_place_option(client, account_id, [close_order])
                if c_res.status_code in (200, 201):
                    cached_portfolio_summary.clear()
                    st.success(
                        f"Confirmed {len(cancel_info['canceled'])} GTC cancel(s) and submitted close @ ${close_old_px:.2f}. "
                        f"Once filled, tap Step 2."
                    )
                else:
                    st.error(f"Close failed ({c_res.status_code}): {c_res.text}")
        except Exception as exc:
            st.error(f"Step 1 error: {exc}")

    if b2.button("Step 2: Walk New 45–60 DTE Spread", disabled=orders_locked or (not gh_ready), width="stretch"):
        try:
            open_qty = min(qty, MAX_CONTRACTS)
            with st.spinner("Checking live guardrails and launching background walker..."):
                client = get_trade_client(use_sandbox=sandbox_mode)
                check_portfolio_guardrails(client, account_id, sym, new_exp, new_short, new_long, new_floor_px, open_qty)
                ok, msg = trigger_walk_workflow({
                    "symbol": sym,
                    "expire_date": new_exp,
                    "short_strike": f"{new_short:.2f}",
                    "long_strike": f"{new_long:.2f}",
                    "start_credit": f"{new_start_px:.2f}",
                    "floor_credit": f"{new_floor_px:.2f}",
                    "qty": open_qty,
                    "step": "0.01",
                    "interval_sec": "90",
                    "on_floor_action": "rest",
                    "use_sandbox": "true" if sandbox_mode else "false",
                })
            if ok:
                cached_portfolio_summary.clear()
                st.success(msg)
            else:
                st.error(msg)
        except Exception as exc:
            st.error(f"Step 2 blocked (verify Step 1 filled first): {exc}")

    if st.button("Back to Scanner", width="stretch"):
        st.query_params.clear()
        st.rerun()
    st.stop()

# =========================================================================
# MODE 3: NEW $2 ENTRY SCANNER & OPTION A BACKGROUND PRICE WALKER
# =========================================================================
selected = None
if all(k in qp for k in ("ticker", "exp", "short", "long", "credit")):
    a_sym = str(qp["ticker"]).strip().upper()
    a_exp = str(qp["exp"]).strip()[:10]
    a_short = _parse_float(qp["short"])
    a_long = _parse_float(qp["long"])
    a_credit = _parse_float(qp["credit"])
    if (
        a_sym
        and _is_valid_iso_date(a_exp)
        and None not in (a_short, a_long, a_credit)
        and a_short > a_long > 0
        and a_credit > 0
    ):
        selected = {
            "Ticker": a_sym,
            "Exp": a_exp,
            "Short Put": a_short,
            "Long Put": a_long,
            "Mid Credit": a_credit,
        }
        st.info(
            f"Loaded from Telegram alert: **{selected['Ticker']} {selected['Exp']} "
            f"{fmt_strike(selected['Short Put'])}/{fmt_strike(selected['Long Put'])}P @ ${selected['Mid Credit']:.2f}**"
        )
    else:
        st.error("Invalid Telegram alert link parameters.")
    if st.button("Clear alert & scan full watchlist"):
        st.query_params.clear()
        st.rerun()
else:
    if run_scan:
        cached_scan.clear()
    if watchlist:
        with st.spinner("Scanning 45–60 DTE chains (-0.30 to -0.25 delta, 28%+ credit)..."):
            df = cached_scan(tuple(watchlist), spread_width_opt, min_credit_ratio, red_day_only)
    else:
        df = None

    if df is None or df.empty:
        st.info("No spreads matched your Max Profit filters right now.")
    else:
        st.dataframe(df, width="stretch", hide_index=True)
        row_idx = st.selectbox(
            "Select a spread to stage:",
            options=df.index,
            format_func=lambda i: (
                f"{df.loc[i, 'Ticker']} {df.loc[i, 'Exp']} "
                f"{fmt_strike(df.loc[i, 'Short Put'])}/{fmt_strike(df.loc[i, 'Long Put'])}P | "
                f"Mid: ${df.loc[i, 'Mid Credit']:.2f} ({df.loc[i, 'Credit/Width (%)']}%) | "
                f"RoR: {df.loc[i, 'RoR (%)']}%"
            ),
        )
        selected = df.loc[row_idx].to_dict()

if selected:
    st.divider()
    st.subheader("Stage & Walk Entry (Option A Background)")

    spread_w = max(0.50, round(selected["Short Put"] - selected["Long Put"], 2))
    max_allowed_credit = max(0.15, round(spread_w - 0.05, 2))
    safe_start = clamp(float(selected["Mid Credit"]), 0.10, max_allowed_credit)

    spread_key = (
        f"{selected['Ticker']}_{selected['Exp']}_"
        f"{selected['Short Put']:.2f}_{selected['Long Put']:.2f}"
    )
    start_key = f"start_{spread_key}"
    floor_key = f"floor_{spread_key}"
    qty_key = f"qty_{spread_key}"

    c1, c2, c3 = st.columns(3)
    start_credit = c1.number_input(
        "Start Credit ($)",
        min_value=0.10,
        max_value=max_allowed_credit,
        value=safe_start,
        step=0.01,
        format="%.2f",
        key=start_key,
    )
    if floor_key in st.session_state:
        st.session_state[floor_key] = clamp(st.session_state[floor_key], 0.05, start_credit)
    safe_floor = clamp(round(start_credit - 0.04, 2), 0.05, start_credit)
    floor_credit = c2.number_input(
        "Hard Floor Credit ($)",
        min_value=0.05,
        max_value=start_credit,
        value=safe_floor,
        step=0.01,
        format="%.2f",
        key=floor_key,
    )
    qty = c3.number_input("Contracts", min_value=1, max_value=MAX_CONTRACTS, value=1, key=qty_key)

    c4, c5 = st.columns(2)
    interval_sec = c4.selectbox("Drop -$0.01 Every (sec)", [60, 90, 120], index=1)
    on_floor = c5.selectbox(
        "If Unfilled at Floor",
        ["rest", "cancel"],
        format_func=lambda x: "Leave resting at floor (DAY)" if x == "rest" else "Auto-cancel at floor",
    )

    est_max_loss = (spread_w - floor_credit) * 100 * qty
    floor_ratio_pct = round((floor_credit / spread_w) * 100, 1) if spread_w > 0 else 0
    st.caption(
        f"Max loss at floor (${floor_credit:.2f}, {floor_ratio_pct}% of width): **${est_max_loss:.0f}** | "
        f"Auto 50% GTC target: **~${max(0.01, round(start_credit * 0.5, 2)):.2f}** | "
        f"2x Loss Alert: **~${round(start_credit * 2.0, 2):.2f}**"
    )
    if floor_ratio_pct < 28.0:
        st.warning("Your Hard Floor is below the 28% credit-to-width Max Profit target.")

    col_prev, col_send = st.columns(2)
    if col_prev.button("1. Preview & Check Guardrails", disabled=not creds_ready, width="stretch"):
        try:
            with st.spinner("Checking live guardrails and previewing order with Webull..."):
                client = get_trade_client(use_sandbox=sandbox_mode)
                g = check_portfolio_guardrails(
                    client, account_id, selected["Ticker"], selected["Exp"],
                    selected["Short Put"], selected["Long Put"], floor_credit, qty,
                )
                order = build_put_credit_spread_order(
                    selected["Ticker"], selected["Exp"], selected["Short Put"], selected["Long Put"],
                    start_credit, qty, is_closing=False,
                )
                prev_res = api_preview_option(client, account_id, [order])

            if prev_res.status_code in (200, 201):
                st.success(f"Guardrails passed (Projected Risk: ${g['projected_risk']:.0f} / ${g['bp_limit']:.0f}).")
                st.json(_safe_json(prev_res))
            else:
                st.error(f"Webull preview failed (HTTP {prev_res.status_code}): {prev_res.text}")
        except Exception as exc:
            st.error(f"Blocked / Preview error: {exc}")

    if col_send.button("2. Approve & Walk in Background", type="primary", disabled=orders_locked or (not gh_ready), width="stretch"):
        try:
            with st.spinner("Checking live guardrails and starting background walker..."):
                client = get_trade_client(use_sandbox=sandbox_mode)
                check_portfolio_guardrails(
                    client, account_id, selected["Ticker"], selected["Exp"],
                    selected["Short Put"], selected["Long Put"], floor_credit, qty,
                )
                ok, message = trigger_walk_workflow({
                    "symbol": selected["Ticker"],
                    "expire_date": selected["Exp"],
                    "short_strike": f"{selected['Short Put']:.2f}",
                    "long_strike": f"{selected['Long Put']:.2f}",
                    "start_credit": f"{start_credit:.2f}",
                    "floor_credit": f"{floor_credit:.2f}",
                    "qty": qty,
                    "step": "0.01",
                    "interval_sec": interval_sec,
                    "on_floor_action": on_floor,
                    "use_sandbox": "true" if sandbox_mode else "false",
                })
            if ok:
                cached_portfolio_summary.clear()
                st.success(message)
            else:
                st.error(message)
        except Exception as exc:
            st.error(f"Order blocked: {exc}")

# --- Quick Open Orders & One-Tap Cancel Panel ---
with st.expander("Open Webull Orders (Quick Cancel)"):
    feedback = st.session_state.pop("cancel_feedback", None)
    if feedback:
        st.success(feedback)

    if st.button("Refresh Open Orders", disabled=not creds_ready, width="stretch"):
        try:
            client = get_trade_client(use_sandbox=sandbox_mode)
            res = api_get_open_orders(client, account_id)
            if res.status_code != 200:
                st.error(f"Open orders request failed ({res.status_code}): {res.text}")
            else:
                raw_orders = extract_list(_safe_json(res), ("orders", "items", "data"))
                st.session_state.open_orders = [
                    o for o in raw_orders
                    if str(o.get("status", "")).upper() not in TERMINAL_ORDER_STATUSES
                ]
        except Exception as exc:
            st.error(f"Could not fetch open orders: {exc}")

    open_list = st.session_state.get("open_orders", [])
    if not open_list:
        st.caption("No active open orders loaded. Tap 'Refresh Open Orders' to check Webull.")

    for idx, o in enumerate(open_list):
        cid = str(o.get("client_order_id") or "").strip()
        oc1, oc2 = st.columns([4, 1])
        oc1.write(_format_open_order_label(o))
        if cid and oc2.button("Cancel", key=f"cancel_{cid}_{idx}", width="stretch"):
            try:
                c_res = api_cancel_option(get_trade_client(use_sandbox=sandbox_mode), account_id, cid)
                if c_res.status_code in (200, 201):
                    st.session_state.open_orders = [
                        x for x in st.session_state.open_orders if str(x.get("client_order_id") or "") != cid
                    ]
                    cached_portfolio_summary.clear()
                    st.session_state.cancel_feedback = f"Cancel request accepted for {cid}."
                    st.rerun()
                else:
                    st.error(f"Cancel failed ({c_res.status_code}): {c_res.text}")
            except Exception as exc:
                st.error(f"Cancel error: {exc}")
