import math
import os
from datetime import date, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf
from webull_client import (
    TERMINAL_ORDER_STATUSES,
    api_get_open_orders,
    env_str,
    extract_list,
    fetch_vertical_positions,
    fmt_strike,
    get_trade_client,
    is_us_market_holiday,
    order_covers_spread_close,
    send_telegram_text,
)

ET_TZ = ZoneInfo("America/New_York")
MIN_ROLL_CREDIT = 0.10
MAX_ROLLS = 2
NEXT_MIN_DTE = 45
NEXT_MAX_DTE = 60
MIN_ROLL_FORWARD_DAYS = 14
MIN_ROLL_OI = 50
MAX_ROLL_LEG_SPREAD = 0.30
MAX_CUR_LEG_SPREAD = 0.50
REQUIRED_CHAIN_COLS = {"strike", "bid", "ask"}


def normalize_base_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {}


def safe_float(val) -> float | None:
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _get_clean_puts(
    tk: yf.Ticker,
    symbol: str,
    exp_str: str,
    chain_cache: dict,
) -> pd.DataFrame | None:
    key = (symbol, exp_str)
    if key in chain_cache:
        return chain_cache[key]

    try:
        chain = tk.option_chain(exp_str)
        raw_puts = chain.puts.copy() if chain and chain.puts is not None else pd.DataFrame()
    except Exception as exc:
        print(f"Skipping chain {symbol} {exp_str}: {exc}")
        chain_cache[key] = None
        return None

    if raw_puts.empty or not REQUIRED_CHAIN_COLS.issubset(raw_puts.columns):
        chain_cache[key] = None
        return None

    for col in REQUIRED_CHAIN_COLS:
        raw_puts[col] = pd.to_numeric(raw_puts[col], errors="coerce")
    if "openInterest" in raw_puts.columns:
        raw_puts["openInterest"] = pd.to_numeric(raw_puts["openInterest"], errors="coerce").fillna(0.0)
    else:
        raw_puts["openInterest"] = 0.0

    raw_puts = raw_puts.dropna(subset=["strike", "bid", "ask"])
    raw_puts["strike"] = raw_puts["strike"].round(2)
    raw_puts = raw_puts[
        (raw_puts["bid"] > 0)
        & (raw_puts["ask"] > 0)
        & (raw_puts["ask"] >= raw_puts["bid"])
    ]
    if raw_puts.empty:
        chain_cache[key] = None
        return None

    raw_puts = raw_puts.sort_values(by="openInterest", ascending=False).drop_duplicates(subset=["strike"])
    chain_cache[key] = raw_puts
    return raw_puts


def get_liquid_mid(
    puts_df: pd.DataFrame,
    strike: float,
    max_leg_spread: float,
    min_oi: float = 0.0,
) -> float | None:
    match = puts_df[puts_df["strike"] == round(strike, 2)]
    if match.empty:
        return None
    row = match.iloc[0]
    bid = safe_float(row.get("bid"))
    ask = safe_float(row.get("ask"))
    oi = safe_float(row.get("openInterest")) or 0.0
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return None
    if (ask - bid) > max_leg_spread:
        return None
    if min_oi > 0 and oi < min_oi:
        return None
    return round((bid + ask) / 2.0, 2)


def find_best_credit_roll(
    tk: yf.Ticker,
    symbol: str,
    cur_exp_date: date,
    cur_dte: int,
    close_debit: float,
    cur_short: float,
    width: float,
    today: date,
    existing_keys: set[tuple],
    chain_cache: dict,
) -> dict | None:
    """Evaluates all qualifying forward cycles and picks the lowest liquid short strike paying >= MIN_ROLL_CREDIT."""
    min_roll_dte = max(NEXT_MIN_DTE, cur_dte + MIN_ROLL_FORWARD_DAYS)
    max_roll_dte = max(NEXT_MAX_DTE, min_roll_dte + 21)
    max_roll_credit = round(width - 0.05, 2)
    cur_short_r = round(cur_short, 2)
    candidates = []

    try:
        expirations = tk.options or []
    except Exception as exc:
        print(f"Could not fetch expirations for {symbol}: {exc}")
        return None

    for exp_str in expirations:
        exp_norm = str(exp_str)[:10]
        try:
            exp_date = datetime.strptime(exp_norm, "%Y-%m-%d").date()
        except ValueError:
            continue

        if exp_date <= cur_exp_date:
            continue

        dte = (exp_date - today).days
        if not (min_roll_dte <= dte <= max_roll_dte):
            continue

        puts = _get_clean_puts(tk, symbol, exp_str, chain_cache)
        if puts is None or puts.empty:
            continue

        candidate_shorts = sorted(
            [round(float(s), 2) for s in puts["strike"].unique() if round(float(s), 2) <= cur_short_r]
        )

        for new_short in candidate_shorts:
            new_long = round(new_short - width, 2)
            if new_long <= 0:
                continue
            if (symbol, exp_norm, new_short, new_long) in existing_keys:
                continue

            short_mid = get_liquid_mid(puts, new_short, max_leg_spread=MAX_ROLL_LEG_SPREAD, min_oi=MIN_ROLL_OI)
            long_mid = get_liquid_mid(puts, new_long, max_leg_spread=MAX_ROLL_LEG_SPREAD, min_oi=MIN_ROLL_OI)
            if short_mid is None or long_mid is None:
                continue

            new_credit = round(short_mid - long_mid, 2)
            if new_credit < 0.10 or new_credit > max_roll_credit:
                continue

            net_credit = round(new_credit - close_debit, 2)
            if net_credit >= MIN_ROLL_CREDIT:
                action = "ROLL_DOWN_AND_OUT" if new_short < cur_short_r else "ROLL_OUT"
                candidates.append({
                    "action": action,
                    "new_exp": exp_norm,
                    "new_dte": dte,
                    "new_short": new_short,
                    "new_long": new_long,
                    "new_credit": new_credit,
                    "net_credit": net_credit,
                })
                break  # Lowest qualifying strike for this expiration

    if not candidates:
        return None

    candidates.sort(key=lambda c: (c["new_short"], -c["net_credit"], c["new_dte"]))
    return candidates[0]


def _fetch_active_day_close_orders(client, account_id: str) -> list[dict]:
    """Fetches active DAY closing orders so alerts can note if a manual exit is already working."""
    try:
        res = api_get_open_orders(client, account_id)
        if res.status_code != 200:
            return []
        orders = extract_list(_safe_json(res), ("orders", "items", "data"))
        return [
            o for o in orders
            if str(o.get("status", "")).upper() not in TERMINAL_ORDER_STATUSES
            and str(o.get("time_in_force", "")).upper() == "DAY"
        ]
    except Exception:
        return []


def main() -> None:
    now_et = datetime.now(ET_TZ)
    today = now_et.date()

    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and (now_et.weekday() >= 5 or is_us_market_holiday(today)):
        print("Weekend or US market holiday. Skipping scheduled 21 DTE check.")
        return

    streamlit_url = normalize_base_url(env_str("STREAMLIT_APP_URL"))
    account_id = env_str("WEBULL_ACCOUNT_ID")
    dte_trigger = int(env_str("DTE_TRIGGER") or "21")
    use_sandbox = (env_str("USE_SANDBOX") or "true").lower() in ("true", "1", "yes")

    if not streamlit_url:
        raise ValueError("Missing STREAMLIT_APP_URL secret.")
    if not account_id:
        raise ValueError("Missing WEBULL_ACCOUNT_ID secret.")
    if not env_str("TELEGRAM_BOT_TOKEN") or not env_str("TELEGRAM_CHAT_ID"):
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")
    if dte_trigger < 0:
        raise ValueError("DTE_TRIGGER must be >= 0.")

    client = get_trade_client(use_sandbox=use_sandbox)
    positions = fetch_vertical_positions(client, account_id)
    active_day_closes = _fetch_active_day_close_orders(client, account_id)

    existing_keys = {
        (
            p["symbol"],
            p["expire_date"],
            round(p["short_strike"], 2),
            round(p["long_strike"], 2),
        )
        for p in positions
    }
    ticker_cache: dict[str, yf.Ticker] = {}
    chain_cache: dict = {}

    evaluated = 0
    alerts_sent = 0
    alert_errors = 0

    for pos in positions:
        try:
            exp_date = datetime.strptime(str(pos["expire_date"])[:10], "%Y-%m-%d").date()
        except ValueError:
            print(f"Skipping {pos['symbol']}: invalid expire_date '{pos['expire_date']}'.")
            continue

        dte = (exp_date - today).days
        if dte < 0:
            print(f"Skipping expired position: {pos['symbol']} {pos['expire_date']} ({dte} DTE).")
            continue
        if dte > dte_trigger:
            print(f"WAIT: {pos['symbol']} {pos['expire_date']} ({dte} DTE > {dte_trigger}).")
            continue

        evaluated += 1
        sym = pos["symbol"]
        strikes_txt = f"{fmt_strike(pos['short_strike'])}P/{fmt_strike(pos['long_strike'])}P"
        dte_label = "0 DTE — EXPIRES TODAY" if dte == 0 else f"{dte} DTE"

        try:
            if sym not in ticker_cache:
                ticker_cache[sym] = yf.Ticker(sym)
            tk = ticker_cache[sym]

            cur_puts = _get_clean_puts(tk, sym, pos["expire_date"], chain_cache)
            if cur_puts is None or cur_puts.empty:
                print(f"Skipping {sym} {pos['expire_date']}: missing/stale chain quotes.")
                continue

            short_mid = get_liquid_mid(cur_puts, pos["short_strike"], max_leg_spread=MAX_CUR_LEG_SPREAD)
            long_mid = get_liquid_mid(cur_puts, pos["long_strike"], max_leg_spread=MAX_CUR_LEG_SPREAD)
            if short_mid is None or long_mid is None:
                print(f"Skipping {sym} {pos['expire_date']}: missing/wide leg quotes.")
                continue

            raw_debit = round(short_mid - long_mid, 2)
            if raw_debit < -0.05 or raw_debit > round(pos["width"] + 0.15, 2):
                print(f"Skipping {sym} {pos['expire_date']}: corrupted close debit {raw_debit}.")
                continue

            # Handle way-OTM near-zero spreads (winner) and deep-ITM slight mid noise (max loss)
            if raw_debit <= 0:
                if short_mid <= 0.05:
                    close_debit = 0.01
                else:
                    print(f"Skipping {sym} {pos['expire_date']}: inverted leg quotes ({short_mid} vs {long_mid}).")
                    continue
            else:
                close_debit = min(raw_debit, round(pos["width"], 2))

            has_day_close = any(
                order_covers_spread_close(
                    o, sym, pos["expire_date"], pos["short_strike"], pos["long_strike"]
                )
                for o in active_day_closes
            )
            day_close_note = (
                "\nℹ️ A DAY closing order is already working on this spread in Webull."
                if has_day_close
                else ""
            )

            entry_credit = abs(pos["entry_credit"])

            # Case 1: Profitable or Breakeven at <= DTE_TRIGGER -> lock in win & recycle buying power
            if entry_credit > 0 and close_debit <= entry_credit:
                pnl_pct = round((entry_credit - close_debit) / entry_credit * 100.0, 1)
                title = "21 DTE Winner — Close & Lock In" if close_debit < entry_credit else "21 DTE Scratch — Close & Redeploy"
                params = urlencode({
                    "mode": "close_21dte",
                    "reason": "21dte_win",
                    "ticker": sym,
                    "exp": pos["expire_date"],
                    "short": f"{pos['short_strike']:.2f}",
                    "long": f"{pos['long_strike']:.2f}",
                    "debit": f"{close_debit:.2f}",
                    "qty": pos["qty"],
                })
                send_telegram_text(
                    f"🟢 <b>{title}</b>\n"
                    f"<b>{sym}</b> {pos['expire_date']} ({dte_label}) | {strikes_txt} (x{pos['qty']})\n"
                    f"Entry: ${entry_credit:.2f} | Close Debit: <b>${close_debit:.2f}</b> (+{pnl_pct}%)\n"
                    f"Rule: Cancel 50% GTC and exit before late-cycle gamma accelerates.{day_close_note}",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "Approve Close Winner in App", "url": f"{streamlit_url}/?{params}"}]
                        ]
                    },
                )
                alerts_sent += 1
                print(f"CLOSE_WINNER: {sym} {pos['expire_date']} (+{pnl_pct}%).")
                continue

            missing_entry = entry_credit <= 0
            entry_warn = (
                "\n⚠️ Entry credit was not returned by broker—verify P&L in Webull before rolling (if profitable, run Step 1 only to close)."
                if missing_entry
                else ""
            )

            # Case 2: Tested / Losing (or unknown entry) -> check Roll Down & Out / Roll Out for credit
            roll = find_best_credit_roll(
                tk=tk,
                symbol=sym,
                cur_exp_date=exp_date,
                cur_dte=dte,
                close_debit=close_debit,
                cur_short=pos["short_strike"],
                width=pos["width"],
                today=today,
                existing_keys=existing_keys,
                chain_cache=chain_cache,
            )
            if roll:
                label = "Roll Down & Out" if roll["action"] == "ROLL_DOWN_AND_OUT" else "Roll Out"
                header = (
                    f"🟡 <b>21 DTE Review Needed — {label} Option Available</b>"
                    if missing_entry
                    else f"🔄 <b>21 DTE Tested — {label} for Credit</b>"
                )
                new_strikes_txt = f"{fmt_strike(roll['new_short'])}P/{fmt_strike(roll['new_long'])}P"
                new_gtc_est = max(0.01, round(roll["new_credit"] * 0.50, 2))
                params = urlencode({
                    "mode": "roll_21dte",
                    "ticker": sym,
                    "exp": pos["expire_date"],
                    "short": f"{pos['short_strike']:.2f}",
                    "long": f"{pos['long_strike']:.2f}",
                    "debit": f"{close_debit:.2f}",
                    "new_exp": roll["new_exp"],
                    "new_short": f"{roll['new_short']:.2f}",
                    "new_long": f"{roll['new_long']:.2f}",
                    "new_credit": f"{roll['new_credit']:.2f}",
                    "net_credit": f"{roll['net_credit']:.2f}",
                    "qty": pos["qty"],
                })
                send_telegram_text(
                    f"{header}\n"
                    f"Close: <b>{sym}</b> {pos['expire_date']} ({dte_label}) {strikes_txt} (~${close_debit:.2f} debit)\n"
                    f"Open: <b>{roll['new_exp']}</b> ({roll['new_dte']} DTE) {new_strikes_txt} (~${roll['new_credit']:.2f} credit)\n"
                    f"Est. Net Credit: <b>+${roll['net_credit']:.2f}</b> | New 50% GTC: ~${new_gtc_est:.2f}\n"
                    f"Guardrail: Confirm roll count is under {MAX_ROLLS} before approving.{entry_warn}{day_close_note}",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": f"Approve {label} (+${roll['net_credit']:.2f})", "url": f"{streamlit_url}/?{params}"}]
                        ]
                    },
                )
                alerts_sent += 1
                print(f"{roll['action']}: {sym} {pos['expire_date']} -> {roll['new_exp']} (+${roll['net_credit']:.2f}).")
            else:
                # Case 3: No net-credit roll -> never roll for a debit; exit cleanly
                header = (
                    "🟡 <b>21 DTE Review Needed — Close Position</b>"
                    if missing_entry
                    else "🔴 <b>21 DTE Tested — No Credit Roll Available</b>"
                )
                params = urlencode({
                    "mode": "close_21dte",
                    "reason": "21dte_loss",
                    "ticker": sym,
                    "exp": pos["expire_date"],
                    "short": f"{pos['short_strike']:.2f}",
                    "long": f"{pos['long_strike']:.2f}",
                    "debit": f"{close_debit:.2f}",
                    "qty": pos["qty"],
                })
                send_telegram_text(
                    f"{header}\n"
                    f"<b>{sym}</b> {pos['expire_date']} ({dte_label}) | {strikes_txt} (x{pos['qty']})\n"
                    f"Close Debit: <b>${close_debit:.2f}</b>\n"
                    f"Rule: Never roll for a debit. Cancel 50% GTC and close to cap loss.{entry_warn}{day_close_note}",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "Approve Controlled Exit in App", "url": f"{streamlit_url}/?{params}"}]
                        ]
                    },
                )
                alerts_sent += 1
                print(f"CLOSE_LOSER: {sym} {pos['expire_date']} @ ${close_debit:.2f}.")
        except Exception as exc:
            alert_errors += 1
            print(f"21 DTE check/alert failed for {sym} {pos['expire_date']}: {exc}")

    print(
        f"Done. Evaluated {evaluated}/{len(positions)} spread(s) <= {dte_trigger} DTE: "
        f"sent {alerts_sent} alert(s), {alert_errors} error(s)."
    )
    if alerts_sent == 0 and alert_errors > 0:
        raise RuntimeError(f"All {alert_errors} 21 DTE alert attempt(s) failed.")


if __name__ == "__main__":
    main()
