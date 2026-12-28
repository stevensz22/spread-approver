import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from scanner import scan_put_credit_spreads
from webull_client import env_str, fmt_strike, is_us_market_holiday, send_telegram_text

WATCHLIST = ["SPY", "QQQ", "IWM", "XLF", "XLE", "GLD"]
STATE_FILE = Path("sent_alerts.json")
TODAY_ET = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def normalize_base_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def load_sent_today() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("date") == TODAY_ET and isinstance(data.get("sent"), list):
            return {str(item) for item in data["sent"]}
    except (json.JSONDecodeError, OSError):
        pass
    return set()


def save_sent_today(sent: set[str]) -> None:
    payload = {"date": TODAY_ET, "sent": sorted(sent)}
    STATE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def make_spread_id(row: dict) -> str:
    return (
        f"{row['Ticker']}|{row['Exp']}|"
        f"{row['Short Put']:.2f}|{row['Long Put']:.2f}"
    )


def send_spread_alert(row: dict, streamlit_url: str) -> None:
    params = urlencode({
        "ticker": row["Ticker"],
        "exp": row["Exp"],
        "short": f"{row['Short Put']:.2f}",
        "long": f"{row['Long Put']:.2f}",
        "credit": f"{row['Mid Credit']:.2f}",
    })
    approve_url = f"{streamlit_url}/?{params}"

    day_icon = "🔴" if row["Day %"] < 0 else "🟢"
    message = (
        f"{day_icon} <b>{row['Ticker']}</b> ({row['Day %']:+.2f}% today)\n"
        f"<b>{row['Exp']}</b> ({row['DTE']} DTE)\n"
        f"$2 Put Credit Spread: <b>{fmt_strike(row['Short Put'])}P / {fmt_strike(row['Long Put'])}P</b>\n"
        f"Short Delta: <b>{row['Delta']:.2f}</b> | Credit/Width: <b>{row['Credit/Width (%)']:.1f}%</b>\n"
        f"Mid Credit: <b>${row['Mid Credit']:.2f}</b> | 50% GTC: <b>${row['50% GTC']:.2f}</b>\n"
        f"Max Loss: <b>${row['Max Loss ($)']:.0f}</b> | 2x Alert: <b>${row['2x Loss Alert']:.2f}</b> | RoR: <b>{row['RoR (%)']:.1f}%</b>"
    )

    send_telegram_text(
        message,
        reply_markup={
            "inline_keyboard": [
                [{"text": "Review & Approve in App", "url": approve_url}]
            ]
        },
    )


def main() -> None:
    streamlit_url = normalize_base_url(env_str("STREAMLIT_APP_URL"))
    red_day_only = (env_str("RED_DAY_ONLY") or "true").lower() in ("true", "1", "yes")

    if not streamlit_url:
        raise ValueError("Missing STREAMLIT_APP_URL secret.")
    if not env_str("TELEGRAM_BOT_TOKEN") or not env_str("TELEGRAM_CHAT_ID"):
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")

    sent_today = load_sent_today()

    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and is_us_market_holiday():
        print("US market holiday. Skipping scheduled scan.")
        save_sent_today(sent_today)
        return

    df = scan_put_credit_spreads(
        tickers=WATCHLIST,
        min_dte=45,
        max_dte=60,
        target_delta=(-0.30, -0.25),
        width=2.0,
        min_credit_ratio=0.28,
        red_day_only=red_day_only,
    )

    if df.empty:
        print(f"No spreads matched filters (red_day_only={red_day_only}).")
        save_sent_today(sent_today)
        return

    alerted_tickers_today = {sid.split("|")[0] for sid in sent_today if "|" in sid}
    new_alerts_sent = 0
    send_errors = 0

    for _, row in df.iterrows():
        row_dict = row.to_dict()
        ticker = row_dict["Ticker"]
        spread_id = make_spread_id(row_dict)

        if ticker in alerted_tickers_today or spread_id in sent_today:
            print(f"Skipping duplicate alert for {ticker}: {spread_id}")
            continue

        try:
            send_spread_alert(row_dict, streamlit_url)
            sent_today.add(spread_id)
            alerted_tickers_today.add(ticker)
            save_sent_today(sent_today)
            new_alerts_sent += 1
        except Exception as exc:
            send_errors += 1
            print(f"Telegram alert failed for {spread_id}: {exc}")

        if new_alerts_sent >= 3:
            break

    save_sent_today(sent_today)
    print(f"Done. Sent {new_alerts_sent} new alert(s); {len(sent_today)} tracked today.")

    if new_alerts_sent == 0 and send_errors > 0:
        raise RuntimeError(f"All {send_errors} Telegram alert attempt(s) failed.")


if __name__ == "__main__":
    main()
