import json, os, re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import dukascopy_python as dk
from dukascopy_python import instruments

BALANCE = 100       # баланс счёта, $
RISK_LIMIT = 1      # лимит риска на сделку, %
DAY_LOSS = 5        # стоп на день, $
NEAR = 2.0          # за сколько $ до уровня предупреждать
REPORT_HOUR = 10    # утренняя сводка после этого часа (МСК)

NY, MSK = ZoneInfo("America/New_York"), ZoneInfo("Europe/Moscow")
STATE_FILE = "state.json"

NEWS = [
    ("NFP (занятость США)", "08:30", "01-08 02-05 03-05 04-02 05-07 06-04 07-02 08-06 09-03 10-08 11-05 12-03"),
    ("CPI (инфляция США)", "08:30", "01-13 02-11 03-10 04-13 05-12 06-10 07-14 08-11 09-14 10-14 11-10 12-10"),
    ("Решение ФРС по ставке", "14:00", "01-27 03-17 04-28 06-09 07-28 09-15 11-17"),
]

def events():
    out = []
    for name, time, days in NEWS:
        for d in days.split():
            t = datetime.fromisoformat(f"2027-{d} {time}").replace(tzinfo=NY)
            out.append((t.astimezone(MSK), name))
    return sorted(out)

def api(method, **data):
    url = f"https://api.telegram.org/bot{os.environ['TG_TOKEN'].strip()}/{method}"
    r = requests.post(url, data=data, timeout=30)
    r.raise_for_status()
    return r.json()["result"]

def send(text):
    api("sendMessage", chat_id=os.environ["TG_CHAT_ID"].strip(), text=text)

def candles(n, unit, days):
    now = datetime.now(timezone.utc)
    df = dk.to_dataframe(dk.fetch_candles(instruments.I_XAU_USD, n, unit, dk.OfferSide.BID,
                                          now - timedelta(days=days), now))
    return df[df.index.dayofweek != 5]

def trade_day(ts):
    """Торговый день как в MT5: начинается в 17:00 по Нью-Йорку."""
    return (ts.tz_convert("America/New_York") + pd.Timedelta(hours=7)).date()

def market(now):
    h = candles(1, dk.TimeUnit.HOUR, 40)
    days = pd.Series([trade_day(t) for t in h.index], index=h.index)
    daily = h.groupby(days).agg({"high": "max", "low": "min", "close": "last"})
    today = trade_day(pd.Timestamp(now))
    done = daily[[d < today and d.weekday() < 5 for d in daily.index]]
    monday = today - timedelta(days=today.weekday())
    week = done[[monday - timedelta(days=7) <= d < monday for d in done.index]]
    m5 = candles(5, dk.TimeUnit.MINUTE, 4)
    todays = m5[[trade_day(t) == today for t in m5.index]]
    return done, week, todays, m5, today

def report(now, done, week, todays, price):
    y = done.iloc[-1]
    atr = (done.high - done.low).tail(14).mean()
    levels = [("Максимум вчера", y.high), ("Минимум вчера", y.low)]
    if len(week):
        levels += [("Максимум прошлой недели", week.high.max()), ("Минимум прошлой недели", week.low.min())]
    lines = [f"XAUUSD {now:%d.%m}, цена {price:.2f}", ""]
    lines += [f"{n}: {v:.2f} ({v - price:+.2f})" for n, v in levels]
    asia = todays[todays.index.tz_convert(MSK).hour < 10] if len(todays) else todays
    if len(asia):
        lines.append(f"Азия: {asia.low.min():.2f} – {asia.high.max():.2f}")
    lines.append(f"Средний дневной ход (14 дн.): {atr:.2f}$")
    soon = [e for e in events() if e[0] > now][:3]
    lines += ["", "Ближайшие новости (МСК):"] + [f"{t:%d.%m %H:%M} {n}" for t, n in soon]
    send("\n".join(lines))

def alerts(state, done, week, price):
    y = done.iloc[-1]
    levels = [("максимуму вчера", y.high), ("минимуму вчера", y.low)]
    if len(week):
        levels += [("максимуму прошлой недели", week.high.max()), ("минимуму прошлой недели", week.low.min())]
    for name, v in levels:
        if abs(price - v) <= NEAR and name not in state["sent"]:
            send(f"📍 Цена {price:.2f} подошла к {name}: {v:.2f}")
            state["sent"].append(name)

def news_alerts(state, now):
    for t, name in events():
        key = f"{name} {t:%d.%m}"
        if timedelta(0) < t - now <= timedelta(minutes=45) and key not in state["sent"]:
            send(f"🔴 В {t:%H:%M} МСК: {name}. Будут резкие движения и широкий спред.")
            state["sent"].append(key)

def answer(state, text):
    text = text.strip().lower().replace(",", ".")
    trade = re.fullmatch(r"(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)", text)
    result = re.fullmatch(r"итог\s*([+-]?\d+(?:\.\d+)?)", text)
    if trade:
        entry, stop = map(float, trade.groups())
        loss = abs(entry - stop)          # 0.01 лота: 1$ движения = 1$
        pct = loss / BALANCE * 100
        mark = "✅ в пределах лимита" if pct <= RISK_LIMIT else f"⚠️ выше лимита {RISK_LIMIT}%"
        send(f"{'BUY' if stop < entry else 'SELL'} 0.01 по {entry:.2f}, стоп {stop:.2f}\n"
             f"Риск ≈ {loss:.2f}$ ({pct:.1f}%)\n{mark}")
    elif result:
        state["pnl"] = round(state["pnl"] + float(result.group(1)), 2)
        msg = f"Итог за сегодня: {state['pnl']:+.2f}$"
        if state["pnl"] <= -DAY_LOSS:
            msg += "\n🛑 Достигнут стоп на день. На сегодня хватит."
        send(msg)
    else:
        send("Команды:\n3646.67 3651.67  (вход и стоп)\nитог -3.5  (результат сделки)")

def commands(state):
    for u in api("getUpdates", offset=state["offset"], timeout=0):
        state["offset"] = u["update_id"] + 1
        m = u.get("message", {})
        # отвечаем только владельцу
        if str(m.get("chat", {}).get("id")) == os.environ["TG_CHAT_ID"].strip() and "text" in m:
            answer(state, m["text"])

def main():
    now = datetime.now(MSK)
    state = {"date": "", "sent": [], "pnl": 0, "offset": 0}
    if os.path.exists(STATE_FILE):
        state.update(json.load(open(STATE_FILE)))
    if state["date"] != str(now.date()):
        state.update(date=str(now.date()), sent=[], pnl=0)
    try:
        commands(state)
        news_alerts(state, now)
        done, week, todays, m5, today = market(now)
        fresh = len(m5) and datetime.now(timezone.utc) - m5.index[-1] < timedelta(minutes=30)
        if fresh and today.weekday() < 5:
            price = m5.close.iloc[-1]
            if now.hour >= REPORT_HOUR and "report" not in state["sent"]:
                report(now, done, week, todays, price)
                state["sent"].append("report")
            alerts(state, done, week, price)
    finally:
        json.dump(state, open(STATE_FILE, "w"))

if __name__ == "__main__":
    main()
