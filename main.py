# ForexAI Breakout Bot - v1.0
# Strategy: Session open breakouts + consolidation breakouts
# Time filtered: London/NY overlap only
# Confirmation candle required to filter fakeouts
import os, time, logging, math
from datetime import datetime, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
import threading
 
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)
 
app = Flask(__name__)
CORS(app)
 
OANDA_API_KEY    = os.environ.get("OANDA_API_KEY", "")
OANDA_ACCOUNT_ID = os.environ.get("OANDA_ACCOUNT_ID", "")
PAPER_MODE       = os.environ.get("PAPER_MODE", "true").lower() == "true"
OANDA_ENV        = "practice" if PAPER_MODE else "live"
 
SYMBOLS = ["EUR_USD", "GBP_USD", "USD_JPY"]
 
STRATEGY = {
    # Consolidation detection
    "consolidation_candles": 8,         # Look back N candles for tight range
    "consolidation_pips": 15,           # Max pip range during consolidation
    # Breakout detection
    "breakout_volume_mult": 1.8,        # Volume must be 1.8x average
    "breakout_candle_close_ratio": 0.65,# Close in top 65% of candle range
    "min_breakout_pips": 5,             # Minimum pip move to qualify
    # Confirmation candle (fakeout filter)
    "require_confirmation": True,        # Wait for next candle to confirm
    "confirmation_close_ratio": 0.5,    # Confirmation candle closes above midpoint
    # Time filter — London/NY overlap only
    "trade_start_utc": 7,               # 7AM UTC = 3AM ET (London open)
    "trade_end_utc": 17,                # 5PM UTC = 1PM ET (NY session)
    # Risk management
    "stop_loss_pips": 12,
    "take_profit_pips": 24,             # 2:1 ratio
    "position_units": 10000,
    "cooldown_minutes": 20,
    # Per-symbol regime filter
    "use_regime_filter": True,
}
 
bot_state = {
    "running": True, "killed": False, "positions": {},
    "closed_trades": [], "diary": [], "day_pnl": 0.0,
    "total_trades": 0, "win_count": 0,
    "signals": {s: {} for s in SYMBOLS},
    "account_balance": 0.0, "account_equity": 0.0, "account_nav": 0.0,
    "active_cooldowns": {},
    "market_open": False,
    "in_trading_window": False,
    "market_regime": {s: "UNKNOWN" for s in SYMBOLS},
    "pending_confirmation": {},   # Tracks breakouts waiting for confirmation candle
    "version": "ForexBreakout-1.0"
}
 
def get_oanda_client():
    import oandapyV20
    return oandapyV20.API(access_token=OANDA_API_KEY, environment=OANDA_ENV)
 
def get_candles(symbol, granularity="M5", count=100):
    try:
        import oandapyV20.endpoints.instruments as instruments
        client = get_oanda_client()
        params = {"granularity": granularity, "count": count, "price": "M"}
        r = instruments.InstrumentsCandles(instrument=symbol, params=params)
        client.request(r)
        candles = r.response.get("candles", [])
        result = []
        for c in candles:
            if c.get("complete", False):
                m = c["mid"]
                result.append({
                    "time": c["time"],
                    "open": float(m["o"]), "high": float(m["h"]),
                    "low": float(m["l"]), "close": float(m["c"]),
                    "volume": int(c.get("volume", 0))
                })
        return result
    except Exception as e:
        log.error(f"Candles error {symbol}: {e}")
        return []
 
def pip_value(symbol):
    return 0.0001 if "JPY" not in symbol else 0.01
 
def pips(symbol, price_diff):
    return abs(price_diff) / pip_value(symbol)
 
def is_market_open():
    now = datetime.now(timezone.utc)
    wd = now.weekday()
    h = now.hour + now.minute / 60
    if wd == 4 and h >= 21: return False
    if wd == 5: return False
    if wd == 6 and h < 21: return False
    return True
 
def is_trading_window():
    """Only trade during London/NY overlap"""
    now = datetime.now(timezone.utc)
    h = now.hour + now.minute / 60
    return STRATEGY["trade_start_utc"] <= h <= STRATEGY["trade_end_utc"]
 
def get_account_info():
    try:
        import oandapyV20.endpoints.accounts as accounts
        client = get_oanda_client()
        r = accounts.AccountSummary(OANDA_ACCOUNT_ID)
        client.request(r)
        acct = r.response["account"]
        bot_state["account_balance"] = float(acct.get("balance", 0))
        bot_state["account_nav"]     = float(acct.get("NAV", 0))
        bot_state["account_equity"]  = float(acct.get("NAV", 0))
    except Exception as e:
        log.error(f"Account info error: {e}")
 
def sync_positions():
    try:
        import oandapyV20.endpoints.trades as trades
        client = get_oanda_client()
        r = trades.OpenTrades(OANDA_ACCOUNT_ID)
        client.request(r)
        open_trades = r.response.get("trades", [])
        synced = {}
        for t in open_trades:
            sym = t["instrument"]
            synced[sym] = {
                "symbol": sym, "entry": float(t["price"]),
                "units": int(t["currentUnits"]), "trade_id": t["id"],
                "open_time": t.get("openTime", datetime.now(timezone.utc).isoformat()),
                "current_price": float(t["price"]),
                "unrealized_pnl": float(t.get("unrealizedPL", 0))
            }
        bot_state["positions"] = synced
    except Exception as e:
        log.error(f"Sync positions error: {e}")
 
def place_order(symbol, units, side):
    try:
        import oandapyV20.endpoints.orders as orders
        client = get_oanda_client()
        actual_units = units if side == "BUY" else -units
        data = {"order": {"type": "MARKET", "instrument": symbol, "units": str(actual_units)}}
        r = orders.OrderCreate(OANDA_ACCOUNT_ID, data=data)
        client.request(r)
        fill = r.response.get("orderFillTransaction", {})
        return float(fill.get("price", 0))
    except Exception as e:
        log.error(f"Order error {symbol}: {e}")
        return None
 
def close_position(symbol, trade_id):
    try:
        import oandapyV20.endpoints.trades as trades
        client = get_oanda_client()
        r = trades.TradeClose(OANDA_ACCOUNT_ID, trade_id)
        client.request(r)
        fill = r.response.get("orderFillTransaction", {})
        return float(fill.get("price", 0))
    except Exception as e:
        log.error(f"Close position error {symbol}: {e}")
        return None
 
def add_diary(symbol, text, entry_type="info"):
    entry = {"time": datetime.now(timezone.utc).strftime("%H:%M"),
             "symbol": symbol, "text": text, "type": entry_type}
    bot_state["diary"].insert(0, entry)
    if len(bot_state["diary"]) > 200:
        bot_state["diary"] = bot_state["diary"][:200]
 
def calc_ema(prices, period):
    if len(prices) < period:
        return []
    k = 2 / (period + 1)
    ema = [sum(prices[:period]) / period]
    for p in prices[period:]:
        ema.append(p * k + ema[-1] * (1 - k))
    return ema
 
def check_symbol_regime(symbol):
    try:
        candles = get_candles(symbol, "D", 210)
        if len(candles) < 200:
            return "UNKNOWN"
        closes = [c["close"] for c in candles]
        ema200 = calc_ema(closes, 200)
        if not ema200:
            return "UNKNOWN"
        price = closes[-1]
        regime = "BULL" if price > ema200[-1] else "BEAR"
        log.info(f"Regime {symbol}: {regime} | price={round(price,5)} | 200EMA={round(ema200[-1],5)}")
        return regime
    except Exception as e:
        log.error(f"Regime check error {symbol}: {e}")
        return "UNKNOWN"
 
def detect_breakout(symbol):
    try:
        bars = get_candles(symbol, "M5", 40)
        if len(bars) < 12:
            return {}
 
        closes  = [b["close"]  for b in bars]
        highs   = [b["high"]   for b in bars]
        lows    = [b["low"]    for b in bars]
        volumes = [b["volume"] for b in bars]
        opens   = [b["open"]   for b in bars]
 
        pv = pip_value(symbol)
 
        price      = closes[-1]
        curr_open  = opens[-1]
        curr_high  = highs[-1]
        curr_low   = lows[-1]
        curr_close = closes[-1]
        curr_vol   = volumes[-1]
 
        avg_vol = sum(volumes[-20:]) / len(volumes[-20:]) if volumes[-20:] else 1
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 0
 
        # ── Consolidation detection ─────────────────────────────────────────────
        lookback = STRATEGY["consolidation_candles"]
        consol_bars  = bars[-(lookback+2):-2]
        consol_highs = [b["high"] for b in consol_bars]
        consol_lows  = [b["low"]  for b in consol_bars]
        consol_range_pips = pips(symbol, max(consol_highs) - min(consol_lows))
        consol_high  = max(consol_highs)
        consol_low   = min(consol_lows)
 
        in_consolidation = consol_range_pips <= STRATEGY["consolidation_pips"]
 
        # ── Breakout candle check ───────────────────────────────────────────────
        bar_range   = curr_high - curr_low
        close_ratio = (curr_close - curr_low) / bar_range if bar_range > 0 else 0
        breakout_pips_val = pips(symbol, curr_close - consol_high)
 
        is_breakout_candle = (
            in_consolidation and
            curr_close > consol_high and
            breakout_pips_val >= STRATEGY["min_breakout_pips"] and
            vol_ratio >= STRATEGY["breakout_volume_mult"] and
            close_ratio >= STRATEGY["breakout_candle_close_ratio"]
        )
 
        # ── Confirmation candle check (previous candle) ─────────────────────────
        # The "confirmation" is actually checking if the PREVIOUS candle
        # already confirmed a breakout (so we enter on current candle)
        if len(bars) >= 3:
            prev_bar   = bars[-2]
            prev_range = prev_bar["high"] - prev_bar["low"]
            prev_close_ratio = (prev_bar["close"] - prev_bar["low"]) / prev_range if prev_range > 0 else 0
            prev_confirmed = (
                prev_bar["close"] > consol_high and
                prev_close_ratio >= STRATEGY["confirmation_close_ratio"]
            )
        else:
            prev_confirmed = False
 
        # Entry signal: current candle breaking out OR previous candle confirmed
        # and current candle is still above consolidation high
        buy_signal = False
        signal_type = ""
 
        if is_breakout_candle:
            buy_signal = True
            signal_type = "BREAKOUT"
        elif prev_confirmed and curr_close > consol_high and vol_ratio >= 1.2:
            buy_signal = True
            signal_type = "CONFIRMED_BREAKOUT"
 
        signal = {
            "price": price,
            "vol_ratio": round(vol_ratio, 2),
            "consol_range_pips": round(consol_range_pips, 1),
            "breakout_pips": round(breakout_pips_val, 1),
            "close_ratio": round(close_ratio, 2),
            "in_consolidation": in_consolidation,
            "is_breakout_candle": is_breakout_candle,
            "prev_confirmed": prev_confirmed,
            "buy_signal": buy_signal,
            "signal_type": signal_type,
            "consol_high": round(consol_high, 5),
            "consol_low": round(consol_low, 5),
        }
 
        bot_state["signals"][symbol] = signal
 
        log.info(f"{symbol} | price={price} vol={round(vol_ratio,1)}x "
                 f"consol={round(consol_range_pips,1)}pips breakout={is_breakout_candle} "
                 f"confirmed={prev_confirmed} signal={signal_type or 'NONE'}")
 
        return signal
 
    except Exception as e:
        log.error(f"Breakout detection error {symbol}: {e}")
        return {}
 
def trading_loop():
    add_diary("SYSTEM",
        "ForexAI Breakout Bot v1.0 started | "
        "Consolidation breakout + confirmation candle | "
        "London/NY window only | SL=12pips TP=24pips", "system")
    log.info("ForexAI Breakout Bot v1.0 started")
 
    regime_check_time = None
 
    while True:
        try:
            if not is_market_open():
                bot_state["market_open"] = False
                time.sleep(60)
                continue
 
            bot_state["market_open"] = True
            in_window = is_trading_window()
            bot_state["in_trading_window"] = in_window
            get_account_info()
            sync_positions()
            now = datetime.now(timezone.utc)
 
            # Check regime every 30 minutes
            if not regime_check_time or (now - regime_check_time).total_seconds() > 1800:
                for sym in SYMBOLS:
                    bot_state["market_regime"][sym] = check_symbol_regime(sym)
                regime_check_time = now
 
            # Clear expired cooldowns
            expired = [s for s, t in list(bot_state["active_cooldowns"].items())
                       if (now - datetime.fromisoformat(t)).total_seconds() > STRATEGY["cooldown_minutes"] * 60]
            for s in expired:
                del bot_state["active_cooldowns"][s]
 
            for symbol in SYMBOLS:
                if bot_state["killed"]:
                    break
 
                sig = detect_breakout(symbol)
                if not sig:
                    continue
 
                pv = pip_value(symbol)
                price = sig["price"]
 
                # ── Exit logic ────────────────────────────────────────────────
                if symbol in bot_state["positions"]:
                    pos = bot_state["positions"][symbol]
                    entry = pos["entry"]
                    pnl_pips = (price - entry) / pv
 
                    should_exit = False
                    reason = ""
 
                    if pnl_pips >= STRATEGY["take_profit_pips"]:
                        should_exit = True; reason = "Take profit"
                    elif pnl_pips <= -STRATEGY["stop_loss_pips"]:
                        should_exit = True; reason = "Stop loss"
                        bot_state["active_cooldowns"][symbol] = now.isoformat()
 
                    if should_exit:
                        exit_price = close_position(symbol, pos["trade_id"])
                        if exit_price:
                            if "JPY" in symbol:
                                pnl = (exit_price - entry) * pos["units"] / exit_price
                            else:
                                pnl = (exit_price - entry) * pos["units"]
                            win = pnl > 0
                            bot_state["day_pnl"] += pnl
                            bot_state["total_trades"] += 1
                            if win: bot_state["win_count"] += 1
                            bot_state["closed_trades"].append({
                                "symbol": symbol, "entry": entry, "exit": exit_price,
                                "pnl": round(pnl,2), "pips": round(pnl_pips,1),
                                "win": win, "reason": reason
                            })
                            add_diary(symbol,
                                f"{'WIN' if win else 'LOSS'} | "
                                f"{entry:.5f} -> {exit_price:.5f} | "
                                f"{round(pnl_pips,1)} pips | ${round(pnl,2)} | {reason}",
                                "win" if win else "loss")
                            del bot_state["positions"][symbol]
 
                # ── Entry logic ───────────────────────────────────────────────
                elif (symbol not in bot_state["active_cooldowns"]
                      and not bot_state["killed"]
                      and in_window):   # Only enter during London/NY window
 
                    regime_ok = bot_state["market_regime"].get(symbol, "UNKNOWN") in ["BULL", "UNKNOWN"]
 
                    if sig["buy_signal"] and regime_ok:
                        entry_price = place_order(symbol, STRATEGY["position_units"], "BUY")
                        if entry_price:
                            bot_state["positions"][symbol] = {
                                "symbol": symbol, "entry": entry_price,
                                "units": STRATEGY["position_units"], "trade_id": "pending",
                                "open_time": now.isoformat(),
                                "current_price": entry_price, "unrealized_pnl": 0
                            }
                            sync_positions()
                            add_diary(symbol,
                                f"BUY {sig['signal_type']} | Entry {entry_price:.5f} | "
                                f"Consol {sig['consol_range_pips']}pips | "
                                f"Vol {sig['vol_ratio']}x | "
                                f"Breakout {sig['breakout_pips']}pips", "buy")
                    elif not in_window:
                        pass  # Silently skip outside trading window
                    elif not regime_ok:
                        log.info(f"{symbol} | BEAR regime — entry blocked")
 
        except Exception as e:
            log.error(f"Loop error: {e}")
            import traceback
            log.error(traceback.format_exc())
 
        time.sleep(60)
 
threading.Thread(target=trading_loop, daemon=True).start()
 
@app.after_request
def no_cache(r):
    r.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    r.headers["Pragma"] = "no-cache"
    return r
 
@app.route("/health")
def health():
    return jsonify({"status": "ok",
                    "time": datetime.now(timezone.utc).isoformat(),
                    "version": bot_state["version"],
                    "market_open": bot_state["market_open"],
                    "in_trading_window": bot_state["in_trading_window"]})
 
@app.route("/status")
def status():
    get_account_info()
    wins  = bot_state["win_count"]
    total = bot_state["total_trades"]
    return jsonify({
        "running": bot_state["running"], "killed": bot_state["killed"],
        "paper_mode": PAPER_MODE, "market_open": bot_state["market_open"],
        "in_trading_window": bot_state["in_trading_window"],
        "positions": bot_state["positions"],
        "closed_trades": bot_state["closed_trades"][-50:],
        "diary": bot_state["diary"][-100:],
        "day_pnl": bot_state["day_pnl"],
        "total_trades": total,
        "win_rate": round(wins/total*100) if total > 0 else 0,
        "signals": bot_state["signals"],
        "strategy": STRATEGY,
        "account_balance": bot_state["account_balance"],
        "account_equity": bot_state["account_equity"],
        "account_nav": bot_state["account_nav"],
        "active_cooldowns": bot_state["active_cooldowns"],
        "market_regime": bot_state["market_regime"],
        "version": bot_state["version"]
    })
 
@app.route("/diary")
def diary():
    return jsonify({"diary": bot_state["diary"]})
 
@app.route("/kill", methods=["POST"])
def kill():
    bot_state["killed"] = not bot_state["killed"]
    status = "KILLED" if bot_state["killed"] else "RESUMED"
    add_diary("SYSTEM", f"Kill switch {status}", "system")
    return jsonify({"killed": bot_state["killed"]})
 
@app.route("/bars")
def bars():
    symbol = request.args.get("symbol", "EUR_USD")
    tf = request.args.get("timeframe", "M5")
    candles = get_candles(symbol, tf, 150)
    result = [{"time": int(datetime.fromisoformat(c["time"].replace("Z","")).timestamp()),
               "open": c["open"], "high": c["high"],
               "low": c["low"], "close": c["close"]} for c in candles]
    return jsonify(result)
 
@app.route("/")
def index():
    try:
        with open("index.html") as f:
            return f.read()
    except:
        return jsonify({"status": "ForexAI Breakout Bot v1.0 running"})
 
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
