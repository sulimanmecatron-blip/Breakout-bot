import os
import time
import threading
import logging
from datetime import datetime
import pytz
import requests
import numpy as np
import pandas as pd
from flask import Flask
import psycopg2

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
TWELVE_DATA_KEY = os.environ.get("TWELVE_DATA_KEY", "")

INITIAL_BALANCE = float(os.environ.get("ACCOUNT_BALANCE", "500.0"))
RISK_PER_BREAKOUT = 0.0075
MAX_DRAWDOWN_LIMIT = 0.08
MAX_BREAKOUT_TRADES = 2
BREAKOUT_RR_RATIO = 2.0

NY_TZ = pytz.timezone("America/New_York")

PAIRS = {
    "EURUSD": {"symbol": "EUR/USD", "spread_pips": 1.2, "usd_exposed": True},
    "GBPUSD": {"symbol": "GBP/USD", "spread_pips": 1.5, "usd_exposed": True},
    "USDJPY": {"symbol": "USD/JPY", "spread_pips": 1.5, "usd_exposed": True}
}

M15_CACHE = {}
LAST_M15_FETCH = {}
LAST_API_CALL_TS = 0.0

app = Flask(__name__)
@app.route("/")
def home():
    return "Breakout Bot is Alive!", 200
    
@app.route("/health")
def health_check():
    return "OK", 200

@app.route("/")
def root_index():
    return "Breakout Bot Active", 200

class DBConnection:
    def __enter__(self):
        self.conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
        self.cur = self.conn.cursor()
        return self.cur

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        self.cur.close()
        self.conn.close()

def init_db():
    if not DATABASE_URL:
        logging.error("DATABASE_URL غير مضبوط!")
        return
    with DBConnection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id SERIAL PRIMARY KEY,
                strategy TEXT,
                pair TEXT,
                direction TEXT,
                open_time TEXT,
                close_time TEXT,
                entry_price DOUBLE PRECISION,
                exit_price DOUBLE PRECISION,
                sl_price DOUBLE PRECISION,
                tp_price DOUBLE PRECISION,
                lot_size DOUBLE PRECISION,
                pnl_pips DOUBLE PRECISION,
                pnl_usd DOUBLE PRECISION,
                status TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                val TEXT
            )
        """)
    logging.info("✅ [BREAKOUT BOT] تم الاتصال بقاعدة البيانات بنجاح (PostgreSQL Cloud)")

def get_bot_state(key, default=""):
    try:
        with DBConnection() as db:
            db.execute("SELECT val FROM bot_state WHERE key = %s", (key,))
            row = db.fetchone()
            return row[0] if row and row[0] is not None else default
    except Exception:
        return default

def set_bot_state(key, val):
    try:
        with DBConnection() as db:
            db.execute("""
                INSERT INTO bot_state (key, val) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET val = EXCLUDED.val
            """, (key, str(val)))
    except Exception as e:
        logging.error(f"خطأ في حفظ الحالة {key}: {e}")

def get_account_status():
    try:
        with DBConnection() as db:
            db.execute("SELECT COALESCE(SUM(pnl_usd), 0.0) FROM trades WHERE status='CLOSED'")
            total_pnl = float(db.fetchone()[0])
            current_bal = INITIAL_BALANCE + total_pnl
            peak_str = get_bot_state("peak_balance", str(INITIAL_BALANCE))
            peak_bal = max(float(peak_str), current_bal)
            if peak_bal > float(peak_str):
                set_bot_state("peak_balance", str(peak_bal))
            dd = (peak_bal - current_bal) / peak_bal if peak_bal > 0 else 0.0
            if dd >= MAX_DRAWDOWN_LIMIT:
                return False, current_bal, f"تجاوز الحد الأقصى للتراجع ({dd*100:.2f}%)"
            return True, current_bal, "نشط"
    except Exception:
        return True, INITIAL_BALANCE, "نشط"

def send_telegram(msg):
    if not TELEGRAM_TOKEN or "YOUR_" in TELEGRAM_TOKEN:
        logging.info(f"[TELEGRAM MOCK] {msg}")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"}
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200:
            payload.pop("parse_mode", None)
            requests.post(url, json=payload, timeout=10)
    except Exception as e:
        logging.error(f"فشل إرسال رسالة تليجرام: {e}")

def fetch_m15_data(symbol, cache_sec=450):
    global LAST_API_CALL_TS
    now_ts = time.time()
    if symbol in M15_CACHE and (now_ts - LAST_M15_FETCH.get(symbol, 0) < cache_sec):
        return M15_CACHE[symbol]

    if not TWELVE_DATA_KEY:
        logging.error("مفتاح TWELVE_DATA_KEY غير مضبوط!")
        return None

    elapsed = time.time() - LAST_API_CALL_TS
    if elapsed < 8.5:
        time.sleep(8.5 - elapsed)

    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": "15min",
        "outputsize": 50,
        "apikey": TWELVE_DATA_KEY,
        "timezone": "America/New_York"
    }
    try:
        LAST_API_CALL_TS = time.time()
        resp = requests.get(url, params=params, timeout=15)
        data = resp.json()
        if data.get("status") != "ok" or "values" not in data:
            err_msg = data.get("message", "استجابة غير صالحة")
            logging.warning(f"⚠️ TwelveData Breakout ({symbol} 15m): {err_msg}")
            return M15_CACHE.get(symbol)

        df = pd.DataFrame(data["values"])
        df["datetime"] = pd.to_datetime(df["datetime"])
        df = df.sort_values("datetime").set_index("datetime")
        for col in ["open", "high", "low", "close"]:
            df[col] = df[col].astype(float)
        df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close"}, inplace=True)

        if len(df) >= 35:
            M15_CACHE[symbol] = df
            LAST_M15_FETCH[symbol] = now_ts
        return df
    except Exception as e:
        logging.error(f"خطأ اتصال TwelveData ({symbol}): {e}")
        return M15_CACHE.get(symbol)

def calculate_atr(df, period=14):
    high = df["High"]
    low = df["Low"]
    close = df["Close"].shift(1)
    tr = pd.concat([high - low, (high - close).abs(), (low - close).abs()], axis=1).max(axis=1)
    val = tr.rolling(period).mean().iloc[-1]
    return float(val) if pd.notna(val) else 0.0

def get_pip_size(pair):
    return 0.01 if "JPY" in pair else 0.0001

def get_pip_value_per_lot(pair, price):
    if pair.endswith("USD"):
        return 10.0
    elif pair == "USDJPY":
        return (0.01 / price) * 100000.0 if price > 0 else 6.5
    return 10.0

def calculate_adaptive_lot(pair, risk_pips, balance, risk_pct, entry_price):
    if risk_pips <= 0:
        return 0.01
    risk_usd = balance * risk_pct
    pip_val = get_pip_value_per_lot(pair, entry_price)
    raw_lot = risk_usd / (risk_pips * pip_val)
    return max(0.01, round(raw_lot, 2))

def is_breakout_session(dt_ny):
    if dt_ny.weekday() >= 5:
        return False
    return 3 <= dt_ny.hour < 16

def analyze_breakout_metrics(pair, symbol, spread_pips):
    df = fetch_m15_data(symbol)
    if df is None or len(df) < 35:
        return None, "بيانات غير كافية"

    # فحص آخر شمعة مكتملة (iloc[-2]) لتجنب الإشارات الكاذبة قبل إغلاق الشمعة
    signal_candle = df.iloc[-2]
    signal_ts = str(df.index[-2])
    last_saved_ts = get_bot_state(f"last_breakout_{pair}", "")
    if last_saved_ts == signal_ts:
        return None, "تم فحص هذه الشمعة مسبقاً"

    # نطاق التجميع: آخر 8 شموع قبل شمعة الاختراق (ساعتان من التجميع على فريم 15m)
    box_df = df.iloc[-10:-2]
    box_high = float(box_df["High"].max())
    box_low = float(box_df["Low"].min())
    box_height = box_high - box_low
    box_mid = box_low + (0.5 * box_height)

    atr_15m = calculate_atr(df.iloc[:-1], period=14)
    if atr_15m <= 0 or box_height <= 0:
        return None, "حساب ATR غير صالح"

    # شرط الانضغاط السعري (Squeeze): ارتفاع الصندوق أقل من 1.6 ضعف ATR
    squeeze_ratio = box_height / atr_15m
    if squeeze_ratio > 1.6:
        return None, f"لا يوجد انضغاط سعري (نسبة الصندوق={squeeze_ratio:.2f} > 1.60)"

    c_open = float(signal_candle["Open"])
    c_high = float(signal_candle["High"])
    c_low = float(signal_candle["Low"])
    c_close = float(signal_candle["Close"])
    c_range = c_high - c_low
    c_body = abs(c_close - c_open)

    if c_range <= 0:
        return None, "شمعة بلا مدى"

    body_ratio = c_body / c_range
    pip_size = get_pip_size(pair)
    spread_val = spread_pips * pip_size
    current_price = float(df["Close"].iloc[-1])

    # فلتر اتجاه متوسط الحركة (EMA 30) لضمان الاختراق مع الاتجاه العام
    ema_30 = float(df["Close"].iloc[-31:-1].mean())

    # 1. اختراق صعودي (BULLISH BREAKOUT)
    if c_close > box_high and c_close > ema_30:
        if body_ratio < 0.55 or c_body < (0.8 * atr_15m):
            return None, f"اختراق صعودي ضعيف الزخم (جسم الشمعة={body_ratio*100:.0f}%)"

        sl = box_mid - spread_val
        risk_dist = current_price - sl
        if risk_dist < (5.0 * pip_size):
            return None, "مسافة الوقف صغيرة جداً"

        tp = current_price + (BREAKOUT_RR_RATIO * risk_dist)
        max_entry = current_price + (0.20 * risk_dist)
        return {
            "strategy": "BREAKOUT", "pair": pair, "direction": "BUY",
            "entry": current_price, "sl": sl, "tp": tp, "max_entry": max_entry,
            "box_high": box_high, "box_low": box_low,
            "squeeze_ratio": squeeze_ratio, "body_ratio": body_ratio,
            "risk_pips": risk_dist / pip_size,
            "reward_pips": (tp - current_price) / pip_size,
            "candle_time": signal_ts
        }, "🔥 إشارة اختراق صعودي"

    # 2. اختراق هبوطي (BEARISH BREAKOUT)
    elif c_close < box_low and c_close < ema_30:
        if body_ratio < 0.55 or c_body < (0.8 * atr_15m):
            return None, f"اختراق هبوطي ضعيف الزخم (جسم الشمعة={body_ratio*100:.0f}%)"

        sl = box_mid + spread_val
        risk_dist = sl - current_price
        if risk_dist < (5.0 * pip_size):
            return None, "مسافة الوقف صغيرة جداً"

        tp = current_price - (BREAKOUT_RR_RATIO * risk_dist)
        max_entry = current_price - (0.20 * risk_dist)
        return {
            "strategy": "BREAKOUT", "pair": pair, "direction": "SELL",
            "entry": current_price, "sl": sl, "tp": tp, "max_entry": max_entry,
            "box_high": box_high, "box_low": box_low,
            "squeeze_ratio": squeeze_ratio, "body_ratio": body_ratio,
            "risk_pips": risk_dist / pip_size,
            "reward_pips": (current_price - tp) / pip_size,
            "candle_time": signal_ts
        }, "🔥 إشارة اختراق هبوطي"

    return None, f"انضغاط جاهز (نسبة={squeeze_ratio:.2f})، بانتظار كسر النطاق ({box_low:.5f} - {box_high:.5f})"

def format_breakout_message(setup, lot):
    pair = setup["pair"]
    decimals = 3 if "JPY" in pair else 5
    is_buy = setup["direction"] == "BUY"
    dir_ar = "شراء اختراق 🟢 BUY" if is_buy else "بيع اختراق 🔴 SELL"
    limit_label = "أقصى سعر شراء مسموح" if is_buy else "أدنى سعر بيع مسموح"

    return f"""🔥 *إشارة اختراق وزخم انفجاري ({dir_ar})*
━━━━━━━━━━━━━━━
🔹 *الزوج:* `{pair}` (فريم 15 دقيقة | بوت الاختراق)
🎯 *نقطة الدخول:* `{setup['entry']:.{decimals}f}`
⚠️ *{limit_label}:* `{setup['max_entry']:.{decimals}f}`
🛑 *وقف الخسارة:* `{setup['sl']:.{decimals}f}` (`{setup['risk_pips']:.1f}` نقطة)
💰 *الهدف الثابت:* `{setup['tp']:.{decimals}f}` (`{setup['reward_pips']:.1f}` نقطة)
⚖️ *حجم العقد:* `{lot} Lot` (مخاطرة {RISK_PER_BREAKOUT*100:.2f}% | عائد `1:{BREAKOUT_RR_RATIO:.1f}`)
━━━━━━━━━━━━━━━
📐 *التفسير الفني للاختراق:*
1️⃣ *نطاق التجميع (2H):* `{setup['box_low']:.{decimals}f}` ⬅️ `{setup['box_high']:.{decimals}f}` (معامل انضغاط `{setup['squeeze_ratio']:.2f}`).
2️⃣ *قوة شمعة الكسر:* إغلاق حاسم خارج النطاق بزخم جسم شمعة `{setup['body_ratio']*100:.0f}%` مع اتجاه المتوسط.
⏳ *تنبيه التنفيذ:* صفقات الاختراق سريعة؛ نفّذ فوراً قبل تجاوز حد السعر المسموح."""

def run_breakout_live():
    init_db()
    send_telegram("🔥 *تم تشغيل بوت الاختراق والزخم (Breakout Bot)* | فريم 15 دقيقة | عائد `1:2.0` | يعمل بالتوازي مع بوت التصحيح.")

    last_scan = 0.0
    last_diag_log = 0.0

    while True:
        try:
            now_ny = datetime.now(NY_TZ)
            now_ts = time.time()

            is_active, current_balance, status_msg = get_account_status()
            if not is_active:
                send_telegram(f"🚨 *[بوت الاختراق] توقف النظام تلقائياً:* {status_msg}")
                time.sleep(3600)
                continue

            with DBConnection() as db:
                db.execute("SELECT id, pair, direction, entry_price, sl_price, tp_price, lot_size FROM trades WHERE status='OPEN' AND strategy='BREAKOUT'")
                open_trades = db.fetchall()

            open_pairs = set()
            usd_in_use = False

            # المرحلة 1: مراقبة وإغلاق صفقات الاختراق المفتوحة فقط
            for trade in open_trades:
                t_id, pair, direction, entry, sl, tp, lot = trade
                cfg = PAIRS[pair]
                pip_size = get_pip_size(pair)
                spread_price = cfg["spread_pips"] * pip_size

                df_chk = fetch_m15_data(cfg["symbol"], cache_sec=180)
                if df_chk is not None and len(df_chk) >= 3:
                    c = df_chk.iloc[-2]
                    closed, pnl_pips, exit_px, reason = False, 0.0, 0.0, ""
                    if direction == "BUY":
                        if c["Low"] <= sl:
                            closed, exit_px, pnl_pips, reason = True, sl, (sl - entry)/pip_size, "ضرب وقف الخسارة (SL)"
                        elif c["High"] >= tp:
                            closed, exit_px, pnl_pips, reason = True, tp, (tp - entry)/pip_size, "تحقيق هدف الاختراق (TP)"
                    else:
                        if (c["High"] + spread_price) >= sl:
                            closed, exit_px, pnl_pips, reason = True, sl, (entry - sl)/pip_size, "ضرب وقف الخسارة (SL)"
                        elif (c["Low"] + spread_price) <= tp:
                            closed, exit_px, pnl_pips, reason = True, tp, (entry - tp)/pip_size, "تحقيق هدف الاختراق (TP)"

                    if closed:
                        pip_val = get_pip_value_per_lot(pair, exit_px)
                        pnl_usd = pnl_pips * lot * pip_val
                        with DBConnection() as db:
                            db.execute("UPDATE trades SET status='CLOSED', close_time=%s, exit_price=%s, pnl_pips=%s, pnl_usd=%s WHERE id=%s",
                                       (now_ny.strftime("%Y-%m-%d %H:%M"), exit_px, pnl_pips, pnl_usd, t_id))
                        send_telegram(f"🔥 *تحديث صفقة اختراق {pair}:* {reason} | النتيجة: `{pnl_pips:+.1f}` نقطة (`{pnl_usd:+.2f}$`)")
                        continue

                open_pairs.add(pair)
                if cfg["usd_exposed"]:
                    usd_in_use = True

            # المرحلة 2: فحص فرص الاختراق الجديدة كل 450 ثانية
            if now_ts - last_scan >= 450:
                last_scan = now_ts

                if is_breakout_session(now_ny) and (now_ts - last_diag_log >= 900 or last_diag_log == 0):
                    print_diag = True
                    last_diag_log = now_ts
                    logging.info("--- تشخيص بوت الاختراق والزخم (15m Squeeze) ---")
                else:
                    print_diag = False

                if is_breakout_session(now_ny) and len(open_pairs) < MAX_BREAKOUT_TRADES:
                    for pair, cfg in PAIRS.items():
                        if pair in open_pairs:
                            continue
                        if cfg["usd_exposed"] and usd_in_use:
                            if print_diag:
                                logging.info(f"[BREAKOUT - {pair}] محجوب مؤقتاً (توجد صفقة اختراق نشطة على الدولار)")
                            continue

                        setup, diag_msg = analyze_breakout_metrics(pair, cfg["symbol"], cfg["spread_pips"])
                        if print_diag and not setup:
                            logging.info(f"[BREAKOUT - {pair}] {diag_msg}")

                        if setup:
                            last_c_key = f"last_breakout_{pair}"
                            if get_bot_state(last_c_key) == setup["candle_time"]:
                                continue

                            set_bot_state(last_c_key, setup["candle_time"])
                            lot = calculate_adaptive_lot(pair, setup["risk_pips"], current_balance, RISK_PER_BREAKOUT, setup["entry"])

                            with DBConnection() as db:
                                db.execute("""
                                    INSERT INTO trades (strategy, pair, direction, open_time, entry_price, sl_price, tp_price, lot_size, status)
                                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'OPEN')
                                """, ("BREAKOUT", pair, setup["direction"], now_ny.strftime("%Y-%m-%d %H:%M"),
                                      setup["entry"], setup["sl"], setup["tp"], lot))

                            send_telegram(format_breakout_message(setup, lot))
                            open_pairs.add(pair)
                            if cfg["usd_exposed"]:
                                usd_in_use = True
                            logging.info(f"🔥 تم فتح إشارة اختراق جديدة لزوج {pair} ({setup['direction']})")

        except Exception as e:
            logging.error(f"خطأ في حلقة بوت الاختراق: {e}")

        sleep_time = 90 if len(open_pairs) > 0 else 450
        time.sleep(sleep_time)

bot_thread = threading.Thread(target=run_breakout_live, daemon=True)
bot_thread.start()
@app.route("/ping")
def ping_alive():
    return "OK", 200

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
