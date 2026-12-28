import math
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo
from webull_client import (
    TERMINAL_ORDER_STATUSES,
    api_cancel_option,
    api_get_open_orders,
    api_get_order_detail,
    api_place_option,
    api_replace_option,
    build_put_credit_spread_order,
    check_portfolio_guardrails,
    env_str,
    extract_list,
    fmt_strike,
    get_trade_client,
    is_regular_market_hours,
    normalize_option_price,
    order_covers_spread_close,
    send_telegram_text,
    unwrap_order_detail,
)

ET_TZ = ZoneInfo("America/New_York")
POLL_SECONDS = 15
MAX_REPLACE_ERRORS = 3
GTC_RETRIES = 3
MAX_RUNTIME_SECONDS = 40 * 60  # Exit cleanly before GitHub's 45-min job timeout


def safe_notify(text: str) -> None:
    """Sends Telegram updates without ever crashing an active order walk."""
    try:
        send_telegram_text(text)
    except Exception as exc:
        print(f"Telegram notification failed (continuing safely): {exc}")


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {}


def _get_filled_qty(detail: dict) -> int:
    raw = detail.get("filled_quantity")
    if raw is None or raw == "":
        raw = detail.get("filled_qty")
    try:
        val = float(raw or 0)
        return abs(int(val)) if math.isfinite(val) else 0
    except (TypeError, ValueError):
        return 0


def extract_fill_credit(detail: dict, fallback_px: float, spread_width: float) -> float:
    raw = detail.get("filled_price") or detail.get("avg_filled_price")
    val = normalize_option_price(raw, spread_width)
    return val if val > 0 else round(abs(fallback_px), 2)


def _has_existing_closing_order(
    client,
    account_id: str,
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
) -> bool:
    try:
        open_res = api_get_open_orders(client, account_id)
        if open_res.status_code != 200:
            return False
        orders = extract_list(_safe_json(open_res), ("orders", "items", "data"))
        return any(
            order_covers_spread_close(o, symbol, expire_date, short_strike, long_strike)
            for o in orders
        )
    except Exception:
        return False


def place_50pct_gtc_close_with_retry(
    client,
    account_id: str,
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
    filled_credit: float,
    qty: int,
    mode_tag: str,
) -> tuple[float, bool]:
    """Returns (gtc_price, already_covered_by_backup_watcher)."""
    gtc_px = max(0.01, round(abs(filled_credit) * 0.50, 2))

    if _has_existing_closing_order(client, account_id, symbol, expire_date, short_strike, long_strike):
        return gtc_px, True

    last_err = ""
    for attempt in range(1, GTC_RETRIES + 1):
        gtc_order = build_put_credit_spread_order(
            symbol=symbol,
            expire_date=expire_date,
            short_strike=short_strike,
            long_strike=long_strike,
            limit_price=gtc_px,
            qty=qty,
            is_closing=True,
            tif="GTC",
        )
        try:
            res = api_place_option(client, account_id, [gtc_order])
            if res.status_code in (200, 201):
                return gtc_px, False
            last_err = f"HTTP {res.status_code}: {res.text}"
        except Exception as exc:
            last_err = str(exc)

        print(f"GTC placement attempt {attempt}/{GTC_RETRIES} failed: {last_err}")
        time.sleep(5)
        if _has_existing_closing_order(client, account_id, symbol, expire_date, short_strike, long_strike):
            return gtc_px, True

    safe_notify(
        f"⚠️ <b>[{mode_tag}] Filled @ ${filled_credit:.2f}, Auto-GTC Retry Failed</b>\n"
        f"{symbol} {expire_date} {fmt_strike(short_strike)}P/{fmt_strike(long_strike)}P (x{qty})\n"
        f"Target GTC: ${gtc_px:.2f}. Backup 15-min watcher will retry automatically.\n"
        f"Error: {last_err[:160]}"
    )
    raise RuntimeError(f"GTC close placement failed after {GTC_RETRIES} attempts: {last_err}")


def handle_filled_if_any(
    client,
    account_id: str,
    detail: dict,
    fallback_px: float,
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
    qty: int,
    mode_tag: str,
    spread_label: str,
    context_note: str,
) -> bool:
    status = str(detail.get("status", "")).upper()
    filled_qty = _get_filled_qty(detail)
    if status != "FILLED" and filled_qty <= 0:
        return False

    eff_qty = qty if status == "FILLED" else min(qty, filled_qty)
    spread_width = round(short_strike - long_strike, 2)
    filled_credit = extract_fill_credit(detail, fallback_px, spread_width)
    gtc_px, already_covered = place_50pct_gtc_close_with_retry(
        client, account_id, symbol, expire_date, short_strike, long_strike, filled_credit, eff_qty, mode_tag
    )
    gtc_note = (
        "50% GTC already active via backup watcher."
        if already_covered
        else f"GTC Buy-to-Close: <b>${gtc_px:.2f}</b>"
    )
    safe_notify(
        f"✅ <b>[{mode_tag}] {context_note} ({eff_qty}/{qty}) + 50% GTC Armed</b>\n"
        f"{spread_label}\n"
        f"Actual Fill: <b>${filled_credit:.2f}</b> → {gtc_note}\n"
        f"2x Loss Alert armed at: <b>${filled_credit * 2:.2f}</b>"
    )
    return True


def _poll_until_terminal_after_cancel(client, account_id: str, client_order_id: str, fallback_detail: dict) -> dict:
    """Waits up to 9s after cancel so late fills or async broker cancellations are captured accurately."""
    latest = fallback_detail
    for _ in range(3):
        time.sleep(3)
        try:
            res = api_get_order_detail(client, account_id, client_order_id)
            if res.status_code == 200:
                latest = unwrap_order_detail(_safe_json(res)) or latest
                if str(latest.get("status", "")).upper() in TERMINAL_ORDER_STATUSES:
                    return latest
        except Exception:
            pass
    return latest


def run_walker() -> None:
    account_id = env_str("WEBULL_ACCOUNT_ID")
    symbol = env_str("SYMBOL").upper()
    expire_date = env_str("EXPIRE_DATE")
    if not all((account_id, symbol, expire_date)):
        raise ValueError("Missing required WEBULL_ACCOUNT_ID, SYMBOL, or EXPIRE_DATE.")

    use_sandbox = (env_str("USE_SANDBOX") or "true").lower() in ("true", "1", "yes")
    short_strike = float(env_str("SHORT_STRIKE"))
    long_strike = float(env_str("LONG_STRIKE"))
    start_credit = round(float(env_str("START_CREDIT")), 2)
    floor_credit = round(float(env_str("FLOOR_CREDIT")), 2)
    qty = int(env_str("QTY") or "1")
    step = round(float(env_str("STEP") or "0.01"), 2)
    interval_sec = int(env_str("INTERVAL_SEC") or "90")
    on_floor = (env_str("ON_FLOOR_ACTION") or "rest").lower()

    if floor_credit > start_credit:
        raise ValueError("FLOOR_CREDIT cannot exceed START_CREDIT.")
    if step < 0.01:
        raise ValueError("STEP must be at least $0.01.")
    if interval_sec < POLL_SECONDS:
        raise ValueError(f"INTERVAL_SEC must be at least {POLL_SECONDS} seconds.")

    client = get_trade_client(use_sandbox=use_sandbox)
    mode_tag = "SANDBOX" if use_sandbox else "LIVE"
    spread_label = f"{symbol} {expire_date} {fmt_strike(short_strike)}P/{fmt_strike(long_strike)}P"
    started_during_rth = is_regular_market_hours()
    run_start_ts = time.monotonic()

    try:
        check_portfolio_guardrails(
            client, account_id, symbol, expire_date, short_strike, long_strike, floor_credit, qty
        )
    except Exception as exc:
        safe_notify(f"🛑 <b>[{mode_tag}] Order Blocked by Guardrail</b>\n{exc}")
        raise

    current_px = start_credit
    open_order = build_put_credit_spread_order(
        symbol=symbol,
        expire_date=expire_date,
        short_strike=short_strike,
        long_strike=long_strike,
        limit_price=current_px,
        qty=qty,
        is_closing=False,
        tif="DAY",
    )
    client_order_id = open_order["client_order_id"]

    res = api_place_option(client, account_id, [open_order])
    if res.status_code not in (200, 201):
        msg = f"❌ Failed to place {spread_label}: HTTP {res.status_code} {res.text}"
        safe_notify(msg)
        raise RuntimeError(msg)

    safe_notify(
        f"🚀 <b>[{mode_tag}] Walking Order Started</b>\n"
        f"{spread_label} (x{qty})\n"
        f"Start: <b>${start_credit:.2f}</b> | Floor: <b>${floor_credit:.2f}</b> | "
        f"-${step:.2f} every {interval_sec}s"
    )

    consecutive_replace_errors = 0
    last_good_detail: dict = {}

    while True:
        elapsed = 0
        while elapsed < interval_sec:
            sleep_chunk = min(POLL_SECONDS, interval_sec - elapsed)
            time.sleep(sleep_chunk)
            elapsed += sleep_chunk

            try:
                detail_res = api_get_order_detail(client, account_id, client_order_id)
            except Exception as exc:
                print(f"Transient network error polling order detail: {exc}")
                continue

            if detail_res.status_code != 200:
                print(f"Order detail check returned {detail_res.status_code}: {detail_res.text}")
                continue

            parsed = unwrap_order_detail(_safe_json(detail_res))
            if parsed:
                last_good_detail = parsed

            status = str(last_good_detail.get("status", "")).upper()
            print(f"[{elapsed}s @ ${current_px:.2f}] Status: {status}")

            if status == "FILLED":
                handle_filled_if_any(
                    client, account_id, last_good_detail, current_px,
                    symbol, expire_date, short_strike, long_strike, qty,
                    mode_tag, spread_label, "Filled",
                )
                return

            if status in ("CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"):
                if handle_filled_if_any(
                    client, account_id, last_good_detail, current_px,
                    symbol, expire_date, short_strike, long_strike, qty,
                    mode_tag, spread_label, f"Partial Fill Before {status}",
                ):
                    return
                safe_notify(
                    f"⚠️ <b>[{mode_tag}] Order {status}</b>\n"
                    f"{spread_label} @ ${current_px:.2f}"
                )
                return

            if started_during_rth and datetime.now(ET_TZ).time() >= dtime(16, 1):
                if handle_filled_if_any(
                    client, account_id, last_good_detail, current_px,
                    symbol, expire_date, short_strike, long_strike, qty,
                    mode_tag, spread_label, "Filled at Market Close",
                ):
                    return
                safe_notify(
                    f"🔔 <b>[{mode_tag}] Market Closed — Walker Stopped</b>\n"
                    f"{spread_label} ended the session unfilled at ${current_px:.2f}."
                )
                return

            if (time.monotonic() - run_start_ts) >= MAX_RUNTIME_SECONDS:
                if handle_filled_if_any(
                    client, account_id, last_good_detail, current_px,
                    symbol, expire_date, short_strike, long_strike, qty,
                    mode_tag, spread_label, "Filled Before Timeout",
                ):
                    return
                safe_notify(
                    f"⏱️ <b>[{mode_tag}] 40-Min Walk Cap Reached</b>\n"
                    f"{spread_label} left resting at <b>${current_px:.2f}</b>.\n"
                    f"Backup GTC watcher will catch it if it fills later."
                )
                return

        next_px = round(current_px - step, 2)
        if next_px < floor_credit:
            if on_floor == "cancel":
                try:
                    api_cancel_option(client, account_id, client_order_id)
                except Exception as exc:
                    print(f"Floor cancel request error: {exc}")
                final_detail = _poll_until_terminal_after_cancel(
                    client, account_id, client_order_id, last_good_detail
                )
                if handle_filled_if_any(
                    client, account_id, final_detail, current_px,
                    symbol, expire_date, short_strike, long_strike, qty,
                    mode_tag, spread_label, "Filled at Floor",
                ):
                    return
                safe_notify(
                    f"🛑 <b>[{mode_tag}] Floor Reached — Order Canceled</b>\n"
                    f"{spread_label} did not fill at floor ${floor_credit:.2f}."
                )
            else:
                partial_qty = _get_filled_qty(last_good_detail)
                partial_note = (
                    f" ({partial_qty}/{qty} already filled; backup GTC watcher will cover it)"
                    if partial_qty > 0
                    else ""
                )
                safe_notify(
                    f"⏳ <b>[{mode_tag}] Resting at Floor (${current_px:.2f})</b>\n"
                    f"{spread_label} left open for the day{partial_note}.\n"
                    f"Backup GTC watcher will catch it if it fills later."
                )
            return

        if not last_good_detail:
            print(f"No order detail retrieved yet at ${current_px:.2f}; waiting another interval before replacing.")
            continue

        legs_for_replace = [
            {"id": str(leg.get("id") or leg.get("leg_id")), "quantity": str(qty)}
            for leg in (last_good_detail.get("legs") or [])
            if (leg.get("id") or leg.get("leg_id"))
        ]
        if len(legs_for_replace) != 2:
            msg = f"⚠️ Missing leg IDs for replace_order on {spread_label}. Leaving order resting at ${current_px:.2f}."
            safe_notify(msg)
            print(msg, last_good_detail)
            return

        modify_payload = [
            {
                "client_order_id": client_order_id,
                "quantity": str(qty),
                "limit_price": f"{next_px:.2f}",
                "legs": legs_for_replace,
            }
        ]
        try:
            rep_res = api_replace_option(client, account_id, modify_payload)
            replace_ok = rep_res.status_code in (200, 201)
            rep_err_text = rep_res.text
        except Exception as exc:
            replace_ok = False
            rep_err_text = str(exc)

        if not replace_ok:
            consecutive_replace_errors += 1
            print(f"Replace error {consecutive_replace_errors}/{MAX_REPLACE_ERRORS} at ${next_px:.2f}: {rep_err_text}")
            if consecutive_replace_errors >= MAX_REPLACE_ERRORS:
                try:
                    check_res = api_get_order_detail(client, account_id, client_order_id)
                    if check_res.status_code == 200 and handle_filled_if_any(
                        client, account_id, unwrap_order_detail(_safe_json(check_res)), current_px,
                        symbol, expire_date, short_strike, long_strike, qty,
                        mode_tag, spread_label, "Filled",
                    ):
                        return
                except Exception:
                    pass
                safe_notify(
                    f"⚠️ <b>[{mode_tag}] Walker Stopped After {MAX_REPLACE_ERRORS} Replace Errors</b>\n"
                    f"{spread_label} left resting at ${current_px:.2f}.\n"
                    f"Check Webull app or backup GTC watcher."
                )
                return
            continue

        consecutive_replace_errors = 0
        current_px = next_px
        print(f"Walked limit credit down to ${current_px:.2f}")


if __name__ == "__main__":
    run_walker()
