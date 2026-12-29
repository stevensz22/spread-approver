import inspect
import math
import os
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv
from webull.core.client import ApiClient
from webull.trade.trade_client import TradeClient

load_dotenv()

ET_TZ = ZoneInfo("America/New_York")

# Hard safety caps for $3,000 account ($2-wide Max Profit Model)
MAX_BP_ALLOCATION = 0.50          # $1,500 max combined risk on $3,000
MAX_OPEN_SPREADS = 6              # Safe cap for $2-wide spreads
MAX_CONTRACTS = 2                 # Per-order safety cap
MAX_SINGLE_ORDER_LOSS = 500.00    # Per-order hard max loss cap ($)
EQUITY_INDEX_BUCKET = {"SPY", "QQQ", "IWM", "XLF"}
MAX_CORRELATED_INDEX_SPREADS = 2  # Leaves room for GLD / XLE

TERMINAL_ORDER_STATUSES = {"FILLED", "CANCELLED", "CANCELED", "REJECTED", "EXPIRED", "FAILED"}


def env_str(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def get_account_equity() -> float:
    return float(env_str("ACCOUNT_EQUITY") or "3000")


def fmt_strike(strike: float) -> str:
    """Formats 560.0 as '560' while preserving half-dollar strikes like '44.5'."""
    return f"{round(float(strike), 2):g}"


def _norm_exp(raw_exp) -> str:
    return str(raw_exp or "").strip()[:10]


def _get_leg_strike(leg: dict) -> float | None:
    """Orders return 'strike_price'; Account Positions return 'option_exercise_price'."""
    raw = leg.get("strike_price")
    if raw is None or raw == "":
        raw = leg.get("option_exercise_price")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return round(val, 2) if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _get_order_total_qty(order: dict) -> int:
    """Order responses return 'total_quantity'; request payloads use 'quantity'."""
    raw = order.get("total_quantity")
    if raw is None or raw == "":
        raw = order.get("quantity")
    try:
        return abs(int(float(raw or 1)))
    except (TypeError, ValueError):
        return 1


def _flatten_order_wrapper(item: dict) -> dict:
    """Flattens Webull OpenAPI v3 nested order payloads (where details live inside item['orders'][0])."""
    if not isinstance(item, dict):
        return item

    nested_list = item.get("orders")
    if isinstance(nested_list, list) and nested_list and isinstance(nested_list[0], dict):
        nested = nested_list[0]
        merged = {**item, **nested}
        if not merged.get("client_order_id"):
            merged["client_order_id"] = item.get("client_order_id")
        if not merged.get("order_id"):
            merged["order_id"] = item.get("order_id")
        if not merged.get("combo_type"):
            merged["combo_type"] = item.get("combo_type")
    else:
        merged = item

    # Backfill symbol from legs[0] if missing at top level (common on multi-leg options)
    legs = merged.get("legs")
    if not merged.get("symbol") and isinstance(legs, list) and legs and isinstance(legs[0], dict):
        leg_sym = legs[0].get("symbol") or legs[0].get("underlying_symbol")
        if leg_sym:
            merged = {**merged, "symbol": leg_sym}

    return merged


def extract_list(raw, keys: tuple[str, ...] = ("orders", "positions", "items", "data", "accounts")) -> list:
    items = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for k in keys:
            val = raw.get(k)
            if isinstance(val, list):
                items = val
                break
    return [_flatten_order_wrapper(i) if isinstance(i, dict) else i for i in items]


def unwrap_order_detail(raw) -> dict:
    if isinstance(raw, list):
        return _flatten_order_wrapper(raw[0]) if raw and isinstance(raw[0], dict) else {}
    if isinstance(raw, dict):
        if isinstance(raw.get("orders"), list) and raw["orders"] and isinstance(raw["orders"][0], dict):
            return _flatten_order_wrapper(raw)
        for k in ("items", "data"):
            val = raw.get(k)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return _flatten_order_wrapper(val[0])
            if isinstance(val, dict) and ("status" in val or "client_order_id" in val or "orders" in val):
                return _flatten_order_wrapper(val)
        return _flatten_order_wrapper(raw)
    return {}


def normalize_option_price(raw_val, spread_width: float) -> float:
    """Normalizes per-share option credit/debit and guards against NaN or x100 scaling."""
    try:
        val = abs(float(raw_val)) if raw_val is not None and raw_val != "" else 0.0
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0:
        return 0.0
    if spread_width > 0 and val >= spread_width and (val / 100.0) < spread_width:
        val = val / 100.0
    return round(val, 2)


# --- US NYSE Market Calendar Helpers ---
def _easter_sunday(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month // 12), (month % 12) + 1, 1) - timedelta(days=1)
    offset = (nxt.weekday() - weekday) % 7
    return nxt - timedelta(days=offset)


def is_us_market_holiday(day: date | None = None) -> bool:
    d = day or datetime.now(ET_TZ).date()
    y = d.year
    holidays = {
        _observed(date(y, 1, 1)),               # New Year's Day
        _nth_weekday(y, 1, 0, 3),               # MLK Day
        _nth_weekday(y, 2, 0, 3),               # Presidents' Day
        _easter_sunday(y) - timedelta(days=2),  # Good Friday
        _last_weekday(y, 5, 0),                 # Memorial Day
        _observed(date(y, 6, 19)),              # Juneteenth
        _observed(date(y, 7, 4)),               # Independence Day
        _nth_weekday(y, 9, 0, 1),               # Labor Day
        _nth_weekday(y, 11, 3, 4),              # Thanksgiving
        _observed(date(y, 12, 25)),             # Christmas
    }
    if date(y + 1, 1, 1).weekday() == 5:
        holidays.add(date(y, 12, 31))
    return d in holidays


def is_regular_market_hours(end_minute_buffer: int = 0) -> bool:
    now_et = datetime.now(ET_TZ)
    if now_et.weekday() >= 5 or is_us_market_holiday(now_et.date()):
        return False
    end_t = dtime(16, min(59, max(0, end_minute_buffer)))
    return dtime(9, 30) <= now_et.time() <= end_t


# --- Webull Client & SDK-Version-Safe Wrappers ---
def get_trade_client(use_sandbox: bool = True) -> TradeClient:
    app_key = env_str("WEBULL_APP_KEY")
    app_secret = env_str("WEBULL_APP_SECRET")
    if not app_key or not app_secret:
        raise ValueError("Missing WEBULL_APP_KEY or WEBULL_APP_SECRET.")
    api_client = ApiClient(app_key, app_secret, "us")
    endpoint = "api.sandbox.webull.com" if use_sandbox else "api.webull.com"
    api_client.add_endpoint("us", endpoint)
    return TradeClient(api_client)


def get_order_api(client: TradeClient):
    return getattr(client, "order_v3", None) or getattr(client, "order_v2", None) or client.order


def get_account_api(client: TradeClient):
    return getattr(client, "account_v2", None) or client.account


def _resolve_method(api_obj, names: tuple[str, ...]):
    for name in names:
        fn = getattr(api_obj, name, None)
        if callable(fn):
            return fn
    available = [m for m in dir(api_obj) if not m.startswith("_")]
    raise AttributeError(
        f"None of {names} found on {type(api_obj).__name__}. Available: {available}"
    )


def api_get_account_list(client: TradeClient):
    fn = _resolve_method(get_account_api(client), ("get_account_list", "list_accounts"))
    return fn()


def api_get_account_position(client: TradeClient, account_id: str):
    fn = _resolve_method(
        get_account_api(client),
        ("get_account_position", "get_account_positions", "list_account_positions"),
    )
    return fn(account_id)


def api_preview_option(client: TradeClient, account_id: str, orders: list[dict]):
    fn = _resolve_method(get_order_api(client), ("preview_order", "preview_option"))
    return fn(account_id, orders)


def api_place_option(client: TradeClient, account_id: str, orders: list[dict]):
    fn = _resolve_method(get_order_api(client), ("place_order", "place_option"))
    return fn(account_id, orders)


def api_replace_option(client: TradeClient, account_id: str, modify_orders: list[dict]):
    fn = _resolve_method(get_order_api(client), ("replace_order", "replace_option"))
    return fn(account_id, modify_orders)


def api_cancel_option(client: TradeClient, account_id: str, client_order_id: str):
    fn = _resolve_method(get_order_api(client), ("cancel_order", "cancel_option"))
    return fn(account_id, client_order_id)


def api_get_order_detail(client: TradeClient, account_id: str, client_order_id: str):
    fn = _resolve_method(get_order_api(client), ("get_order_detail", "get_order_details"))
    return fn(account_id, client_order_id)


def api_get_open_orders(client: TradeClient, account_id: str):
    fn = _resolve_method(
        get_order_api(client),
        ("list_open_orders", "get_open_orders", "get_order_open"),
    )
    return fn(account_id)


def api_get_order_history(client: TradeClient, account_id: str, lookback_days: int = 65):
    """Requests up to 65 days of history (default API window is only 7 days) when SDK supports date params."""
    fn = _resolve_method(
        get_order_api(client),
        ("list_order_history", "get_order_history", "get_order_history_request"),
    )
    today = datetime.now(ET_TZ).date()
    start_str = (today - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    end_str = today.strftime("%Y-%m-%d")
    try:
        params = inspect.signature(fn).parameters
        kwargs = {}
        if "start_date" in params:
            kwargs["start_date"] = start_str
        if "end_date" in params:
            kwargs["end_date"] = end_str
        if kwargs:
            return fn(account_id, **kwargs)
    except Exception:
        pass
    return fn(account_id)


def _is_put_leg(leg: dict) -> bool:
    return str(leg.get("option_type") or "").upper() in ("PUT", "P")


def is_closing_vertical_order(order: dict) -> bool:
    if order.get("option_strategy") != "VERTICAL":
        return False
    intent = str(order.get("position_intent") or "").upper()
    side = str(order.get("side") or "").upper()
    return intent == "BUY_TO_CLOSE" or (not intent and side == "BUY")


def is_opening_vertical_order(order: dict) -> bool:
    if order.get("option_strategy") != "VERTICAL":
        return False
    intent = str(order.get("position_intent") or "").upper()
    side = str(order.get("side") or "").upper()
    return intent == "SELL_TO_OPEN" or (not intent and side == "SELL")


def order_covers_spread_close(
    order: dict,
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
) -> bool:
    """Returns True if an open 2-leg closing vertical order is already covering this spread."""
    legs = order.get("legs") or []
    sym_u = symbol.upper()
    exp_norm = _norm_exp(expire_date)
    s_k, l_k = round(short_strike, 2), round(long_strike, 2)

    if is_closing_vertical_order(order) and len(legs) == 2:
        strikes = [_get_leg_strike(l) for l in legs]
        if any(s is None for s in strikes):
            return False
        o_sym = (order.get("symbol") or legs[0].get("symbol") or "").upper()
        o_exp = _norm_exp(legs[0].get("option_expire_date"))
        return o_sym == sym_u and o_exp == exp_norm and sorted(strikes) == sorted([l_k, s_k])

    return False


def _is_explicitly_put_debit_spread(pos: dict, legs: list[dict]) -> bool:
    """Detects a Bear Put Debit Spread (long higher strike, short lower strike) so we never mismanage it."""
    parsed = []
    for l in legs:
        strike = _get_leg_strike(l)
        if strike is None:
            return False
        side = str(l.get("side") or l.get("position_side") or "").upper()
        try:
            q = float(l.get("quantity") or 0)
        except (TypeError, ValueError):
            q = 0.0
        parsed.append((strike, q, side))

    parsed.sort(key=lambda x: x[0])  # [0] = lower strike, [1] = higher strike
    low_k, low_q, low_side = parsed[0]
    high_k, high_q, high_side = parsed[1]

    if high_q > 0 and low_q < 0:
        return True
    if high_side in ("BUY", "LONG") and low_side in ("SELL", "SHORT"):
        return True
    return False


def _extract_flat_put_leg(pos: dict) -> dict | None:
    """Extracts a single PUT leg whether Webull wraps SINGLE options in legs[0] or flat at top level."""
    legs = pos.get("legs") or []
    leg = legs[0] if len(legs) == 1 and isinstance(legs[0], dict) else pos
    if not _is_put_leg(leg):
        return None

    strike = _get_leg_strike(leg)
    exp_str = _norm_exp(leg.get("option_expire_date") or pos.get("option_expire_date"))
    symbol = (pos.get("symbol") or leg.get("symbol") or pos.get("underlying_symbol") or "").upper()
    qty_raw = leg.get("quantity")
    if qty_raw is None or qty_raw == "":
        qty_raw = pos.get("quantity")
    if strike is None or len(exp_str) != 10 or not symbol or qty_raw is None or qty_raw == "":
        return None

    qty = int(float(qty_raw))
    if qty == 0:
        return None

    side = str(
        leg.get("side")
        or leg.get("position_side")
        or pos.get("side")
        or pos.get("position_side")
        or ""
    ).upper()
    if side in ("SHORT", "SELL") and qty > 0:
        qty = -qty

    raw_cost = pos.get("cost_price") or pos.get("unit_cost") or pos.get("avg_cost") or leg.get("cost_price") or 0
    try:
        cost_val = abs(float(raw_cost))
        if not math.isfinite(cost_val):
            cost_val = 0.0
    except (TypeError, ValueError):
        cost_val = 0.0

    return {
        "symbol": symbol,
        "expire_date": exp_str,
        "strike": strike,
        "qty": qty,
        "cost_price": cost_val,
    }


def _enrich_missing_entry_credits(
    client: TradeClient, account_id: str, verticals: list[dict]
) -> None:
    """Backfills entry_credit from 65-day SELL_TO_OPEN history if position cost_price is missing."""
    needs_lookup = [v for v in verticals if v["entry_credit"] <= 0]
    if not needs_lookup:
        return

    try:
        hist_res = api_get_order_history(client, account_id, lookback_days=65)
        if hist_res.status_code != 200:
            return
        hist_orders = extract_list(hist_res.json(), ("orders", "items", "data"))
    except Exception:
        return

    fill_lookup: dict[tuple, float] = {}
    for o in hist_orders:
        if not is_opening_vertical_order(o):
            continue
        if str(o.get("status", "")).upper() != "FILLED":
            continue
        legs = o.get("legs") or []
        if len(legs) != 2:
            continue
        strikes = [_get_leg_strike(l) for l in legs]
        if any(s is None for s in strikes):
            continue
        strikes.sort()
        width = round(strikes[1] - strikes[0], 2)
        sym = (o.get("symbol") or legs[0].get("symbol") or "").upper()
        exp = _norm_exp(legs[0].get("option_expire_date"))
        px = normalize_option_price(
            o.get("filled_price") or o.get("avg_filled_price") or o.get("limit_price"),
            width,
        )
        if px > 0 and len(exp) == 10:
            fill_lookup[(sym, exp, strikes[0], strikes[1])] = px

    for v in needs_lookup:
        key = (v["symbol"], v["expire_date"], round(v["long_strike"], 2), round(v["short_strike"], 2))
        if key in fill_lookup:
            v["entry_credit"] = fill_lookup[key]
            v["max_risk"] = round(max(0.0, (v["width"] - v["entry_credit"]) * 100 * v["qty"]), 2)


def fetch_vertical_positions(client: TradeClient, account_id: str) -> list[dict]:
    """Returns open 2-leg put credit spreads whether Webull returns grouped combos or SINGLE legs."""
    pos_res = api_get_account_position(client, account_id)
    if pos_res.status_code != 200:
        raise RuntimeError(
            f"Failed to fetch positions ({pos_res.status_code}): {pos_res.text}"
        )

    items = extract_list(pos_res.json(), ("positions", "items", "data"))
    verticals = []
    flat_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)

    for pos in items:
        legs = pos.get("legs") or []
        if pos.get("option_strategy") == "VERTICAL" and len(legs) == 2:
            if any(not _is_put_leg(l) for l in legs):
                continue
            strikes = [_get_leg_strike(l) for l in legs]
            if any(s is None for s in strikes):
                continue
            if _is_explicitly_put_debit_spread(pos, legs):
                continue
            exp_str = _norm_exp(legs[0].get("option_expire_date") or pos.get("option_expire_date"))
            if len(exp_str) != 10:
                continue

            raw_qty = pos.get("quantity")
            if raw_qty is None or raw_qty == "":
                raw_qty = legs[0].get("quantity")
            if raw_qty is None or raw_qty == "":
                continue
            qty = abs(int(float(raw_qty)))
            if qty <= 0:
                continue

            strikes.sort()
            long_strike, short_strike = strikes[0], strikes[1]
            width = round(short_strike - long_strike, 2)
            if width <= 0:
                continue
            symbol = (pos.get("symbol") or legs[0].get("symbol") or "").upper()
            raw_cost = pos.get("cost_price") or pos.get("unit_cost") or pos.get("avg_cost")
            entry_credit = normalize_option_price(raw_cost, width)
            max_risk = max(0.0, (width - entry_credit) * 100 * qty)

            verticals.append({
                "symbol": symbol,
                "expire_date": exp_str,
                "short_strike": short_strike,
                "long_strike": long_strike,
                "width": width,
                "entry_credit": entry_credit,
                "qty": qty,
                "max_risk": round(max_risk, 2),
            })
            continue

        flat_leg = _extract_flat_put_leg(pos)
        if flat_leg:
            flat_groups[(flat_leg["symbol"], flat_leg["expire_date"])].append(flat_leg)

    for (symbol, exp_str), group in flat_groups.items():
        shorts = sorted([g for g in group if g["qty"] < 0], key=lambda x: x["strike"], reverse=True)
        longs = sorted([g for g in group if g["qty"] > 0], key=lambda x: x["strike"], reverse=True)
        used_longs = set()

        for s in shorts:
            s_qty = abs(s["qty"])
            for idx, l in enumerate(longs):
                if idx in used_longs:
                    continue
                if l["strike"] < s["strike"] and l["qty"] == s_qty:
                    used_longs.add(idx)
                    width = round(s["strike"] - l["strike"], 2)
                    raw_diff = max(0.0, s["cost_price"] - l["cost_price"])
                    entry_credit = normalize_option_price(raw_diff, width)
                    max_risk = max(0.0, (width - entry_credit) * 100 * s_qty)
                    verticals.append({
                        "symbol": symbol,
                        "expire_date": exp_str,
                        "short_strike": s["strike"],
                        "long_strike": l["strike"],
                        "width": width,
                        "entry_credit": entry_credit,
                        "qty": s_qty,
                        "max_risk": round(max_risk, 2),
                    })
                    break

    _enrich_missing_entry_credits(client, account_id, verticals)
    return verticals


def fetch_pending_opening_verticals(client: TradeClient, account_id: str) -> list[dict]:
    """Returns working SELL_TO_OPEN vertical orders (remaining unfilled qty only)."""
    open_res = api_get_open_orders(client, account_id)
    if open_res.status_code != 200:
        return []

    orders = extract_list(open_res.json(), ("orders", "items", "data"))
    pending = []

    for o in orders:
        if str(o.get("status", "")).upper() in TERMINAL_ORDER_STATUSES:
            continue
        if not is_opening_vertical_order(o):
            continue
        legs = o.get("legs") or []
        if len(legs) != 2 or any(not _is_put_leg(l) for l in legs):
            continue
        strikes = [_get_leg_strike(l) for l in legs]
        if any(s is None for s in strikes):
            continue

        total_qty = _get_order_total_qty(o)
        filled_qty = abs(int(float(o.get("filled_quantity") or 0)))
        rem_qty = max(0, total_qty - filled_qty)
        if rem_qty == 0:
            continue

        strikes.sort()
        long_strike, short_strike = strikes[0], strikes[1]
        width = round(short_strike - long_strike, 2)
        if width <= 0:
            continue
        symbol = (o.get("symbol") or legs[0].get("symbol") or "").upper()
        credit = normalize_option_price(o.get("limit_price"), width)
        max_risk = max(0.0, (width - credit) * 100 * rem_qty)

        pending.append({
            "symbol": symbol,
            "expire_date": _norm_exp(legs[0].get("option_expire_date")),
            "short_strike": short_strike,
            "long_strike": long_strike,
            "width": width,
            "entry_credit": credit,
            "qty": rem_qty,
            "max_risk": round(max_risk, 2),
        })

    return pending


def get_portfolio_summary(client: TradeClient, account_id: str) -> dict:
    positions = fetch_vertical_positions(client, account_id)
    pending = fetch_pending_opening_verticals(client, account_id)
    combined = positions + pending

    open_spreads = len(combined)
    correlated_count = sum(1 for p in combined if p["symbol"] in EQUITY_INDEX_BUCKET)
    current_max_risk = round(sum(p["max_risk"] for p in combined), 2)
    bp_limit = round(get_account_equity() * MAX_BP_ALLOCATION, 2)

    return {
        "positions": positions,
        "pending_entries": pending,
        "open_spreads": open_spreads,
        "max_open_spreads": MAX_OPEN_SPREADS,
        "correlated_count": correlated_count,
        "max_correlated": MAX_CORRELATED_INDEX_SPREADS,
        "current_max_risk": current_max_risk,
        "bp_limit": bp_limit,
    }


def check_portfolio_guardrails(
    client: TradeClient,
    account_id: str,
    new_symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
    credit: float,
    qty: int = 1,
) -> dict:
    """Blocks exact duplicates, >50% buying power, >6 spreads, or >2 correlated index spreads."""
    validate_risk_caps(short_strike, long_strike, credit, qty)
    summary = get_portfolio_summary(client, account_id)
    sym_u = new_symbol.upper()
    exp_norm = _norm_exp(expire_date)
    s_k, l_k = round(short_strike, 2), round(long_strike, 2)

    for existing in summary["positions"] + summary["pending_entries"]:
        if (
            existing["symbol"] == sym_u
            and _norm_exp(existing["expire_date"]) == exp_norm
            and round(existing["short_strike"], 2) == s_k
            and round(existing["long_strike"], 2) == l_k
        ):
            raise ValueError(
                f"Blocked: {sym_u} {exp_norm} {fmt_strike(s_k)}P/{fmt_strike(l_k)}P "
                f"is already open or pending (duplicate protection)."
            )

    new_risk = max(0.0, ((short_strike - long_strike) - credit) * 100 * qty)
    projected_risk = round(summary["current_max_risk"] + new_risk, 2)

    if summary["open_spreads"] + 1 > MAX_OPEN_SPREADS:
        raise ValueError(
            f"Blocked: already at {summary['open_spreads']}/{MAX_OPEN_SPREADS} open + pending spreads."
        )
    if (
        sym_u in EQUITY_INDEX_BUCKET
        and summary["correlated_count"] + 1 > MAX_CORRELATED_INDEX_SPREADS
    ):
        raise ValueError(
            f"Blocked: already holding {summary['correlated_count']}/{MAX_CORRELATED_INDEX_SPREADS} "
            f"correlated index spreads ({', '.join(sorted(EQUITY_INDEX_BUCKET))})."
        )
    if projected_risk > summary["bp_limit"]:
        raise ValueError(
            f"Blocked: projected max risk ${projected_risk:.0f} exceeds "
            f"50% account cap (${summary['bp_limit']:.0f})."
        )

    summary["projected_risk"] = projected_risk
    return summary


def validate_risk_caps(
    short_strike: float, long_strike: float, credit: float, qty: int
) -> None:
    if qty < 1 or qty > MAX_CONTRACTS:
        raise ValueError(f"Quantity {qty} exceeds hard cap ({MAX_CONTRACTS}).")
    if short_strike <= long_strike:
        raise ValueError("Short put strike must be higher than long put strike.")
    width = round(short_strike - long_strike, 2)
    if credit <= 0 or credit >= width:
        raise ValueError(f"Credit ${credit:.2f} must be between $0.01 and spread width ${width:.2f}.")
    max_loss = (width - credit) * 100 * qty
    if max_loss > MAX_SINGLE_ORDER_LOSS:
        raise ValueError(
            f"Max loss ${max_loss:.2f} exceeds single-order cap (${MAX_SINGLE_ORDER_LOSS:.2f})."
        )


def build_put_credit_spread_order(
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
    limit_price: float,
    qty: int = 1,
    is_closing: bool = False,
    tif: str | None = None,
) -> dict:
    """Builds a Webull VERTICAL put credit spread order (open, GTC close, or DAY close)."""
    sym = symbol.upper()
    exp_norm = _norm_exp(expire_date)
    if limit_price <= 0:
        raise ValueError("Limit price must be greater than $0.00.")

    if not is_closing:
        validate_risk_caps(short_strike, long_strike, limit_price, qty)
        short_side, long_side = "SELL", "BUY"
        order_side, intent = "SELL", "SELL_TO_OPEN"
        final_tif = tif or "DAY"
    else:
        short_side, long_side = "BUY", "SELL"
        order_side, intent = "BUY", "BUY_TO_CLOSE"
        final_tif = tif or "GTC"

    return {
        "client_order_id": uuid.uuid4().hex[:32],
        "combo_type": "NORMAL",
        "option_strategy": "VERTICAL",
        "instrument_type": "OPTION",
        "market": "US",
        "symbol": sym,
        "order_type": "LIMIT",
        "limit_price": f"{round(limit_price, 2):.2f}",
        "quantity": str(qty),
        "side": order_side,
        "position_intent": intent,
        "time_in_force": final_tif,
        "entrust_type": "QTY",
        "legs": [
            {
                "side": short_side,
                "quantity": str(qty),
                "symbol": sym,
                "strike_price": f"{short_strike:.2f}",
                "option_expire_date": exp_norm,
                "instrument_type": "OPTION",
                "option_type": "PUT",
                "market": "US",
            },
            {
                "side": long_side,
                "quantity": str(qty),
                "symbol": sym,
                "strike_price": f"{long_strike:.2f}",
                "option_expire_date": exp_norm,
                "instrument_type": "OPTION",
                "option_type": "PUT",
                "market": "US",
            },
        ],
    }


def cancel_matching_gtc_orders(
    client: TradeClient,
    account_id: str,
    symbol: str,
    expire_date: str,
    short_strike: float,
    long_strike: float,
    wait_seconds: int = 8,
) -> dict:
    """Cancels matching resting close orders, waits for confirmation, and flags filled or still-pending orders."""
    open_res = api_get_open_orders(client, account_id)
    if open_res.status_code != 200:
        return {"canceled": [], "still_pending": [], "already_filled": False}

    orders = extract_list(open_res.json(), ("orders", "items", "data"))
    requested_ids = []

    for o in orders:
        if not order_covers_spread_close(o, symbol, expire_date, short_strike, long_strike):
            continue
        cid = o.get("client_order_id")
        if cid:
            api_cancel_option(client, account_id, cid)
            requested_ids.append(cid)

    if not requested_ids:
        return {"canceled": [], "still_pending": [], "already_filled": False}

    confirmed_done = set()
    already_filled = False
    deadline = time.time() + wait_seconds

    while time.time() < deadline:
        pending_check = [cid for cid in requested_ids if cid not in confirmed_done]
        if not pending_check:
            break
        time.sleep(1.5)
        for cid in pending_check:
            try:
                d_res = api_get_order_detail(client, account_id, cid)
            except Exception:
                continue
            if d_res.status_code != 200:
                continue
            detail = unwrap_order_detail(d_res.json())
            status = str(detail.get("status", "")).upper()
            if status == "FILLED":
                already_filled = True
                confirmed_done.add(cid)
            elif status in ("CANCELLED", "CANCELED", "EXPIRED", "REJECTED", "FAILED"):
                confirmed_done.add(cid)

    still_pending = [cid for cid in requested_ids if cid not in confirmed_done]
    return {
        "canceled": sorted(confirmed_done),
        "still_pending": still_pending,
        "already_filled": already_filled,
    }


def send_telegram_text(text: str, reply_markup: dict | None = None) -> None:
    token = env_str("TELEGRAM_BOT_TOKEN")
    chat_id = env_str("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return

    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup

    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json=payload,
        timeout=15,
    )
    resp.raise_for_status()
