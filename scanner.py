import math
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import yfinance as yf
from scipy.stats import norm

ET_TZ = ZoneInfo("America/New_York")
MAX_LEG_BID_ASK_GAP = 0.30  # Reject wide, unfillable option quotes
MIN_SHORT_OI = 100
MIN_LONG_OI = 50
REQUIRED_COLS = {"bid", "ask", "openInterest", "impliedVolatility", "strike"}


def calc_put_delta(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if (
        not all(math.isfinite(x) for x in (S, K, T, r, sigma))
        or T <= 0
        or sigma <= 0.02
        or sigma > 2.0
        or S <= 0
        or K <= 0
    ):
        return 0.0
    d1 = (np.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * np.sqrt(T))
    delta = float(norm.cdf(d1) - 1.0)
    return delta if math.isfinite(delta) else 0.0


def scan_put_credit_spreads(
    tickers: list[str],
    min_dte: int = 45,
    max_dte: int = 60,
    target_delta: tuple[float, float] = (-0.30, -0.25),
    width: float = 2.0,
    min_credit_ratio: float = 0.28,  # >= 28% of width ($0.56+ on $2 spread)
    red_day_only: bool = False,
) -> pd.DataFrame:
    if width <= 0 or not tickers:
        return pd.DataFrame()

    candidates = []
    today = datetime.now(ET_TZ).date()
    min_credit = round(width * min_credit_ratio, 2)
    delta_low, delta_high = min(target_delta), max(target_delta)

    for raw_sym in tickers:
        sym = str(raw_sym).strip().upper()
        if not sym:
            continue

        try:
            tk = yf.Ticker(sym)
            hist = tk.history(period="5d")
            if hist is None or hist.empty or "Close" not in hist.columns:
                continue
            hist = hist.dropna(subset=["Close"])
            if len(hist) < 2:
                continue

            spot = float(hist["Close"].iloc[-1])
            prev_close = float(hist["Close"].iloc[-2])
            if not (math.isfinite(spot) and math.isfinite(prev_close)) or spot <= 0 or prev_close <= 0:
                continue

            pct_chg = (spot / prev_close - 1.0) * 100.0
            if red_day_only and pct_chg >= 0:
                continue

            expirations = tk.options or []
        except Exception as exc:
            print(f"Skipping {sym} due to quote error: {exc}")
            continue

        for exp_str in expirations:
            try:
                exp_date = datetime.strptime(str(exp_str)[:10], "%Y-%m-%d").date()
            except ValueError:
                continue

            dte = (exp_date - today).days
            if not (min_dte <= dte <= max_dte):
                continue

            try:
                chain = tk.option_chain(exp_str)
                puts = chain.puts.copy() if chain and chain.puts is not None else pd.DataFrame()
            except Exception as exc:
                print(f"Skipping {sym} {exp_str} chain error: {exc}")
                continue

            if puts.empty or not REQUIRED_COLS.issubset(puts.columns):
                continue

            for col in REQUIRED_COLS:
                puts[col] = pd.to_numeric(puts[col], errors="coerce").fillna(0.0)

            puts["strike"] = puts["strike"].round(2)

            # Filter valid quotes first so dead duplicate contracts cannot shadow live ones
            puts = puts[
                (puts["bid"] > 0)
                & (puts["ask"] > 0)
                & (puts["ask"] >= puts["bid"])
                & ((puts["ask"] - puts["bid"]) <= MAX_LEG_BID_ASK_GAP)
                & (puts["openInterest"] >= MIN_LONG_OI)
                & (puts["impliedVolatility"] > 0.02)
                & (puts["impliedVolatility"] <= 2.0)
            ]
            if puts.empty:
                continue

            puts = puts.sort_values(by="openInterest", ascending=False).drop_duplicates(subset=["strike"])

            T = dte / 365.0
            puts["delta"] = puts.apply(
                lambda row: calc_put_delta(spot, row["strike"], T, 0.045, row["impliedVolatility"]),
                axis=1,
            )

            short_candidates = puts[
                (puts["strike"] < spot)
                & (puts["openInterest"] >= MIN_SHORT_OI)
                & (puts["delta"] >= delta_low)
                & (puts["delta"] <= delta_high)
            ]

            for _, short_leg in short_candidates.iterrows():
                short_strike = round(float(short_leg["strike"]), 2)
                long_strike = round(short_strike - width, 2)
                long_match = puts[puts["strike"] == long_strike]
                if long_match.empty:
                    continue

                long_leg = long_match.iloc[0]
                short_mid = (float(short_leg["bid"]) + float(short_leg["ask"])) / 2.0
                long_mid = (float(long_leg["bid"]) + float(long_leg["ask"])) / 2.0
                credit = round(short_mid - long_mid, 2)

                if credit < min_credit or credit >= width:
                    continue

                max_loss = round((width - credit) * 100.0, 2)
                if max_loss <= 0:
                    continue
                ror = round((credit * 100.0) / max_loss * 100.0, 1)
                credit_pct = round((credit / width) * 100.0, 1)

                candidates.append({
                    "Ticker": sym,
                    "Day %": round(pct_chg, 2),
                    "Exp": str(exp_str)[:10],
                    "DTE": dte,
                    "Short Put": short_strike,
                    "Long Put": long_strike,
                    "Delta": round(float(short_leg["delta"]), 2),
                    "Mid Credit": credit,
                    "Credit/Width (%)": credit_pct,
                    "50% GTC": max(0.01, round(credit * 0.50, 2)),
                    "2x Loss Alert": round(credit * 2.0, 2),
                    "Max Loss ($)": max_loss,
                    "RoR (%)": ror,
                })

    df = pd.DataFrame(candidates)
    return df.sort_values(by="RoR (%)", ascending=False).reset_index(drop=True) if not df.empty else df
