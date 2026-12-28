import html
from webull_client import (
    api_get_account_list,
    api_get_account_position,
    api_get_open_orders,
    api_get_order_history,
    env_str,
    extract_list,
    fetch_vertical_positions,
    get_account_api,
    get_order_api,
    get_trade_client,
    send_telegram_text,
)


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {"raw_text": getattr(resp, "text", "")}


def _mask_id(val: str) -> str:
    s = str(val or "").strip()
    if len(s) <= 4:
        return "****"
    return f"****{s[-4:]}"


def _extract_accounts(payload) -> list[dict]:
    accounts = extract_list(payload, ("accounts", "items", "data"))
    if not accounts and isinstance(payload, dict) and payload.get("account_id"):
        accounts = [payload]
    return [a for a in accounts if isinstance(a, dict)]


def _extract_leg_keys(items: list) -> list[str]:
    for item in items:
        if isinstance(item, dict):
            legs = item.get("legs")
            if isinstance(legs, list) and legs and isinstance(legs[0], dict):
                return sorted(legs[0].keys())
    return []


def main() -> None:
    if not env_str("TELEGRAM_BOT_TOKEN") or not env_str("TELEGRAM_CHAT_ID"):
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")
    if not env_str("WEBULL_APP_KEY") or not env_str("WEBULL_APP_SECRET"):
        raise ValueError("Missing WEBULL_APP_KEY or WEBULL_APP_SECRET secret.")

    use_sandbox = (env_str("USE_SANDBOX") or "true").lower() in ("true", "1", "yes")
    client = get_trade_client(use_sandbox=use_sandbox)
    env_name = "SANDBOX (paperTrade)" if use_sandbox else "LIVE"

    acct_api = get_account_api(client)
    ord_api = get_order_api(client)
    print(f"Environment: {env_name}")
    print("Account API class:", type(acct_api).__name__, [m for m in dir(acct_api) if not m.startswith("_")])
    print("Order API class:", type(ord_api).__name__, [m for m in dir(ord_api) if not m.startswith("_")])

    # 1. Fetch Account ID(s) (read-only)
    try:
        acct_res = api_get_account_list(client)
    except Exception as exc:
        err_msg = str(exc)[:180]
        send_telegram_text(
            f"❌ <b>Webull {html.escape(env_name)} Diagnostic Failed</b>\n"
            f"Account list request error: <code>{html.escape(err_msg)}</code>"
        )
        raise

    acct_json = _safe_json(acct_res)
    accounts = _extract_accounts(acct_json)
    acct_sample_keys = sorted(accounts[0].keys()) if accounts else (sorted(acct_json.keys()) if isinstance(acct_json, dict) else [])
    print(f"Account list HTTP: {acct_res.status_code} | count={len(accounts)} | keys={acct_sample_keys}")

    if acct_res.status_code != 200:
        err_snippet = str(getattr(acct_res, "text", ""))[:180]
        print("Account list error snippet:", err_snippet)
        send_telegram_text(
            f"❌ <b>Webull {html.escape(env_name)} Diagnostic Failed</b>\n"
            f"Account List HTTP: <b>{acct_res.status_code}</b>\n"
            f"Details: <code>{html.escape(err_snippet)}</code>"
        )
        raise RuntimeError(f"Webull account list failed with HTTP {acct_res.status_code}.")

    found_entries = []
    found_ids = []
    for a in accounts:
        aid = str(a.get("account_id") or "").strip()
        if not aid:
            continue
        found_ids.append(aid)
        atype = str(a.get("account_type") or a.get("account_class") or "").strip()
        label = f"<code>{html.escape(aid)}</code> ({html.escape(atype)})" if atype else f"<code>{html.escape(aid)}</code>"
        found_entries.append(label)

    print("Found Account ID(s) (masked):", [_mask_id(i) for i in found_ids])

    configured_id = env_str("WEBULL_ACCOUNT_ID")
    account_id = configured_id or (found_ids[0] if found_ids else "")

    lines = [
        f"🔧 <b>Webull {html.escape(env_name)} Diagnostic (Read-Only)</b>",
        f"Account List: HTTP <b>{acct_res.status_code}</b> ({len(found_ids)} account(s))",
        f"Account ID(s): {', '.join(found_entries) if found_entries else 'None'}",
    ]

    if configured_id:
        match_status = "✅ matches API" if configured_id in found_ids else "⚠️ NOT in returned account list"
        lines.append(f"Saved WEBULL_ACCOUNT_ID: <code>{html.escape(_mask_id(configured_id))}</code> ({match_status})")
    elif account_id:
        lines.append("Next step: tap to copy the Account ID above and save it as <b>WEBULL_ACCOUNT_ID</b> in GitHub Secrets.")

    endpoint_failures = 0

    if account_id:
        for label, fn in [
            ("Positions", lambda: api_get_account_position(client, account_id)),
            ("Open Orders", lambda: api_get_open_orders(client, account_id)),
            ("Order History (65d)", lambda: api_get_order_history(client, account_id, lookback_days=65)),
        ]:
            try:
                r = fn()
                payload = _safe_json(r)
                if r.status_code != 200:
                    endpoint_failures += 1
                    err_txt = str(getattr(r, "text", ""))[:120]
                    print(f"{label} FAILED HTTP {r.status_code}: {err_txt}")
                    lines.append(f"{label}: ❌ HTTP <b>{r.status_code}</b> (<code>{html.escape(err_txt)}</code>)")
                    continue

                items = extract_list(payload)
                sample_keys = sorted(items[0].keys()) if items and isinstance(items[0], dict) else []
                leg_keys = _extract_leg_keys(items)
                print(f"{label} HTTP {r.status_code} | count={len(items)} | keys={sample_keys} | leg_keys={leg_keys}")
                lines.append(f"{label}: ✅ HTTP <b>{r.status_code}</b> ({len(items)} item(s))")
            except Exception as exc:
                endpoint_failures += 1
                err_txt = str(exc)[:120]
                print(f"{label} error: {err_txt}")
                lines.append(f"{label}: ❌ <code>{html.escape(err_txt)}</code>")

        # Verify vertical spread parser end-to-end (read-only)
        try:
            parsed_spreads = fetch_vertical_positions(client, account_id)
            print(f"Parser check: detected {len(parsed_spreads)} open vertical put credit spread(s).")
            lines.append(f"Spread Parser: ✅ {len(parsed_spreads)} open put credit spread(s) detected")
        except Exception as exc:
            endpoint_failures += 1
            err_txt = str(exc)[:120]
            print(f"Parser check error: {err_txt}")
            lines.append(f"Spread Parser: ❌ <code>{html.escape(err_txt)}</code>")

    send_telegram_text("\n".join(lines))
    print("Diagnostic complete.")

    if not found_ids:
        raise RuntimeError("No account_id returned by Webull account list.")
    if endpoint_failures > 0:
        raise RuntimeError(f"Diagnostic finished with {endpoint_failures} endpoint/parser error(s).")


if __name__ == "__main__":
    main()
