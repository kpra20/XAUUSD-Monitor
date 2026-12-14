import os
import json
import yaml
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import yfinance as yf
import requests

STATE_FILE = "state.json"
CONFIG_FILE = "config.yaml"
LOG_DIR = Path("logs")
LOG_DIR.mkdir(exist_ok=True)

def setup_logging(now: datetime):
    """Create a daily log file + also log to console."""
    log_file = LOG_DIR / f"monitor_{now.strftime('%Y-%m-%d')}.log"
    
    logger = logging.getLogger("xauusd")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    # File handler
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(fh)

    # Console handler (shows in GitHub Actions logs)
    ch = logging.StreamHandler()
    ch.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(ch)

    return logger, log_file

def load_config():
    with open(CONFIG_FILE) as f:
        return yaml.safe_load(f)

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {
        "alerted_levels": [],
        "last_price": None,
        "last_alert_time": None,
        "run_history": []
    }

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def get_price_twelve(symbol: str, logger) -> float | None:
    api_key = os.environ.get("TWELVE_DATA_API_KEY")
    if not api_key:
        logger.warning("TWELVE_DATA_API_KEY not set")
        return None
    try:
        url = "https://api.twelvedata.com/price"
        params = {"symbol": symbol, "apikey": api_key}
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        if "price" in data:
            price = float(data["price"])
            logger.info(f"Twelve Data price: {price}")
            return price
        logger.warning(f"Twelve Data unexpected response: {data}")
        return None
    except Exception as e:
        logger.error(f"Twelve Data error: {e}")
        return None

def get_price_yahoo(symbol: str, logger) -> float:
    ticker = yf.Ticker(symbol)
    data = ticker.history(period="1d", interval="1m")
    if data.empty:
        raise ValueError(f"No Yahoo price data for {symbol}")
    price = float(data["Close"].iloc[-1])
    logger.info(f"Yahoo Finance price: {price}")
    return price

def get_price(cfg, logger) -> tuple[float, str]:
    price = get_price_twelve(cfg["symbol_twelve"], logger)
    if price is not None:
        return price, "Twelve Data"
    logger.info("Falling back to Yahoo Finance...")
    price = get_price_yahoo(cfg["symbol_yahoo"], logger)
    return price, "Yahoo Finance"

def send_telegram(text: str, logger):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        for i in range(0, len(text), 4000):
            r = requests.post(url, json={
                "chat_id": chat_id,
                "text": text[i:i+4000],
                "parse_mode": "HTML"
            }, timeout=15)
            r.raise_for_status()
        logger.info("Telegram message sent successfully")
    except Exception as e:
        logger.error(f"Telegram send failed: {e}")
        raise

def build_trade_plan_summary(cfg, price: float, source: str, now_wib: str) -> str:
    mid_entry = (cfg["entry_low"] + cfg["entry_high"]) / 2
    risk_points = mid_entry - cfg["stop_loss"]
    reward_tp1 = cfg["tp1"] - mid_entry
    reward_tp2 = cfg["tp2"] - mid_entry
    rr1 = reward_tp1 / risk_points if risk_points > 0 else 0
    rr2 = reward_tp2 / risk_points if risk_points > 0 else 0

    return f"""<b>XAUUSD Trade Plan Summary</b>
{now_wib} WIB • Source: {source}
Current spot: <b>${price:.1f}</b>

<b>Account rules</b>
• Max risk per trade: {cfg['max_risk_per_trade']}
• Max daily loss: {cfg['max_daily_loss']}
• Minimum R:R: {cfg['min_rr']}

<b>Technical setup</b>
H4 trend is up while M15/H1 are pulling back → cleaner entry is a long on a dip into support.

<b>Long setup (limit order)</b>
• Entry zone: {cfg['entry_low']} – {cfg['entry_high']}
• Stop loss: {cfg['stop_loss']} (below trendline + 3736 low)
• TP1: {cfg['tp1']} (first resistance) ≈ 1:{rr1:.1f}
• TP2: {cfg['tp2']} (make-or-break zone) ≈ 1:{rr2:.1f}

Invalidation: H1 close below {cfg['invalidation']} cancels the long.
Below 3694 the bias turns bearish.

<b>Risk note</b>
Original plan was VETOED going into FOMC because a 16-pt stop sits inside typical Fed-night gold whipsaw. Re-evaluate after the statement.

Not financial advice."""

def main():
    cfg = load_config()
    tz = ZoneInfo(cfg.get("timezone", "Asia/Jakarta"))
    now = datetime.now(tz)
    now_str = now.strftime("%Y-%m-%d %H:%M WIB")

    logger, log_file = setup_logging(now)
    logger.info("=" * 60)
    logger.info(f"Starting XAUUSD monitor run at {now_str}")
    logger.info("=" * 60)

    state = load_state()
    logger.info(f"Loaded state: alerted_levels={state.get('alerted_levels')}")

    try:
        price, source = get_price(cfg, logger)
    except Exception as e:
        logger.exception("Failed to get price")
        try:
            send_telegram(f"❌ XAUUSD monitor error\n{now_str}\n{e}", logger)
        except Exception:
            pass
        raise

    # Detect newly crossed levels
    new_alerts = []
    alerted = set(state.get("alerted_levels", []))

    if cfg["entry_low"] <= price <= cfg["entry_high"] and "entry" not in alerted:
        new_alerts.append(f"🟢 <b>ENTRY ZONE HIT</b> @ {price:.1f}")
        alerted.add("entry")
        logger.info(f"NEW LEVEL: ENTRY ZONE at {price}")

    if price <= cfg["stop_loss"] and "stop" not in alerted:
        new_alerts.append(f"🔴 <b>STOP / INVALIDATION</b> @ {price:.1f}")
        alerted.add("stop")
        logger.info(f"NEW LEVEL: STOP/INVALIDATION at {price}")

    if price >= cfg["tp1"] and "tp1" not in alerted:
        new_alerts.append(f"🎯 <b>TP1 HIT</b> @ {price:.1f}")
        alerted.add("tp1")
        logger.info(f"NEW LEVEL: TP1 at {price}")

    if price >= cfg["tp2"] and "tp2" not in alerted:
        new_alerts.append(f"🎯🎯 <b>TP2 HIT</b> @ {price:.1f}")
        alerted.add("tp2")
        logger.info(f"NEW LEVEL: TP2 at {price}")

    # Update state
    state["last_price"] = price
    state["alerted_levels"] = list(alerted)
    state["last_check"] = now.isoformat()
    state["last_source"] = source

    # Keep a short run history (last 30 runs)
    history = state.get("run_history", [])
    history.append({
        "time": now.isoformat(),
        "price": price,
        "source": source,
        "new_alerts": [a.split("</b>")[0] for a in new_alerts],
        "alerted_levels": list(alerted)
    })
    state["run_history"] = history[-30:]

    summary = build_trade_plan_summary(cfg, price, source, now_str)

    if new_alerts:
        msg = f"<b>XAUUSD Alert</b> • {now_str}\n" + "\n".join(new_alerts) + "\n\n" + summary
        send_telegram(msg, logger)
        state["last_alert_time"] = now.isoformat()
        logger.info("Sent ALERT + full plan summary")
    elif cfg.get("always_send_summary", True):
        send_telegram(summary, logger)
        logger.info("Sent daily summary")
    else:
        logger.info(f"No new levels | Price {price:.1f} ({source})")

    save_state(state)
    logger.info(f"State saved. Log file: {log_file}")
    logger.info("Run completed successfully")
    logger.info("=" * 60)

if __name__ == "__main__":
    main()
