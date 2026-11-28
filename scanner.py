"""Hourly Binance SPOT screener (USDT pairs). No API key, no extra packages.

Conditions, checked on the last CLOSED 1h candle:
  1. Daily EMA50 above daily EMA200
  2. 1h low below BOTH daily EMA5 and daily EMA10
  3. 1h close above BOTH daily EMA5 and daily EMA10
  4. 1h volume at least 2x the previous 1h candle

"Daily EMA" = EMA of closed daily candles, updated with this 1h close as
today's price so far (no future data is used). Times are UTC.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# ---- settings you can change ----
VOLUME_MULTIPLE = 2.0
MIN_HOUR_USDT = 0        # e.g. 100000 to hide thinly traded coins
# ---------------------------------

BASE = "https://data-api.binance.vision/api/v3"
HOUR = 3_600_000
DAY = 86_400_000
STABLE_OR_FIAT = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "USD1", "XUSD",
    "BFUSD", "RLUSD", "PYUSD", "EUR", "EURI", "AEUR", "GBP",
}


def get(path, **params):
    url = f"{BASE}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 418 or (error.code < 500 and error.code != 429):
                raise
            if attempt == 3:
                raise
            time.sleep(int(error.headers.get("Retry-After") or 2 ** attempt))
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def ema(values, length):
    """EMA seeded with a simple average of the first `length` values."""
    result = sum(values[:length]) / length
    k = 2 / (length + 1)
    for value in values[length:]:
        result += k * (value - result)
    return result


def symbols():
    info = get("exchangeInfo")
    return sorted(
        s["symbol"] for s in info["symbols"]
        if s["status"] == "TRADING"
        and s["quoteAsset"] == "USDT"
        and s.get("isSpotTradingAllowed", True)
        and s["baseAsset"] not in STABLE_OR_FIAT
    )


def check(symbol, hour_start):
    """Return a match dict, or None. hour_start = open time of the forming hour."""
    hours = get("klines", symbol=symbol, interval="1h", limit=2,
                endTime=hour_start - 1)
    if len(hours) != 2:
        return None
    previous, last = hours
    if last[0] != hour_start - HOUR or previous[0] != hour_start - 2 * HOUR:
        return None  # missing candles (halted or just listed)

    low, close = float(last[3]), float(last[4])
    volume, previous_volume = float(last[5]), float(previous[5])
    usdt = float(last[7])
    # volume first: cheap, and avoids downloading daily data for most coins
    if previous_volume <= 0 or volume < VOLUME_MULTIPLE * previous_volume:
        return None
    if usdt < MIN_HOUR_USDT:
        return None

    day_start = last[0] // DAY * DAY
    days = get("klines", symbol=symbol, interval="1d", limit=1000,
               endTime=day_start - 1)
    if len(days) < 200 or days[-1][0] != day_start - DAY:
        return None
    closes = [float(d[4]) for d in days] + [close]
    e5, e10, e50, e200 = (ema(closes, n) for n in (5, 10, 50, 200))

    if not (e50 > e200 and low < min(e5, e10) and close > max(e5, e10)):
        return None
    return {"symbol": symbol, "close": last[4].rstrip("0").rstrip("."),
            "ratio": volume / previous_volume, "usdt": usdt}


def send_telegram(text):
    token = os.getenv("TELEGRAM_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram not set up; printed only.")
        return
    chunks, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) > 3800:
            chunks.append(current)
            current = ""
        current += line + "\n"
    chunks.append(current)
    for chunk in chunks:
        body = urllib.parse.urlencode({"chat_id": chat, "text": chunk}).encode()
        try:
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=body, timeout=20).close()
        except urllib.error.URLError as error:
            # do not print the URL: it contains the bot token
            raise SystemExit(f"Telegram send failed: {error.reason}")


def main():
    hour_start = int(time.time() * 1000) // HOUR * HOUR
    pairs = symbols()

    def safe(symbol):
        try:
            return check(symbol, hour_start), None
        except Exception as error:  # one bad coin must not stop the scan
            return None, f"{symbol}: {error}"

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(safe, pairs))

    matches = sorted((m for m, _ in results if m),
                     key=lambda m: m["ratio"], reverse=True)
    errors = [e for _, e in results if e]
    if errors:
        print("Errors:", len(errors), errors[:5])
    if not pairs or len(errors) > len(pairs) / 2:
        send_telegram("Scanner failed: could not read Binance data.")
        raise SystemExit("Scan failed")

    closed = datetime.fromtimestamp(hour_start / 1000, timezone.utc)
    lines = [f"1h candle closed {closed:%d %b %H:%M} UTC",
             f"Matches: {len(matches)} of {len(pairs)} pairs"]
    if errors:
        lines.append(f"Warning: {len(errors)} pairs could not be checked")
    for m in matches:
        lines.append(f"{m['symbol']}  {m['close']}  vol {m['ratio']:.1f}x  "
                     f"({m['usdt']:,.0f} USDT)")
    report = "\n".join(lines)
    print(report)

    # quiet when nothing matches, except on a manual test run
    manual = os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if matches or errors or manual:
        send_telegram(report)


if __name__ == "__main__":
    main()
