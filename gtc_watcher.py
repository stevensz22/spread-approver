import json
import math
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf
from webull_client import (
    TERMINAL_ORDER_STATUSES,
    api_get_open_orders,
    api_place_option,
    build_put_credit_spread_order,
    env_str,
    extract_list,
    fetch_vertical_positions,
    fmt_strike,
    get_trade_client,
    is_regular_market_hours,
    order_covers_spread_close,
    send_telegram_text,
)

EMERGENCY_MULTIPLIER = 2.0  # Alerts when close debit >= 2x entry credit (-1x credit loss)
MAX_LEG_BID_ASK_GAP = 0.50
REQUIRED_CHAIN_COLS = {"strike", "bid", "ask"}
ET_TZ = ZoneInfo("America/New_York")
STATE_FILE = Path("sent_emergency_alerts.json")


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


def _order_remaining_qty(order: dict) -> int:
    raw_total = order.get("total_quantity")
    if raw_total is None or raw_total == "":
        raw_total = order.get("quantity")
    raw_filled = order.get("filled_quantity")
    if raw_filled is None or raw_filled == "":
        raw_filled = order.get("filled_qty")
    total_f = safe_float(raw_total)
    filled_f = safe_float(raw_filled) or 0.0
    total_qty = abs(int(total_f)) if total_f is not None else 1
    filled_qty = abs(int(filled_f))
    return max(0, total_qty - filled_qty)


def _is_expired(expire_date: str, today_date) -> bool:
    try:
        exp_d = datetime.strptime(str(expire_date)[:10], "%Y-%m-%d").date()
        return exp_d < today_date
    except ValueError:
        return True


def load_sent_emergency(today_str: str) -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("date") == today_str and isinstance(data.get("sent"), list):
            return {str(item) for item in data["sent"]}
    except (json.JSONDecodeError, OSError):
        pass
    return set()


def save_sent_emergency(today_str: str, sent: set[str]) -> None:
    STATE_FILE.write_text(
        json.dumps({"date": today_str, "sent": sorted(sent)}, indent=2),
        encoding="utf-8",
    )


def _get_clean_puts(symbol: str, expire_date: str, chain_cache: dict) -> pd.DataFrame | None:
    key = (symbol, expire_date)
    if key in chain_cache:
        return chain_cache[key]

    try:
        chain = yf.Ticker(symbol).option_chain(expire_date)
        raw_puts = chain.puts.copy() if chain and chain.puts is not None else pd.DataFrame()
    except Exception as exc:
        print(f"Quote fetch skipped for {symbol} {expire_date}: {exc}")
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


def place_missing_gtc_orders(client, account_id: str, positions: list[dict], today_date) -> int:
    """Places 50% GTC closing orders for any uncovered quantity on active vertical spreads."""
    if not positions:
        return 0

    try:
        open_res = api_get_open_orders(client, account_id)
    except Exception as exc:
        print(f"Could not query open orders (network error): {exc}")
        return 0

    if open_res.status_code != 200:
        print("Could not query open orders:", open_res.status_code, open_res.text)
        return 0

    raw_orders = extract_list(_safe_json(open_res), ("orders", "items", "data"))
    active_orders = [
        o for o in raw_orders
        if str(o.get("status", "")).upper() not in TERMINAL_ORDER_STATUSES
    ]

    placed_count = 0
    extra_covered_qty: dict[tuple, int] = {}

    for pos in positions:
        if _is_expired(pos["expire_date"], today_date):
            continue

        sig = (
            pos["symbol"],
            pos["expire_date"],
            round(pos["short_strike"], 2),
            round(pos["long_strike"], 2),
        )
        covered_qty = extra_covered_qty.get(sig, 0)
        for o in active_orders:
            if order_covers_spread_close(
                o, pos["symbol"], pos["expire_date"], pos["short_strike"], pos["long_strike"]
            ):
                covered_qty += _order_remaining_qty(o)

        missing_qty = pos["qty"] - covered_qty
        if missing_qty <= 0:
            continue

        entry_credit = abs(pos["entry_credit"])
        if entry_credit <= 0 or entry_credit >= pos["width"]:
            print(
                f"Skipping backup GTC for {pos['symbol']} {pos['expire_date']}: "
                f"invalid entry credit {entry_credit}."
            )
            continue

        gtc_px = max(0.01, round(entry_credit * 0.50, 2))
        try:
            gtc_order = build_put_credit_spread_order(
                symbol=pos["symbol"],
                expire_date=pos["expire_date"],
                short_strike=pos["short_strike"],
                long_strike=pos["long_strike"],
                limit_price=gtc_px,
                qty=missing_qty,
                is_closing=True,
                tif="GTC",
            )
            res = api_place_option(client, account_id, [gtc_order])
        except Exception as exc:
            print(f"Backup GTC placement error for {sig}: {exc}")
            continue

        if res.status_code in (200, 201):
            extra_covered_qty[sig] = extra_covered_qty.get(sig, 0) + missing_qty
            placed_count += 1
            try:
                send_telegram_text(
                    f"🛡️ <b>Backup 50% GTC Placed</b>\n"
                    f"{pos['symbol']} {pos['expire_date']} "
                    f"{fmt_strike(pos['short_strike'])}P/{fmt_strike(pos['long_strike'])}P (x{missing_qty}) "
                    f"entry @ ${entry_credit:.2f} → GTC Close @ <b>${gtc_px:.2f}</b>"
                )
            except Exception as exc:
                print(f"Backup GTC Telegram notify failed: {exc}")
        else:
            print(f"Failed backup GTC for {sig} ({res.status_code}): {res.text}")

    return placed_count


def check_emergency_losses(positions: list[dict], today_str: str, today_date) -> tuple[int, int]:
    """Monitors open spreads for 2x entry credit close debit (1x credit loss) with daily dedupe."""
    streamlit_url = normalize_base_url(env_str("STREAMLIT_APP_URL"))
    sent_today = load_sent_emergency(today_str)
    chain_cache: dict = {}
    alerts_sent = 0
    alert_errors = 0

    for pos in positions:
        if _is_expired(pos["expire_date"], today_date):
            continue

        entry_credit = abs(pos["entry_credit"])
        width = pos["width"]
        if entry_credit <= 0 or entry_credit >= width:
            continue

        spread_id = (
            f"{pos['symbol']}|{pos['expire_date']}|"
            f"{pos['short_strike']:.2f}|{pos['long_strike']:.2f}"
        )
        if spread_id in sent_today:
            continue

        try:
            puts = _get_clean_puts(pos["symbol"], pos["expire_date"], chain_cache)
            if puts is None or puts.empty:
                continue

            s_row = puts[puts["strike"] == round(pos["short_strike"], 2)]
            l_row = puts[puts["strike"] == round(pos["long_strike"], 2)]
            if s_row.empty or l_row.empty:
                continue

            s_bid = safe_float(s_row.iloc[0]["bid"])
            s_ask = safe_float(s_row.iloc[0]["ask"])
            l_bid = safe_float(l_row.iloc[0]["bid"])
            l_ask = safe_float(l_row.iloc[0]["ask"])
            if None in (s_bid, s_ask, l_bid, l_ask):
                continue
            if (s_ask - s_bid) > MAX_LEG_BID_ASK_GAP or (l_ask - l_bid) > MAX_LEG_BID_ASK_GAP:
                print(f"Skipping wide/stale quote for {spread_id}.")
                continue

            raw_debit = round(((s_bid + s_ask) / 2.0) - ((l_bid + l_ask) / 2.0), 2)
            if raw_debit <= 0 or raw_debit > round(width + 0.15, 2):
                continue

            # Clamp slight deep-ITM mid noise to max spread width so flash crashes still trigger
            close_debit = min(raw_debit, round(width, 2))

            raw_trigger = round(entry_credit * EMERGENCY_MULTIPLIER, 2)
            width_cap = round(width * 0.90, 2)
            trigger_px = min(raw_trigger, width_cap) if width_cap > entry_credit else round(width * 0.95, 2)

            if close_debit < trigger_px:
                continue

            loss_dollars = round((close_debit - entry_credit) * 100 * pos["qty"], 2)
            params = urlencode({
                "mode": "close_21dte",
                "reason": "emergency_2x",
                "ticker": pos["symbol"],
                "exp": pos["expire_date"],
                "short": f"{pos['short_strike']:.2f}",
                "long": f"{pos['long_strike']:.2f}",
                "debit": f"{close_debit:.2f}",
                "qty": pos["qty"],
            })
            reply_markup = (
                {
                    "inline_keyboard": [
                        [{"text": "Cancel GTC & Close Loss in App", "url": f"{streamlit_url}/?{params}"}]
                    ]
                }
                if streamlit_url
                else None
            )
            send_telegram_text(
                f"🚨 <b>2x Loss Cap Triggered</b>\n"
                f"<b>{pos['symbol']}</b> {pos['expire_date']} "
                f"{fmt_strike(pos['short_strike'])}P/{fmt_strike(pos['long_strike'])}P (x{pos['qty']})\n"
                f"Entry Credit: ${entry_credit:.2f} | Current Close: <b>${close_debit:.2f}</b> (-${loss_dollars:.0f})\n"
                f"Tap below to cancel resting 50% GTC and cut the loss early.",
                reply_markup=reply_markup,
            )
            sent_today.add(spread_id)
            save_sent_emergency(today_str, sent_today)
            alerts_sent += 1
        except Exception as exc:
            alert_errors += 1
            print(f"Emergency check/alert failed for {spread_id}: {exc}")

    save_sent_emergency(today_str, sent_today)
    return alerts_sent, alert_errors


def main() -> None:
    now_et = datetime.now(ET_TZ)
    today_date = now_et.date()
    today_str = today_date.strftime("%Y-%m-%d")

    is_scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    if is_scheduled and not is_regular_market_hours(end_minute_buffer=5):
        print("Market closed or holiday. Skipping scheduled GTC/risk check.")
        save_sent_emergency(today_str, load_sent_emergency(today_str))
        return

    account_id = env_str("WEBULL_ACCOUNT_ID")
    if not account_id:
        raise ValueError("Missing WEBULL_ACCOUNT_ID secret.")
    if not env_str("TELEGRAM_BOT_TOKEN") or not env_str("TELEGRAM_CHAT_ID"):
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")

    use_sandbox = (env_str("USE_SANDBOX") or "true").lower() in ("true", "1", "yes")
    client = get_trade_client(use_sandbox=use_sandbox)
    positions = fetch_vertical_positions(client, account_id)

    placed_gtcs = place_missing_gtc_orders(client, account_id, positions, today_date)
    alerts_sent, alert_errors = check_emergency_losses(positions, today_str, today_date)

    print(
        f"Done. Inspected {len(positions)} open spread(s): "
        f"placed {placed_gtcs} backup GTC(s), sent {alerts_sent} 2x loss alert(s)."
    )
    if alerts_sent == 0 and alert_errors > 0:
        raise RuntimeError(f"All {alert_errors} emergency alert check(s) failed.")


if __name__ == "__main__":
    main()
