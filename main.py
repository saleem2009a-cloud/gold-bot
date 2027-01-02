import os, re, time, json, threading
from datetime import datetime, timezone, timedelta
import requests
import pandas as pd
import numpy as np
import gc
from flask import Flask


def env(*names):
    for n in names:
        v = os.getenv(n)
        if v:
            return v.strip().strip('"').strip("'")
    return None


TOKEN = env("TELEGRAM_TOKEN", "BOT_TOKEN", "TOKEN", "TELEGRAM_BOT_TOKEN", "API_TOKEN")
CHAT = env("CHAT_ID", "TELEGRAM_CHAT_ID", "CHAT", "USER_ID")
ANTHROPIC_KEY = env("ANTHROPIC_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-5-5")
print(f"[startup] ai review: {bool(ANTHROPIC_KEY)} | token set: {bool(TOKEN)} | chat id set: {bool(CHAT)}", flush=True)

SYMBOLS = ["XAUUSD=X", "GC=F"]           # سبوت أولاً، والعقود احتياطي (تُصحَّح بسعر السبوت)
MIN_SCORE = int(os.getenv("MIN_SCORE", "80"))
CHECK_EVERY = 120                        # فحص كل دقيقتين
COOLDOWN = 3600
SESSION = (7, 20)                        # ساعات لندن + نيويورك (UTC) — للاختبارات وفي الوضع العادي
allday = {"on": os.getenv("ALLDAY", "1") == "1"}   # توصيات على مدار الساعة (ما عدا توقف السوق اليومي)


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    return pd.Timestamp(y, (h + k - 7 * m + 114) // 31, (h + k - 7 * m + 114) % 31 + 1)


def _holiday_list(y):
    """أيام إغلاق الذهب الكامل بسنة y: (الاسم، اليوم، بداية الإغلاق، نهايته) بتوقيت نيويورك"""
    D, H = pd.Timedelta(days=1), pd.Timedelta(hours=1)
    out = [("الجمعة العظيمة", _easter(y) - 2 * D, 17 * H)]
    x = pd.Timestamp(y, 12, 25)
    if x.weekday() == 5:                         # السبت → العطلة يوم الجمعة قبله
        out.append(("عيد الميلاد", x - D, 17 * H))
    elif x.weekday() == 6:                       # الأحد → العطلة يوم الاثنين
        out.append(("عيد الميلاد", x + D, 17 * H))
    else:                                        # 24 ديسمبر إغلاق مبكر 13:45
        out.append(("عيد الميلاد", x, 13.75 * H))
    n = pd.Timestamp(y, 1, 1)
    if n.weekday() == 6:
        out.append(("رأس السنة", n + D, 17 * H))
    elif n.weekday() != 5:
        out.append(("رأس السنة", n, 17 * H))
    return [(nm_, d, d - D + h, d + 18 * H) for nm_, d, h in out]


_hol = {}


def holiday_closed(now=None):
    """اسم العطلة إذا الذهب مسكّر بسببها هلق، وإلا None"""
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).tz_convert("America/New_York").tz_localize(None)
    for y in (t.year, t.year + 1):
        for nm_, _, a, b in _hol.setdefault(y, _holiday_list(y)):
            if a <= t < b:
                return nm_
    return None


def drop_holiday(df, daily=False):
    """منشيل شموع العطل الوهمية (المصدر بيضل يبعت أسعار والسوق مسكّر)"""
    idx = pd.DatetimeIndex(df.index)
    if not len(idx):
        return df
    bad = np.zeros(len(idx), dtype=bool)
    ny = (idx if idx.tz is None else idx.tz_convert("UTC").tz_localize(None)) if daily else \
        (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert("America/New_York").tz_localize(None)
    for y in range(idx[0].year, idx[-1].year + 2):
        for _, d, a, b in _hol.setdefault(y, _holiday_list(y)):
            bad |= np.asarray(ny.normalize() == d) if daily else np.asarray((ny >= a) & (ny < b))
    return df if bad.all() else df[~bad]


def market_closed(now=None):
    """سوق الذهب مغلق: عطلة (الميلاد/رأس السنة/الجمعة العظيمة)، أو من الجمعة 17:00 لحد الأحد 18:00 نيويورك"""
    now = now or pd.Timestamp.now(tz="UTC")
    if holiday_closed(now):
        return True
    ny = now.tz_convert("America/New_York")
    m, wd = ny.hour * 60 + ny.minute, ny.weekday()
    return (wd == 5 or (wd == 4 and m >= 17 * 60) or (wd == 6 and m < 18 * 60))


def live_ok(now=None):
    """هل مسموح نطلع توصية جديدة الآن؟"""
    now = now or pd.Timestamp.now(tz="UTC")
    if market_closed(now):
        return False
    if not allday["on"]:
        return SESSION[0] <= now.hour < SESSION[1]
    ny = now.tz_convert("America/New_York")
    m = ny.hour * 60 + ny.minute
    if 16 * 60 + 45 <= m < 18 * 60 + 15:         # توقف الذهب اليومي 17:00-18:00 نيويورك + سبريد عالي حوله
        return False
    if ny.weekday() == 6 and m < 19 * 60:        # أول ساعة بعد افتتاح الأسبوع (فجوات وسبريد)
        return False
    return True
FIB = [21, 34, 55, 89, 144]
GANN = [90, 180, 360]

app = Flask(__name__)
last = {"dir": None, "t": 0}
status = {"msg": "starting"}
auto = {"on": True}
active = {"sig": None, "t0": None, "be": False}
_cache = {}
used = {"sym": None}
offset = {"auto": 0.0, "manual": float(os.getenv("CALIB_OFFSET", "0") or 0), "n": 0}
daily = {"d": None, "n": 0}
ai_state = {"dir": None, "t": 0, "rejected": False, "price": None}
ai_err = {"msg": ""}
bt = {"running": False}
snap = {}
scalp = {"on": os.getenv("SCALP_ON", "0") == "1", "sig": None, "t0": None, "t_orig": None, "be": False, "bar": None}
SCALP_EMAD = float(os.getenv("SCALP_EMAD", "1.5"))   # أقصى بعد عن EMA21 (ATR) — 1.5 أحسن من 1.2 باختبار 60 يوم
SPREAD = 0.35                            # تكلفة تقريبية بالدولار لكل صفقة (للاختبار)
# وقف متحرك بعد الهدف 1: الوقف بيلحق أفضل سعر وصلته الصفقة على بعد TRAIL_K × R
trail = {"on": os.getenv("TRAIL_ON", "1") == "1"}
TRAIL_K = float(os.getenv("TRAIL_K", "1.0"))
TRAIL_STEP = 0.25                        # ما نبعت تحريك وقف إلا إذا تقدم ربع R على الأقل (بلا إزعاج)


# ---------------- بيانات ----------------
OHLC = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}


# ---- بيانات فورية من Twelve Data (مجاني: 800 طلب/يوم، 8/دقيقة) إذا انضاف المفتاح ----
TD_KEY = env("TWELVEDATA_KEY", "TWELVE_DATA_KEY", "TD_KEY")
TD_INT = {"5m": ("5min", 170), "15m": ("15min", 170), "1h": ("1h", 900), "1d": ("1day", 3600)}
TD_SIZE = {"5min": 400, "15min": 1000, "1h": 1500, "1day": 800}   # قد الحاجة بس، لتوفير الذاكرة
TD_MAX_DAYS = {"5m": 1, "15m": 10, "1h": 60, "1d": 1000}
_td = {}
td_err = {"msg": "", "t": 0}


def period_days(period):
    return int(period[:-1]) * (365 if period.endswith("y") else 1)


_td_lock = threading.Lock()
_td_calls = []


def td_fetch(tdi, symbol="XAU/USD", size=None, end=None):
    """طلب واحد مع احترام حد 8 طلبات بالدقيقة (نوقف عند 7 للأمان)"""
    now = time.time()
    while _td_calls and now - _td_calls[0] > 60:
        _td_calls.pop(0)
    if len(_td_calls) >= 7:
        time.sleep(61 - (now - _td_calls[0]))
    _td_calls.append(time.time())
    j = requests.get("https://api.twelvedata.com/time_series",
                     params={"symbol": symbol, "interval": tdi, "outputsize": size or TD_SIZE[tdi],
                             "timezone": "UTC", "order": "asc", "apikey": TD_KEY,
                             **({"end_date": end} if end else {})},
                     timeout=20).json()
    vals = j.get("values")
    if not vals:
        raise RuntimeError(str(j.get("message", j))[:200])
    df = pd.DataFrame(vals)
    df.index = pd.DatetimeIndex(pd.to_datetime(df["datetime"])).tz_localize("UTC")
    df = df[["open", "high", "low", "close"]].astype(float)
    df.columns = ["Open", "High", "Low", "Close"]
    return df.sort_index()


def td_raw(interval, period):
    """شموع XAU/USD الفورية. إذا فشل طلب، منستخدم آخر نسخة محفوظة بدل ما نخلط مع Yahoo."""
    if not TD_KEY or interval not in TD_INT or period_days(period) > TD_MAX_DAYS[interval]:
        return None
    tdi, ttl = TD_INT[interval]
    with _td_lock:                                  # طلب واحد بنفس الوقت (الحلقة + أوامر تليجرام)
        cached = _td.get(interval)
        fresh = cached and time.time() - cached[0] < ttl
        retry_ok = time.time() - td_err.get(interval, 0) > 60
        if not fresh and (retry_ok or not cached):
            try:
                _td[interval] = (time.time(), td_fetch(tdi))
                td_err["msg"] = ""
            except Exception as e:
                td_err.update(msg=str(e)[:200], t=time.time())
                td_err[interval] = time.time()
                print(f"[twelvedata] {interval}: {e}", flush=True)
        cached = _td.get(interval)
    if not cached or time.time() - cached[0] > 1800:   # ما في بيانات فورية صالحة → Yahoo
        return None
    df = cached[1]
    cut = df.index[-1] - pd.Timedelta(days=period_days(period))
    used["sym"] = "XAU/USD (فوري)"
    return df[df.index >= cut]


def get_raw(interval, period):
    df = _get_raw_src(interval, period)
    if interval == "1d" and len(df) > 2:
        # شمعة يومية شاردة بالويكند (سبت/أحد) أو مسطّحة كانت تنحسب "امبارح" يوم الاثنين.
        # منشيلها، إلا آخر صف (اليوم الحالي اللي لسا عم يتشكّل).
        idx = pd.DatetimeIndex(df.index)
        bad = (idx.weekday >= 5) | (df["High"] <= df["Low"]).values
        bad[-1] = False
        df = df[~bad]
    return drop_holiday(df, daily=interval == "1d")


def _get_raw_src(interval, period):
    df = td_raw(interval, period)
    if df is not None and len(df) >= 5:
        return df
    for sym in SYMBOLS:
        try:
            import yfinance as yf                    # تحميل عند الحاجة فقط (توفير ذاكرة)
            df = yf.download(sym, interval=interval, period=period,
                             progress=False, auto_adjust=True, timeout=20)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.dropna()
            if len(df) >= 5:
                used["sym"] = sym
                return df
        except Exception as e:
            print(f"[data] {sym} {interval} error: {e}", flush=True)
    raise RuntimeError("no price data")


def get_cached(interval, period, ttl):
    k = (interval, period)
    if k in _cache and time.time() - _cache[k][0] < ttl:
        return _cache[k][1]
    df = get_raw(interval, period)
    _cache[k] = (time.time(), df)
    return df


def spot_price():
    try:
        r = requests.get("https://api.gold-api.com/price/XAU", timeout=8).json()
        return float(r["price"])
    except Exception:
        return None


def refresh_offset(raw_last):
    """إذا اضطررنا لاستخدام العقود الآجلة نصحح الفرق بسعر السبوت الحي.
    الفرق بيتنعّم تدريجياً لأن بيانات العقود متأخرة ~10 دقائق والسبوت حي،
    فالفرق اللحظي بيقفز مع كل حركة وبيحرّك كل المستويات (قمة/قاع امبارح) معه."""
    if used["sym"] != "GC=F":
        offset["auto"], offset["n"] = 0.0, 0
        return
    sp = spot_price()
    if not sp:
        return
    new = sp - raw_last
    if offset.get("n", 0) == 0:
        offset["auto"] = new
    elif abs(new - offset["auto"]) <= 15:          # تجاهل القفزات الشاذة
        offset["auto"] = 0.97 * offset["auto"] + 0.03 * new   # فرق العقود/السبوت بيتغير ببطء
    offset["n"] = offset.get("n", 0) + 1


def shift(df):
    off = offset["auto"] + offset["manual"]
    df = df.copy()
    for k in ("Open", "High", "Low", "Close"):
        df[k] = df[k] + off
    return df


def get(interval, period, ttl=0):
    raw = get_cached(interval, period, ttl) if ttl else get_raw(interval, period)
    return shift(raw)


# ---------------- مؤشرات ----------------
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def atr(df, n=14):
    pc = df["Close"].shift()
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(),
                    (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def adx(df, n=14):
    up, dn = df["High"].diff(), -df["Low"].diff()
    pdm = ((up > dn) & (up > 0)) * up
    ndm = ((dn > up) & (dn > 0)) * dn
    a = atr(df, n)
    pdi = 100 * pdm.ewm(alpha=1 / n, adjust=False).mean() / a
    ndi = 100 * ndm.ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - ndi).abs() / (pdi + ndi)
    return dx.ewm(alpha=1 / n, adjust=False).mean()


def macd_hist(c):
    m = ema(c, 12) - ema(c, 26)
    return m - ema(m, 9)


def trend(df):
    c = df["Close"]
    p = c.iloc[-2]
    e21, e50 = ema(c, 21).iloc[-2], ema(c, 50).iloc[-2]
    if p > e50 and e21 > e50:
        return 1
    if p < e50 and e21 < e50:
        return -1
    return 0


def nm(t):
    return {1: "صاعد 🟢", -1: "هابط 🔴", 0: "محايد ⚪"}[t]


# ---------------- شموع ----------------
def engulf(df):
    o, c = df["Open"], df["Close"]
    po, pc, co, cc = o.iloc[-3], c.iloc[-3], o.iloc[-2], c.iloc[-2]
    if pc < po and cc > co and cc >= po and co <= pc:
        return 1
    if pc > po and cc < co and cc <= po and co >= pc:
        return -1
    return 0


def pinbar(df):
    o, c, h, l = [float(df[k].iloc[-2]) for k in ("Open", "Close", "High", "Low")]
    body, rng = abs(c - o), h - l
    if rng <= 0:
        return 0
    lw, uw = min(o, c) - l, h - max(o, c)
    b = max(body, rng * 0.05)
    if lw >= 2 * b and lw >= 0.55 * rng:
        return 1
    if uw >= 2 * b and uw >= 0.55 * rng:
        return -1
    return 0


# ---------------- مستويات وفيبو ----------------
def pivots(df, w=3, look=200):
    h, l, n = df["High"], df["Low"], len(df)
    hs, ls = [], []
    for i in range(max(w, n - look), n - w - 1):
        if h.iloc[i] == h.iloc[i - w:i + w + 1].max():
            hs.append(float(h.iloc[i]))
        if l.iloc[i] == l.iloc[i - w:i + w + 1].min():
            ls.append(float(l.iloc[i]))
    return hs, ls


def near_level(h1, d, price, a):
    hs, ls = pivots(h1)
    if d == 1:
        c = [x for x in ls if x <= price + 0.3 * a and price - x <= 0.8 * a]
        return max(c) if c else None
    c = [x for x in hs if x >= price - 0.3 * a and x - price <= 0.8 * a]
    return min(c) if c else None


def fib_zone(h4, d, price):
    seg = h4.iloc[-42:-1]
    ih, il = int(seg["High"].values.argmax()), int(seg["Low"].values.argmin())
    H, L = float(seg["High"].max()), float(seg["Low"].min())
    if H - L <= 0:
        return False
    if d == 1 and il < ih:
        ret = (H - price) / (H - L)
    elif d == -1 and ih < il:
        ret = (price - L) / (H - L)
    else:
        return False
    return 0.382 <= ret <= 0.618


# ---------------- الدورات الزمنية ----------------
def cycle(d1, today=None):
    h, l = d1["High"], d1["Low"]
    w, n = 5, len(d1)
    sh = sl = None
    for i in range(n - w - 1, max(w, n - 260), -1):
        if sh is None and h.iloc[i] == h.iloc[i - w:i + w + 1].max():
            sh = i
        if sl is None and l.iloc[i] == l.iloc[i - w:i + w + 1].min():
            sl = i
        if sh is not None and sl is not None:
            break
    today = today or datetime.now(timezone.utc).date()
    res = {"support": 0, "txt": "⏳ الدورات: لا بيانات كافية"}
    lines, low_hit, high_hit = [], False, False
    if sl is not None:
        days = (today - d1.index[sl].date()).days
        hit = [x for x in FIB + GANN if abs(days - x) <= 1]
        low_hit = bool(hit)
        lines.append(f"آخر قاع قبل {days} يوم" + (f" 🔁 دورة {hit[0]}" if hit else ""))
    if sh is not None:
        days = (today - d1.index[sh].date()).days
        hit = [x for x in FIB + GANN if abs(days - x) <= 1]
        high_hit = bool(hit)
        lines.append(f"آخر قمة قبل {days} يوم" + (f" 🔁 دورة {hit[0]}" if hit else ""))
    if lines:
        res["txt"] = "⏳ الدورات: " + " | ".join(lines)
    if low_hit and not high_hit:
        res["support"] = 1
    elif high_hit and not low_hit:
        res["support"] = -1
    res["lo_date"] = d1.index[sl].date() if sl is not None else None
    res["hi_date"] = d1.index[sh].date() if sh is not None else None
    return res


# ---------------- التحليل الزمني: دورات H1/H4 + توقيت الجلسات ----------------
TF_FIB = [13, 21, 34, 55, 89]                    # أعداد شموع فيبوناتشي من آخر قمة/قاع
TIME_W = {"kz": 5, "dead": -5}                   # نقاط التوقيت بالسكور
timef = {"on": os.getenv("TIMEF_ON", "0") == "1"}   # فلتر الوقت الميت للتوصيات القوية/السريعة (مطفي لحد ما يثبته الباك تست)


def last_swings(df, w=3, look=300):
    """رقم شمعة آخر قمة وآخر قاع (فراكتال w من كل جهة)"""
    h, l, n = df["High"].to_numpy(), df["Low"].to_numpy(), len(df)
    sh = sl = None
    for i in range(n - w - 1, max(w, n - look) - 1, -1):
        if sh is None and h[i] == h[i - w:i + w + 1].max():
            sh = i
        if sl is None and l[i] == l[i - w:i + w + 1].min():
            sl = i
        if sh is not None and sl is not None:
            break
    return sh, sl


def cycle_tf(df, name, w=3, look=300):
    """دورة زمنية على فريم صغير: عدد الشموع من آخر قاع/قمة لما يطابق رقم فيبوناتشي (±1) = نافذة انعكاس.
    نفس منطق الدورة اليومية: نافذة من القاع تدعم الشراء، ومن القمة تدعم البيع."""
    res = {"support": 0, "txt": f"{name}: لا بيانات", "lo": None, "hi": None}
    if df is None or len(df) < 2 * w + 20:
        return res
    sh, sl = last_swings(df, w, look)
    cur = len(df) - 1                            # الشمعة الحالية (قيد التكوين)
    lines, low_hit, high_hit = [], False, False
    for idx_, lbl in ((sl, "القاع"), (sh, "القمة")):
        if idx_ is None:
            continue
        k = cur - idx_
        hit = [x for x in TF_FIB if abs(k - x) <= 1]
        nxt = next((x for x in TF_FIB if x - k > 1), None)
        res["lo" if lbl == "القاع" else "hi"] = {"k": k, "next": nxt, "t": df.index[idx_]}
        if lbl == "القاع":
            low_hit = bool(hit)
        else:
            high_hit = bool(hit)
        lines.append(f"من {lbl} {k} شمعة" + (f" 🔁 دورة {hit[0]}" if hit else ""))
    res["txt"] = f"{name}: " + (" | ".join(lines) if lines else "لا قمم/قيعان واضحة")
    if low_hit and not high_hit:
        res["support"] = 1
    elif high_hit and not low_hit:
        res["support"] = -1
    return res


# نوافذ التوقيت بساعات نيويورك (بالدقائق) — الصيفي والشتوي تلقائياً
TIME_KZ = [("كيل زون لندن", 2 * 60, 5 * 60), ("كيل زون نيويورك", 7 * 60, 10 * 60 + 30)]
TIME_MACRO = [(8 * 60 + 50, 9 * 60 + 10), (9 * 60 + 50, 10 * 60 + 10), (10 * 60 + 50, 11 * 60 + 10),
              (13 * 60 + 10, 13 * 60 + 40)]      # ماكرو ICT: دقائق بيتحرك فيها السعر لسحب السيولة
TIME_DEAD = [("استراحة غدا نيويورك", 12 * 60, 13 * 60 + 30), ("قبل إغلاق نيويورك", 15 * 60 + 30, 17 * 60),
             ("جلسة آسيا (سيولة ضعيفة)", 19 * 60, 24 * 60), ("جلسة آسيا (سيولة ضعيفة)", 0, 2 * 60)]


def session_time(ts=None):
    """تصنيف التوقيت: kz = وقت حركة قوية، dead = وقت ميت/سيولة ضعيفة، normal = عادي"""
    ny = _ny(ts if ts is not None else pd.Timestamp.now(tz="UTC"))
    m = ny.hour * 60 + ny.minute
    macro = any(a <= m < b for a, b in TIME_MACRO)
    for name, a, b in TIME_KZ:
        if a <= m < b:
            return {"kind": "kz", "name": name + (" + ماكرو ⚡" if macro else ""), "macro": macro}
    if macro:
        return {"kind": "kz", "name": "ماكرو ICT ⚡", "macro": True}
    for name, a, b in TIME_DEAD:
        if a <= m < b:
            return {"kind": "dead", "name": name, "macro": False}
    return {"kind": "normal", "name": "توقيت عادي", "macro": False}


def next_kz(ts=None):
    """أول بداية كيل زون/ماكرو جاية (والسوق مفتوح)"""
    t = (ts if ts is not None else pd.Timestamp.now(tz="UTC")).floor("5min")
    cur = session_time(t)["kind"] == "kz"
    for _ in range(12 * 48):                     # لحد يومين لقدام
        t += pd.Timedelta(minutes=5)
        k = session_time(t)["kind"] == "kz"
        if k and not cur and not market_closed(t):
            return t, session_time(t)["name"]
        cur = k
    return None, ""


def to_local(ts):
    try:
        from zoneinfo import ZoneInfo
        return pd.Timestamp(ts).tz_convert(ZoneInfo(os.getenv("TZ_LOCAL", "Europe/Berlin")))
    except Exception:
        return pd.Timestamp(ts)


def time_text(d1, h4, h1):
    """تقرير /time: الدورات الحالية + النوافذ الجاية + التوقيت"""
    now = pd.Timestamp.now(tz="UTC")
    today = now.date()
    loc = to_local(now)
    DN = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
    L = [f"⏰ التحليل الزمني للذهب — {DN[loc.weekday()]} {loc:%d/%m %H:%M}", ""]
    st = session_time(now)
    L.append(f"🕐 الآن: {st['name']}" + (" ✅ وقت حركة قوية" if st["kind"] == "kz" else
                                         (" ⚠️ وقت ميت، الأفضل تتجنب الدخول" if st["kind"] == "dead" else "")))
    if market_closed(now):
        L.append("💤 السوق مغلق حالياً")
    t, nm_ = next_kz(now)
    if t is not None:
        L.append(f"⏭️ الوقت القوي الجاي: {nm_} الساعة {to_local(t):%H:%M} ({DN[to_local(t).weekday()]})")
    L += ["", "📅 الدورة اليومية (فيبو 21-144 / جان 90-360 يوم):"]
    cyc = cycle(d1, today)
    L.append(cyc["txt"])
    up = []
    for key, lbl, eff in (("lo_date", "من القاع", "🟢 تدعم الشراء"), ("hi_date", "من القمة", "🔴 تدعم البيع")):
        base = cyc.get(key)
        if base is None:
            continue
        for x in FIB + GANN:
            tgt = base + timedelta(days=x)
            if -1 <= (tgt - today).days <= 30:
                up.append((tgt, f"• {tgt:%d/%m} ({DN[tgt.weekday()]}): دورة {x} يوم {lbl} {base:%d/%m} — {eff}"))
    if up:
        L.append("النوافذ القريبة (±يوم):")
        L += [s for _, s in sorted(up)]
    else:
        L.append("لا نوافذ يومية خلال الشهر الجاي.")
    L += ["", "🕓 دورات H4 و H1 (فيبو 13-89 شمعة):"]
    bias = cyc["support"]
    for df, name, hrs in ((h4, "H4", 4), (h1, "H1", 1)):
        c = cycle_tf(df, name)
        bias += c["support"]
        L.append(c["txt"] + (" ← 🟢 تدعم الشراء" if c["support"] == 1 else
                             (" ← 🔴 تدعم البيع" if c["support"] == -1 else "")))
        for key, lbl in (("lo", "القاع"), ("hi", "القمة")):
            v = c.get(key)
            if v and v["next"]:
                rem = v["next"] - v["k"] - 1                  # بداية النافذة (±1 شمعة)
                e, left = now, rem * hrs                       # نعدّ ساعات التداول بس (بنتخطى العطلة)
                while left > 0:
                    e += pd.Timedelta(hours=1)
                    if not market_closed(e):
                        left -= 1
                eta = to_local(e)
                L.append(f"   ↳ نافذة {v['next']} من {lbl} بعد ~{rem} شمعة (≈ {DN[eta.weekday()]} {eta:%H:%M})")
    L += ["", "🧭 الخلاصة الزمنية: " + ("🟢 الوقت يميل للشراء" if bias > 0 else
                                       ("🔴 الوقت يميل للبيع" if bias < 0 else "⚪ لا ميل زمني واضح")),
          f"فلتر الوقت الميت: {'شغال 🔒' if timef['on'] else 'متوقف'} (/timef_on /timef_off)",
          "ℹ️ الدورة = نافذة احتمال انعكاس، مو إشارة لحالها. البوت بيضيفها للسكور مع باقي الشروط.",
          "الأوقات الجاية بالشموع تقريبية (ما بتحسب العطل وتوقف السوق)."]
    return "\n".join(L)


# ---------------- تنبيه بداية دورة زمنية جديدة ----------------
cyc_alert = {"on": os.getenv("CYC_ALERT", "1") == "1", "sent": set(), "init": False}


def cycle_windows(d1, h4, h1):
    """كل نوافذ الدورات المفتوحة هلأ: [(مفتاح فريد، نص التنبيه)]"""
    out = []
    today = datetime.now(timezone.utc).date()
    cyc = cycle(d1, today)
    for key, lbl, eff in (("lo_date", "القاع", "🟢 تدعم الشراء"), ("hi_date", "القمة", "🔴 تدعم البيع")):
        base = cyc.get(key)
        if base is None:
            continue
        days = (today - base).days
        for x in FIB + GANN:
            if abs(days - x) <= 1:
                out.append((("D1", lbl, x, str(base)),
                            f"📅 يومي: دورة {x} يوم من {lbl} ({base:%d/%m}) ← {eff}\n"
                            f"   النافذة ±يوم، يعني لحد {base + timedelta(days=x + 1):%d/%m}"))
    for df, name, hrs in ((h4, "H4", 4), (h1, "H1", 1)):
        c = cycle_tf(df, name)
        for key, lbl, eff in (("lo", "القاع", "🟢 تدعم الشراء"), ("hi", "القمة", "🔴 تدعم البيع")):
            v = c.get(key)
            if not v:
                continue
            for x in TF_FIB:
                if abs(v["k"] - x) <= 1:
                    end = to_local(pd.Timestamp(v["t"]) + pd.Timedelta(hours=(x + 2) * hrs))
                    out.append(((name, lbl, x, str(v["t"])),
                                f"🕓 {name}: دورة {x} شمعة من {lbl} ({to_local(v['t']):%d/%m %H:%M}) ← {eff}\n"
                                f"   النافذة ±شمعة، تقريباً لحد {end:%H:%M}"))
    return out


def cycle_alerts():
    d1, h4, h1 = snap.get("d1"), snap.get("h4"), snap.get("h1")
    if d1 is None or h1 is None or h4 is None:
        return
    wins = cycle_windows(d1, h4, h1)
    if not cyc_alert["init"]:                     # أول تشغيل: النوافذ المفتوحة أصلاً ما منبعتها (ما نعيد بعد كل إعادة تشغيل)
        cyc_alert["sent"].update(k for k, _ in wins)
        cyc_alert["init"] = True
        return
    new = [(k, t) for k, t in wins if k not in cyc_alert["sent"]]
    cyc_alert["sent"].update(k for k, _ in new)
    if len(cyc_alert["sent"]) > 300:
        cyc_alert["sent"] = {k for k, _ in wins}
    if not new or not cyc_alert["on"]:
        return
    bias = sum(1 if "🟢" in t else -1 for _, t in wins)
    send("🔁 بلّشت دورة زمنية جديدة\n\n" + "\n".join(t for _, t in new)
         + "\n\n🧭 كل النوافذ المفتوحة هلأ: " + ("🟢 الوقت يميل للشراء" if bias > 0 else
                                               ("🔴 الوقت يميل للبيع" if bias < 0 else "⚪ متعادل"))
         + "\nℹ️ الدورة = احتمال انعكاس، مو إشارة دخول لحالها. (/cyc_off لإيقاف التنبيه)")


kz_alert = {"on": os.getenv("KZ_ALERT", "1") == "1", "cur": "init"}


def kz_now(ts=None):
    ny = _ny(ts if ts is not None else pd.Timestamp.now(tz="UTC"))
    m = ny.hour * 60 + ny.minute
    return next(((n, a, b) for n, a, b in TIME_KZ if a <= m < b), None)


def kz_alerts():
    """تنبيه لما يبلّش كيل زون لندن أو نيويورك"""
    k = kz_now()
    name = k[0] if k else None
    prev, kz_alert["cur"] = kz_alert["cur"], name
    if prev == "init" or not name or name == prev or not kz_alert["on"] or market_closed():
        return
    now = pd.Timestamp.now(tz="UTC")
    end = to_local(now + pd.Timedelta(minutes=k[2] - (_ny(now).hour * 60 + _ny(now).minute)))
    L = [f"⏰ بلّش {name} — وقت حركة قوية", f"🕐 لحد تقريباً {end:%H:%M} بتوقيتك"]
    try:
        d1, h4, h1 = snap.get("d1"), snap.get("h4"), snap.get("h1")
        if h1 is not None:
            wins = cycle_windows(d1, h4, h1)
            bias = sum(1 if "🟢" in t else -1 for _, t in wins)
            L.append("🧭 الدورات الزمنية: " + ("🟢 تميل للشراء" if bias > 0 else
                                               ("🔴 تميل للبيع" if bias < 0 else "⚪ لا ميل واضح")))
            tr = {1: "صاعد 🟢", -1: "هابط 🔴", 0: "محايد ⚪"}
            L.append(f"📊 الاتجاه: D1 {tr[trend(d1)]} | H4 {tr[trend(h4)]} | H1 {tr[trend(h1)]}")
    except Exception as e:
        print(f"[kz] ctx error: {e}", flush=True)
    nb = news_block()
    if nb:
        L.append(f"⚠️ في خبر قوي قريب: {nb['title']}")
    L.append("ℹ️ هاد تنبيه توقيت بس، مو توصية. (/kz_off لإيقافه)")
    send("\n".join(L))


# ---------------- مفاهيم السيولة (SMC) ----------------
def sweep(df, d, look=20, bars=2):
    """كسر قاع/قمة وهمي: كسر مستوى سابق ثم إغلاق عكسي"""
    n = len(df)
    for k in range(2, 2 + bars):
        i = n - k
        if i - look < 0:
            break
        prior = df.iloc[i - look:i]
        if d == 1:
            lv = float(prior["Low"].min())
            if float(df["Low"].iloc[i]) < lv < float(df["Close"].iloc[i]):
                return True, float(df["Low"].iloc[i])
        else:
            lv = float(prior["High"].max())
            if float(df["High"].iloc[i]) > lv > float(df["Close"].iloc[i]):
                return True, float(df["High"].iloc[i])
    return False, None


# ---------------- جودة كسر الهيكل (BOS قوي/ضعيف) ----------------
# الفكرة: الكسر القوي = قبل ما يعمل السعر قمة جديدة، القاع اللي طلع منه سحب سيولة (كسر قاع سابق ورجع)،
# فبيصير القاع "محمي" ومنطقي نشتري منه. الكسر الضعيف = قمة جديدة بدون سحب سيولة، فالقاع "غير محمي"
# وتحته ستوبات لسا ما انضربت، فاحتمال السعر يرجع ياخدها. (والعكس للبيع.)
bosf = {"on": os.getenv("BOSF_ON", "0") == "1"}   # فلتر الكسر الضعيف — مطفي لحد ما يثبته /backtest
# ---- حماية بعد الخسارة (20-12-2026): يوم 17-12 البوت باع 3 مرات ورا بعض والسعر طالع وضرب الوقف بالتلاتة ----
# بعد وقف كامل لتوصية قوية: ما في توصية قوية بنفس الاتجاه لـ REVG_H ساعات.
# بعد خسارتين ورا بعض بنفس الاتجاه: ما في توصية قوية بنفس الاتجاه لـ 24 ساعة.
# مطفية لحد ما يثبتها /revgbt (≥20 صفقة + ربح بالنصين + أحسن من بدونها بالنصين).
revg = {"on": os.getenv("REVG_ON", "0") == "1"}
REVG_H = float(os.getenv("REVG_H", "4"))
REVG_DAY = 24.0
revg_st = {1: {"t": 0.0, "n": 0}, -1: {"t": 0.0, "n": 0}}
revg_note = {"key": None}


def revg_why(d, now=None):
    """سبب منع توصية قوية بالاتجاه d (أو None إذا مسموحة). بتشتغل بس إذا الحماية مفعّلة."""
    if not revg["on"] or d not in revg_st:
        return None
    s_ = revg_st[d]
    if not s_["t"] or not s_["n"]:
        return None
    el = ((now or time.time()) - s_["t"]) / 3600
    side = "شراء" if d == 1 else "بيع"
    if s_["n"] >= 2 and el < REVG_DAY:
        return f"خسارتين ورا بعض بال{side}، الاتجاه موقوف لحد {REVG_DAY - el:.0f} ساعة كمان"
    if el < REVG_H:
        return f"آخر {side} ضرب الوقف، ممنوع نفس الاتجاه لحد {REVG_H - el:.1f} ساعة كمان"
    return None


def revg_record(kind, d, res):
    """منسجل نتيجة التوصية القوية (حتى لو الحماية مطفية، لتشتغل فوراً لما تنفعّل)."""
    if kind != "strong" or d not in revg_st:
        return
    s_ = revg_st[d]
    if res == "sl":
        s_["n"] += 1
        s_["t"] = time.time()
    elif res in ("tp", "tr"):
        s_["n"] = 0
    try:
        journal_load()
        journal["db"]["revg"] = {str(k): v for k, v in revg_st.items()}   # بينحفظ مع السجل بعد journal_add
    except Exception as e:
        print(f"[revg] record error: {e}", flush=True)


def revg_restore():
    try:
        journal_load()
        for k, v in (journal["db"].get("revg") or {}).items():
            revg_st[int(k)].update(t=float(v.get("t", 0)), n=int(v.get("n", 0)))
    except Exception as e:
        print(f"[revg] restore error: {e}", flush=True)


def bos_quality(df, d, w=3, look=150, sweep_look=30, max_age=48):
    """على الشموع المسكّرة بس. بترجع None أو
    {"state": "strong"/"weak", "low": القاع (أو القمة للبيع) اللي طلع منه الكسر, "bos": المستوى المكسور, "age": عمر الكسر بالشموع}"""
    m = len(df) - 1                                  # آخر شمعة لسا ما سكّرت
    if m < 3 * w + 10:
        return None
    if d == 1:
        H, L, C = (df["High"].to_numpy()[:m], df["Low"].to_numpy()[:m], df["Close"].to_numpy()[:m])
    else:                                            # البيع = نفس المنطق على الشارت مقلوب
        H, L, C = (-df["Low"].to_numpy()[:m], -df["High"].to_numpy()[:m], -df["Close"].to_numpy()[:m])
    s0 = max(w, m - look)
    hs = [i for i in range(s0, m - w) if H[i] == H[i - w:i + w + 1].max()]
    ls = [i for i in range(s0, m - w) if L[i] == L[i - w:i + w + 1].min()]
    best = None                                      # (رقم شمعة الكسر، رقم القمة المكسورة)
    for s in reversed(hs):
        if best is not None and s < best[1] - look:
            break
        above = (C[s + 1:] > H[s]).nonzero()[0]
        if len(above):
            j = s + 1 + int(above[0])
            if best is None or j > best[0]:
                best = (j, s)
    if best is None:
        return None
    j, s = best
    if m - 1 - j > max_age:
        return None
    k = s + int(L[s:j + 1].argmin())                 # القاع اللي طلع منه الكسر
    if k + 1 < m and L[k + 1:].min() < L[k]:         # القاع انكسر بعدين = الهيكل تغيّر
        return None
    swept = False
    for p in ls:
        if p >= k or p < k - sweep_look:
            continue
        if L[k] < L[p] and (p + 1 >= k or L[p + 1:k].min() >= L[p]):
            if C[k] > L[p] or (k + 1 < m and C[k + 1] > L[p]):
                swept = True
                break
    sg = 1 if d == 1 else -1
    return {"state": "strong" if swept else "weak", "low": sg * float(L[k]),
            "bos": sg * float(H[s]), "age": m - 1 - j}


def bos_text(bq, d):
    if not bq:
        return "🧱 الهيكل: ما في كسر هيكل حديث باتجاه الصفقة"
    lo = "القاع" if d == 1 else "القمة"
    if bq["state"] == "strong":
        return f"🧱 الهيكل: كسر قوي ✅ (بعد سحب سيولة) — {lo} {bq['low']:.2f} محمي"
    return f"🧱 الهيكل: كسر ضعيف ⚠️ (بدون سحب سيولة) — {lo} {bq['low']:.2f} غير محمي"


def fvg(df, d, price, a, look=40):
    """فجوة القيمة العادلة (3 شموع) غير ممتلئة والسعر داخلها أو قربها"""
    n, H, L = len(df), df["High"], df["Low"]
    for i in range(n - 2, max(n - look, 2), -1):
        if d == 1 and float(L.iloc[i]) > float(H.iloc[i - 2]):
            bot, top = float(H.iloc[i - 2]), float(L.iloc[i])
            if top - bot < 0.3 * a or float(L.iloc[i + 1:].min()) <= bot:
                continue
            if bot - 0.3 * a <= price <= top + 0.3 * a:
                return "فوري" if bot <= price <= top else "قريب"
        if d == -1 and float(H.iloc[i]) < float(L.iloc[i - 2]):
            top, bot = float(L.iloc[i - 2]), float(H.iloc[i])
            if top - bot < 0.3 * a or float(H.iloc[i + 1:].max()) >= top:
                continue
            if bot - 0.3 * a <= price <= top + 0.3 * a:
                return "فوري" if bot <= price <= top else "قريب"
    return None


def order_block(df, d, price, a, look=40):
    """بلوك الأوامر: آخر شمعة عكسية قبل اندفاع قوي، والسعر يعيد اختبارها"""
    n = len(df)
    O, C, H, L = df["Open"], df["Close"], df["High"], df["Low"]
    for i in range(n - 5, max(n - look, 0), -1):
        nxt = df.iloc[i + 1:i + 4]
        lo, hi = float(L.iloc[i]), float(H.iloc[i])
        if d == 1 and C.iloc[i] < O.iloc[i]:
            if (float(nxt["High"].max()) - lo >= 2 * a and float(nxt["Close"].max()) > hi
                    and float(C.iloc[i + 4:].min()) >= lo
                    and lo - 0.3 * a <= price <= hi + 0.3 * a):
                return True
        if d == -1 and C.iloc[i] > O.iloc[i]:
            if (hi - float(nxt["Low"].min()) >= 2 * a and float(nxt["Close"].min()) < lo
                    and float(C.iloc[i + 4:].max()) <= hi
                    and lo - 0.3 * a <= price <= hi + 0.3 * a):
                return True
    return False


def london_orb(m15):
    """نطاق أول 30 دقيقة من افتتاح لندن (08:00 بتوقيت لندن)"""
    nowu = datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        op = datetime.now(ZoneInfo("Europe/London")).replace(
            hour=8, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    except Exception:
        op = nowu.replace(hour=7, minute=0, second=0, microsecond=0)
    if nowu < op + timedelta(minutes=30):
        return "pre", "قبل الافتتاح أو لا بيانات"
    if nowu > op + timedelta(hours=8):
        return "ended", "انتهت جلسة لندن"
    idx = m15.index
    idx = idx.tz_convert("UTC") if idx.tz is not None else idx.tz_localize("UTC")
    rng = m15[(idx >= op) & (idx < op + timedelta(minutes=30))]
    if rng.empty:
        return "nodata", "لا بيانات"
    hi, lo = float(rng["High"].max()), float(rng["Low"].min())
    c = float(m15["Close"].iloc[-2])
    if c > hi:
        return 1, f"اختراق صاعد ↑ ({hi:.1f})"
    if c < lo:
        return -1, f"اختراق هابط ↓ ({lo:.1f})"
    return 0, f"داخل النطاق {lo:.1f}-{hi:.1f}"


# ---------------- مستويات الشمعة اليومية (قمة / 50% / قاع امبارح) ----------------
def daily_levels(d1):
    """قمة وقاع ونص آخر يوم مكتمل (آخر صف هو اليوم الحالي اللي لسا ما سكّر)"""
    if d1 is None or len(d1) < 2:
        return None
    p = d1.iloc[-2]
    H, L = float(p["High"]), float(p["Low"])
    if H - L <= 0:
        return None
    return {"high": H, "mid": (H + L) / 2, "low": L}


def daily_conf(lv, d, price, a):
    """عامل مساعد: الشراء بمنطقة الخصم (تحت 50%) والبيع بمنطقة الغلاء (فوق 50%).
    يمنع الشراء تحت قمة امبارح مباشرة والبيع فوق قاعها مباشرة."""
    out = {"zone": False, "near": None, "block": False}
    if not lv:
        return out
    tol = 0.4 * a
    H, M, L = lv["high"], lv["mid"], lv["low"]
    if d == 1:
        out["zone"] = price < M
        if abs(price - L) <= tol:
            out["near"] = f"قاع امبارح {L:.2f}"
        elif abs(price - M) <= tol:
            out["near"] = f"نص شمعة امبارح {M:.2f}"
        out["block"] = H - tol <= price <= H + 0.1 * a
    else:
        out["zone"] = price > M
        if abs(price - H) <= tol:
            out["near"] = f"قمة امبارح {H:.2f}"
        elif abs(price - M) <= tol:
            out["near"] = f"نص شمعة امبارح {M:.2f}"
        out["block"] = L - 0.1 * a <= price <= L + tol
    return out


# ---------------- مستويات كامارلا (Camarilla) ----------------
# اليوم بيسكّر 17:00 نيويورك (متل أغلب المنصات)، فمنبني شمعة امبارح من شموع الساعة
cam = {"on": os.getenv("CAM_ON", "1") == "1", "day": None, "lv": None, "hit": set()}


def session_day(idx):
    """تاريخ جلسة الذهب لكل شمعة: 17:00 نيويورك = بداية يوم جديد"""
    return (idx.tz_convert("America/New_York") + pd.Timedelta(hours=7)).date


def camarilla(h1):
    """مستويات كامارلا من قمة وقاع وإغلاق آخر جلسة مكتملة"""
    if h1 is None or len(h1) < 30:
        return None
    days = pd.Series(session_day(h1.index), index=h1.index)
    cur = days.iloc[-1]
    cnt = days.value_counts()
    # جلسات كاملة بس: منتجاهل شموع الويكند الشاردة (سبت/أحد) والجلسات القصيرة (أقل من 10 شموع)
    keys = sorted(k for k in cnt.index if k != cur and k.weekday() < 5 and cnt[k] >= 10)
    if not keys:
        return None
    prev = h1[days == keys[-1]]
    H, L, C = float(prev["High"].max()), float(prev["Low"].min()), float(prev["Close"].iloc[-1])
    return cam_levels(H, L, C, cur)


# ---------------- الدعوم والمقاومات والسيولة (/sr) ----------------
def _swings(df, k=3):
    """قمم وقيعان (فراكتل): الشمعة أعلى/أوطى من k شموع قبلها وبعدها"""
    h, l = df["High"].values, df["Low"].values
    hi, lo = [], []
    for i in range(k, len(df) - k):
        wh, wl = h[i - k:i + k + 1], l[i - k:i + k + 1]
        if h[i] == wh.max() and (wh == h[i]).sum() == 1:
            hi.append((i, float(h[i])))
        if l[i] == wl.min() and (wl == l[i]).sum() == 1:
            lo.append((i, float(l[i])))
    return hi, lo


def _cluster(pts, tol):
    """بيجمع المستويات القريبة من بعض بمستوى واحد ومنعدّ كم مرة انلمس"""
    out = []
    for p, w in sorted(pts):
        if out and p - out[-1]["p"] <= tol:
            c = out[-1]
            c["p"] = (c["p"] * c["w"] + p * w) / (c["w"] + w)
            c["w"] += w
            c["n"] += 1
        else:
            out.append({"p": p, "w": w, "n": 1})
    return out


def sr_levels(h1, price):
    h1 = h1.tail(24 * 25)
    h4 = h1.resample("4h").agg(OHLC).dropna()
    a = float(atr(h1).iloc[-1])
    tol = max(2.0, 0.6 * a)                      # المستويات الأقرب من هيك منعتبرها مستوى واحد
    pts = []
    for df, w in ((h1.tail(24 * 7), 1.0), (h4, 2.0)):
        hi, lo = _swings(df, 3)
        pts += [(p, w) for _, p in hi + lo]
    lv = _cluster(pts, tol)
    sup = sorted([x for x in lv if x["p"] < price - 0.3 * tol], key=lambda x: -x["p"])[:3]
    res = sorted([x for x in lv if x["p"] > price + 0.3 * tol], key=lambda x: x["p"])[:3]
    return sup, res, tol


def liquidity(h1, price, tol):
    """أماكن السيولة: قمم/قيعان بارزة ما انضربت لسا، قمم وقيعان متساوية، امبارح، الأسبوع الماضي، آسيا"""
    L = []
    days = pd.Series(session_day(h1.index), index=h1.index)
    cnt = days.value_counts()
    cur = days.iloc[-1]
    full = sorted(k for k in cnt.index if k != cur and k.weekday() < 5 and cnt[k] >= 10)
    after = lambda t: h1[h1.index > t]
    if full:
        y = h1[days == full[-1]]
        L.append(("قمة امبارح", float(y["High"].max()), y["High"].idxmax()))
        L.append(("قاع امبارح", float(y["Low"].min()), y["Low"].idxmin()))
    wk = h1.index.tz_convert("America/New_York")
    wk_id = pd.Series([(t + pd.Timedelta(hours=7)).isocalendar()[:2] for t in wk], index=h1.index)
    weeks = sorted(set(wk_id))
    if len(weeks) >= 2:
        w = h1[wk_id == weeks[-2]] if wk_id.iloc[-1] == weeks[-1] else h1[wk_id == weeks[-1]]
        L.append(("قمة الأسبوع الماضي", float(w["High"].max()), w["High"].idxmax()))
        L.append(("قاع الأسبوع الماضي", float(w["Low"].min()), w["Low"].idxmin()))
    # جلسة آسيا اليوم (01:00-09:00 ألمانيا)
    bl = h1.index.tz_convert("Europe/Berlin")
    today = bl[-1].date()
    asia = h1[(bl.date == today) & (bl.hour >= 1) & (bl.hour < 9)]
    if len(asia) >= 3 and bl[-1].hour >= 9:
        L.append(("قمة آسيا", float(asia["High"].max()), asia["High"].idxmax()))
        L.append(("قاع آسيا", float(asia["Low"].min()), asia["Low"].idxmin()))
    # قمم/قيعان متساوية (Equal Highs/Lows) على الساعة بآخر 5 أيام
    hi, lo = _swings(h1.tail(24 * 5), 2)
    base = h1.tail(24 * 5).index
    for pts, nm_ in ((hi, "قمم متساوية"), (lo, "قيعان متساوية")):
        for j in range(len(pts)):
            for k in range(j + 1, len(pts)):
                if abs(pts[j][1] - pts[k][1]) <= 0.25 * tol and pts[k][0] - pts[j][0] >= 3:
                    p = max(pts[j][1], pts[k][1]) if nm_ == "قمم متساوية" else min(pts[j][1], pts[k][1])
                    L.append((nm_, p, base[pts[k][0]]))
    out, seen = [], []
    for name, p, t in L:
        rest = after(t)
        if name.startswith("قم"):
            swept = (not rest.empty) and float(rest["High"].max()) > p
        else:
            swept = (not rest.empty) and float(rest["Low"].min()) < p
        if swept or any(abs(p - q) <= 0.3 * tol for q in seen):
            continue
        seen.append(p)
        out.append((name, p))
    above = sorted([x for x in out if x[1] > price], key=lambda x: x[1])[:4]
    below = sorted([x for x in out if x[1] < price], key=lambda x: -x[1])[:4]
    return above, below


def sr_clean(h1):
    """منشيل شموع الويكند والشموع المسطّحة (سعر واحد بلا حركة) لأنها بتعمل قمم وقيعان وهمية"""
    sd = pd.Series(session_day(h1.index), index=h1.index)
    ok = (h1["High"] > h1["Low"]) & sd.map(lambda d: d.weekday() < 5).values
    return h1[ok.values]


def sr_text(h1, price):
    h1 = sr_clean(h1)
    sup, res, tol = sr_levels(h1, price)
    stars = lambda x: "⭐" * min(3, max(1, int(x["w"] // 2) + 1))
    L = [f"🧱 الدعوم والمقاومات والسيولة | السعر الآن {price:.2f}", "", "🔴 المقاومات (فوق السعر):"]
    L += [f"   {x['p']:.2f}  {stars(x)} (انلمست {x['n']} مرة)" for x in res] or ["   ما في مقاومة واضحة قريبة"]
    L += ["", "🟢 الدعوم (تحت السعر):"]
    L += [f"   {x['p']:.2f}  {stars(x)} (انلمست {x['n']} مرة)" for x in sup] or ["   ما في دعم واضح قريب"]
    above, below = liquidity(h1, price, tol)
    L += ["", "💧 السيولة فوق السعر (وقف البائعين — السعر ممكن يطلع يسحبها):"]
    L += [f"   {p:.2f}  {n}" for n, p in above] or ["   ما في سيولة واضحة ما انسحبت"]
    L += ["", "💧 السيولة تحت السعر (وقف المشترين — السعر ممكن ينزل يسحبها):"]
    L += [f"   {p:.2f}  {n}" for n, p in below] or ["   ما في سيولة واضحة ما انسحبت"]
    L += ["", "⭐ = قوة المستوى (أكتر = أقوى). السيولة المعروضة بس اللي لسا ما انضربت.",
          "💡 كتير مرات السعر بيسحب السيولة الأقرب وبعدين بيرجع. لا تحط وقفك بالضبط عندها.",
          "(معلومات للمتابعة، مو توصية)"]
    return "\n".join(L)


def cam_levels(H, L, C, day=None):
    rg = H - L
    if rg <= 0:
        return None
    k = rg * 1.1
    return {"day": day, "H": H, "L": L, "C": C,
            "R4": C + k / 2, "R3": C + k / 4, "R2": C + k / 6, "R1": C + k / 12,
            "S1": C - k / 12, "S2": C - k / 6, "S3": C - k / 4, "S4": C - k / 2}


def cam_where(lv, p):
    if p > lv["R4"]:
        return "فوق R4 ← اختراق صاعد، الاتجاه ممكن يكمل 🚀"
    if p < lv["S4"]:
        return "تحت S4 ← اختراق هابط، الاتجاه ممكن يكمل 🔻"
    if p >= lv["R3"]:
        return "بين R3 وR4 ← منطقة بيع محتملة (ارتداد) أو تجهيز لاختراق"
    if p <= lv["S3"]:
        return "بين S4 وS3 ← منطقة شراء محتملة (ارتداد) أو تجهيز لكسر"
    return "بين S3 وR3 ← النطاق الطبيعي لليوم"


def cam_text(lv, p=None, t_d1=None):
    s = (f"📐 مستويات كامارلا لليوم\n"
         f"(من جلسة امبارح: قمة {lv['H']:.2f} | قاع {lv['L']:.2f} | إغلاق {lv['C']:.2f})\n\n"
         f"🚀 R4: {lv['R4']:.2f}  (كسرها = اختراق)\n"
         f"🔴 R3: {lv['R3']:.2f}  (منطقة بيع/ارتداد)\n"
         f"▫️ R2: {lv['R2']:.2f}\n▫️ R1: {lv['R1']:.2f}\n"
         f"▫️ S1: {lv['S1']:.2f}\n▫️ S2: {lv['S2']:.2f}\n"
         f"🟢 S3: {lv['S3']:.2f}  (منطقة شراء/ارتداد)\n"
         f"🔻 S4: {lv['S4']:.2f}  (كسرها = اختراق)")
    if p is not None:
        s += f"\n\n💰 السعر الآن: {p:.2f}\n📍 {cam_where(lv, p)}"
    if t_d1 is not None:
        s += f"\n📈 ترند D1: {nm(t_d1)}"
    return s


def cam_check(price, h1, t_d1=0, m15=None):
    """بيبعت المستويات مع بداية كل يوم، وتنبيه لما السعر يوصل R3/S3 أو يخترق R4/S4.
    تنبيهات للمتابعة بس، مو توصيات دخول."""
    if not cam["on"]:
        return
    lv = camarilla(h1)
    if not lv:
        return
    if cam["day"] != lv["day"]:
        first = cam["day"] is None
        cam.update(day=lv["day"], lv=lv, hit=set())
        # بعد إعادة تشغيل البوت ما منعيد الرسالة إلا بأول 3 ساعات من اليوم
        ny = pd.Timestamp.now(tz="UTC").tz_convert("America/New_York")
        hrs = (ny.hour - 18) % 24
        if not first or hrs < 3:
            send(cam_text(lv, price, t_d1))
        # المستويات اللي السعر أصلاً بعدها ما منبعت عنها تنبيه
        for k in ("R3", "R4"):
            if price >= lv[k]:
                cam["hit"].add(k)
        for k in ("S3", "S4"):
            if price <= lv[k]:
                cam["hit"].add(k)
        return
    cam["lv"] = lv
    a = float(atr(h1).iloc[-1])
    tol = max(0.15 * a, 1.0)
    trend_note = {1: "⚠️ الترند اليومي صاعد، فالبيع هون ضد الترند (خطر أعلى).",
                  -1: "⚠️ الترند اليومي هابط، فالشراء هون ضد الترند (خطر أعلى)."}
    msgs = []
    if "R4" not in cam["hit"] and price >= lv["R4"] + tol:
        cam["hit"].update({"R4", "R3"})
        msgs.append(f"🚀 كامارلا: السعر اخترق R4 ({lv['R4']:.2f}) وصار {price:.2f}\n"
                    "اختراق صاعد: الأفضل ما تبيع عكسه. استنى إغلاق شمعة فوقها أو إعادة اختبار للتأكيد."
                    + ("\n✅ مع الترند اليومي." if t_d1 == 1 else ""))
    elif "R3" not in cam["hit"] and price >= lv["R3"] - tol:
        cam["hit"].add("R3")
        msgs.append(f"🔴 كامارلا: السعر وصل R3 ({lv['R3']:.2f}) — الآن {price:.2f}\n"
                    f"منطقة ارتداد محتملة للبيع. "
                    + ("البوت رح يراقب شمعة الرفض عنك ويبعتلك Upthrust 🔴 إذا تأكدت." if spring["on"]
                       else "راقب شمعة رفض قبل أي دخول.")
                    + f" R4 {lv['R4']:.2f} = حد الاختراق."
                    + ("\n" + trend_note[1] if t_d1 == 1 else ""))
    if "S4" not in cam["hit"] and price <= lv["S4"] - tol:
        cam["hit"].update({"S4", "S3"})
        msgs.append(f"🔻 كامارلا: السعر كسر S4 ({lv['S4']:.2f}) وصار {price:.2f}\n"
                    "اختراق هابط: الأفضل ما تشتري عكسه. استنى إغلاق شمعة تحتها أو إعادة اختبار للتأكيد."
                    + ("\n✅ مع الترند اليومي." if t_d1 == -1 else ""))
    elif "S3" not in cam["hit"] and price <= lv["S3"] + tol:
        cam["hit"].add("S3")
        msgs.append(f"🟢 كامارلا: السعر وصل S3 ({lv['S3']:.2f}) — الآن {price:.2f}\n"
                    f"منطقة ارتداد محتملة للشراء. "
                    + ("البوت رح يراقب شمعة الرفض عنك ويبعتلك Spring 🟢 إذا تأكدت." if spring["on"]
                       else "راقب شمعة رفض قبل أي دخول.")
                    + f" S4 {lv['S4']:.2f} = حد الكسر."
                    + ("\n" + trend_note[-1] if t_d1 == -1 else ""))
    for m in msgs:
        nb = news_block()
        send(m + (f"\n📰 انتبه: خبر قوي قريب ({nb['title']})." if nb else "")
             + "\n(تنبيه مستوى للمتابعة، مو توصية)")
    spring_check(m15, lv, t_d1)


# ---------------- Spring / Upthrust (فكرة وايكوف) على R3/S3 كامارلا ----------------
# بدل "السعر وصل S3، راقب شمعة رفض": البوت بيستنى الرفض بنفسه على شمعة 15 دقيقة مكتملة.
spring = {"on": os.getenv("SPRING_ON", "0") == "1",   # مطفي: /springbt 11-12-2026 خسران (52 صفقة، -0.18R، نص2 -0.42R)
         
          "trend_only": os.getenv("SPRING_TREND_ONLY", "0") == "1", "bar": None}


def spring_eval(m15, lv, t_d1=0):
    """آخر شمعة M15 مكتملة (iloc[-2]):
    نزلت تحت S3 وسكّرت فوقها بالنص العلوي = Spring (شراء)
    طلعت فوق R3 وسكّرت تحتها بالنص السفلي = Upthrust (بيع)"""
    if m15 is None or len(m15) < 30 or not lv:
        return None
    a = float(atr(m15).iloc[-2])
    if not a > 0:
        return None
    o, h, l, c = [float(m15[k].iloc[-2]) for k in ("Open", "High", "Low", "Close")]
    rng = h - l
    if rng <= 0 or rng > 3 * a:                   # شمعة مجنونة (خبر) = مو رفض نظيف
        return None
    pad = max(0.1 * a, 0.3)                       # لازم يكسر المستوى فعلاً، مو يلمسه بس
    sig = None
    if l < lv["S3"] - pad and c > lv["S3"] and (c - l) >= 0.5 * rng:
        sl = min(l - 0.2 * a, c - 0.8 * a)        # حد أدنى لمسافة الوقف
        risk = c - sl
        sig = {"dir": 1, "lvl": "S3", "x": l, "entry": c, "sl": sl,
               "tp1": max(lv["S1"], c + risk), "tp": max(lv["R1"], c + 2 * risk)}
    elif h > lv["R3"] + pad and c < lv["R3"] and (h - c) >= 0.5 * rng:
        sl = max(h + 0.2 * a, c + 0.8 * a)
        risk = sl - c
        sig = {"dir": -1, "lvl": "R3", "x": h, "entry": c, "sl": sl,
               "tp1": min(lv["R1"], c - risk), "tp": min(lv["S1"], c - 2 * risk)}
    if sig:
        sig["bar"] = m15.index[-2]
        sig["with"] = 1 if sig["dir"] == t_d1 else (0 if t_d1 == 0 else -1)
    return sig


def spring_text(sp, lv):
    buy = sp["dir"] == 1
    lvl = lv[sp["lvl"]]
    head = (f"🟢 Spring على S3 ({lvl:.2f}) — رفض مؤكد\n"
            f"شمعة 15 دقيقة نزلت لـ {sp['x']:.2f} وسكّرت فوق S3 على {sp['entry']:.2f}") if buy else (
           f"🔴 Upthrust على R3 ({lvl:.2f}) — رفض مؤكد\n"
           f"شمعة 15 دقيقة طلعت لـ {sp['x']:.2f} وسكّرت تحت R3 على {sp['entry']:.2f}")
    risk = abs(sp["entry"] - sp["sl"])
    tr = {1: "✅ مع الترند اليومي.",
          0: "⚪ الترند اليومي محايد.",
          -1: "⚠️ ضد الترند اليومي: لوت صغير أو لا تدخل."}[sp["with"]]
    return (f"{head}\n\n"
            f"📥 دخول {'شراء' if buy else 'بيع'}: {sp['entry']:.2f}\n"
            f"🛑 وقف: {sp['sl']:.2f} (مخاطرة {risk:.2f}$)\n"
            f"🎯 هدف 1: {sp['tp1']:.2f} | هدف 2: {sp['tp']:.2f}\n"
            f"{tr}")


def spring_check(m15, lv, t_d1=0):
    if not spring["on"] or m15 is None or len(m15) < 30:
        return
    # الشمعة لازم تكون من نفس يوم المستويات (مو آخر شمعة من امبارح)
    if session_day(m15.index[-2:-1])[0] != lv["day"]:
        return
    sp = spring_eval(m15, lv, t_d1)
    if not sp or sp["bar"] == spring["bar"]:
        return
    if spring["trend_only"] and sp["with"] == -1:
        return
    key = "SPR" if sp["dir"] == 1 else "UPT"     # مرة وحدة لكل جهة باليوم
    if key in cam["hit"]:
        return
    cam["hit"].add(key)
    spring["bar"] = sp["bar"]
    nb = news_block()
    send(spring_text(sp, lv) + (f"\n📰 انتبه: خبر قوي قريب ({nb['title']})." if nb else "")
         + "\n(إشارة Spring/Upthrust — القرار إلك)")


def run_spring_bt(cid):
    """اختبار Spring/Upthrust على كامارلا لآخر ~60 يوم M15، بعد السبريد، صفقة وحدة بنفس الوقت.
    القاعدة: منخليها بس إذا ≥20 صفقة وربحانة بالنصّين، وإلا بتنطفي."""
    try:
        reply(cid, "⏳ اختبار Spring/Upthrust على كامارلا (آخر ~60 يوم، M15)...")
        raw = get_raw("15m", "60d")
        if raw.index.tz is None:
            raw.index = raw.index.tz_localize("UTC")
        d1 = get_raw("1d", "2y")
        d1_dates = [x.date() for x in d1.index]
        sdays = list(session_day(raw.index))
        keys = sorted(set(sdays))
        hlc = {}
        for k, g in raw.groupby(pd.Series(sdays, index=raw.index)):
            hlc[k] = (float(g["High"].max()), float(g["Low"].min()), float(g["Close"].iloc[-1]))
        lvs, tds = {}, {}
        for a_, b_ in zip(keys[1:], keys[2:]):    # منتجاهل أول يوم (ناقص)
            lv = cam_levels(*hlc[a_], b_)
            if lv:
                lvs[b_] = lv
                sub = d1[[x <= b_ for x in d1_dates]]
                tds[b_] = trend(sub) if len(sub) >= 60 else 0
        res = {"all": [], "with": [], "neu": [], "against": []}
        done, busy = set(), -1
        for i in range(60, len(raw) - 2):
            k = sdays[i]
            lv = lvs.get(k)
            if not lv or i <= busy:
                continue
            w = raw.iloc[i - 60:i + 2]           # iloc[-2] = الشمعة i (مكتملة)
            sp = spring_eval(w, lv, tds[k])
            if not sp or (k, sp["dir"]) in done:
                continue
            done.add((k, sp["dir"]))
            risk = abs(sp["entry"] - sp["sl"])
            R, j = sim_r(raw, i + 1, sp["dir"], sp["entry"], sp["sl"], sp["tp1"], sp["tp"], 32)
            busy = j
            r = R - SPREAD / risk
            res["all"].append(r)
            res[{1: "with", 0: "neu", -1: "against"}[sp["with"]]].append(r)
        ndays = max((raw.index[-1] - raw.index[0]).days, 1)

        def ok(r):
            h = len(r) // 2
            return len(r) >= 20 and stats(r[:h])["avg"] > 0 and stats(r[h:])["avg"] > 0

        L = [f"📊 Spring/Upthrust على كامارلا (بعد سبريد {SPREAD}$)",
             f"بعد الهدف 1: {'📈 وقف متحرك' if trail['on'] else '⚪ وقف ثابت عند الدخول'}"]
        for key, title in (("all", "الكل"), ("with", "✅ مع الترند"), ("neu", "⚪ ترند محايد"),
                           ("against", "⚠️ ضد الترند")):
            r = res[key]
            h = len(r) // 2
            L += ["", f"{'✅' if ok(r) else '❌'} {title}", f"{line(r)} | ~{len(r) / ndays * 7:.1f}/أسبوع"]
            if h:
                L.append(f"   نص1 {stats(r[:h])['avg']:+.2f}R | نص2 {stats(r[h:])['avg']:+.2f}R")
        wt = res["with"] + res["neu"]
        if ok(res["all"]):
            spring.update(on=True, trend_only=False)
            L += ["", "🟢 النتيجة: ناجحة ← Spring/Upthrust شغالة بكل الاتجاهات."]
        elif ok(wt):
            spring.update(on=True, trend_only=True)
            L += ["", "🟡 النتيجة: ناجحة بس مع الترند ← بيوصلك بس اللي مع الترند (أو محايد).",
                  "لتثبيتها بعد إعادة التشغيل: SPRING_TREND_ONLY=1 على Render."]
        else:
            spring["on"] = False
            L += ["", "🔴 النتيجة: ما نجحت (أقل من 20 صفقة أو خسرانة بنص) ← انطفت حسب الاتفاق.",
                  "لتثبيت الإطفاء بعد إعادة التشغيل: SPRING_ON=0 على Render."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


# ---------------- افتتاح نيويورك: تلاعب ← توسع ← انعكاس (Power of 3 / AMD) ----------------
# 9:30 نيويورك = 15:30 ألمانيا. الفكرة: أول نص ساعة السعر بيضرب جهة (تلاعب/صيد ستوبات)،
# بعدين بيرجع يسكّر فوق/تحت سعر الافتتاح ← دخول بعكس التلاعب (التوسع)،
# والخروج إجباري 10:30 نيويورك (16:30 ألمانيا) قبل مرحلة الانعكاس.
AMD_OPEN = (9, 30)
AMD_MANIP_END = (10, 0)          # التلاعب لازم يصير بأول نص ساعة
AMD_TRIG_END = (10, 15)          # آخر وقت لشمعة التأكيد
AMD_EXIT = (10, 30)              # خروج بالوقت (نهاية التوسع)
AMD_MANIP = float(os.getenv("AMD_MANIP", "0.5"))   # أقل عمق للتلاعب تحت/فوق الافتتاح (ATR M5)
amd = {"on": os.getenv("AMD_ON", "0") == "1",  # مطفي: /amdbt 11-12-2026 خسران (29 صفقة، -0.16R)
       "trend_only": os.getenv("AMD_TREND_ONLY", "0") == "1",
       "day": None, "sig": None, "done": False}


def _hm(t):
    return t.hour * 60 + t.minute


def amd_scan(m5, t_d1=0):
    """m5: شموع 5 دقائق مكتملة لنفس يوم نيويورك (من قبل الافتتاح بشوي). بترجع أول إشارة أو None."""
    if m5 is None or len(m5) < 20:
        return None
    ny = m5.index.tz_convert("America/New_York")
    mins = [_hm(t) for t in ny]
    o_min = AMD_OPEN[0] * 60 + AMD_OPEN[1]
    try:
        k0 = mins.index(o_min)
    except ValueError:
        return None                                # ما في شمعة 9:30 (فجوة بيانات)
    if k0 < 15:
        return None
    a = float(atr(m5.iloc[:k0]).iloc[-1])
    if not a > 0:
        return None
    O = float(m5["Open"].iloc[k0])
    need = max(AMD_MANIP * a, 1.0)
    lo, hi = O, O
    lo_i = hi_i = None
    me = AMD_MANIP_END[0] * 60 + AMD_MANIP_END[1]
    te = AMD_TRIG_END[0] * 60 + AMD_TRIG_END[1]
    for k in range(k0, len(m5)):
        m = mins[k]
        if m >= te:
            break
        h, l, c = (float(m5[x].iloc[k]) for x in ("High", "Low", "Close"))
        if m < me:
            if l < lo:
                lo, lo_i = l, k
            if h > hi:
                hi, hi_i = h, k
        sig = None
        # تلاعب لتحت ثم إغلاق فوق الافتتاح = شراء
        if lo_i is not None and k > lo_i and O - lo >= need and c > O:
            sl = min(lo - 0.2 * a, c - 0.8 * a)
            sig = {"dir": 1, "x": lo, "sl": sl}
        elif hi_i is not None and k > hi_i and hi - O >= need and c < O:
            sl = max(hi + 0.2 * a, c + 0.8 * a)
            sig = {"dir": -1, "x": hi, "sl": sl}
        if sig:
            risk = abs(c - sig["sl"])
            if risk > 4 * a:                       # تلاعب أكبر من اللازم = مو نمط نظيف
                return None
            d = sig["dir"]
            sig.update(entry=c, open=O, i=k, bar=m5.index[k], tp1=c + d * risk, tp=c + d * 2 * risk,
                       with_=1 if d == t_d1 else (0 if t_d1 == 0 else -1))
            return sig
    return None


def amd_text(s):
    buy = s["dir"] == 1
    risk = abs(s["entry"] - s["sl"])
    tr = {1: "✅ مع الترند اليومي.", 0: "⚪ الترند اليومي محايد.",
          -1: "⚠️ ضد الترند اليومي: لوت صغير أو لا تدخل."}[s["with_"]]
    return (f"🗽 افتتاح نيويورك — تلاعب ثم توسع\n"
            f"الافتتاح {s['open']:.2f}، السعر {'نزل' if buy else 'طلع'} لـ {s['x']:.2f} (صيد ستوبات) "
            f"ورجع سكّر {'فوق' if buy else 'تحت'} الافتتاح على {s['entry']:.2f}\n\n"
            f"📥 دخول {'شراء' if buy else 'بيع'}: {s['entry']:.2f}\n"
            f"🛑 وقف: {s['sl']:.2f} (مخاطرة {risk:.2f}$)\n"
            f"🎯 هدف 1: {s['tp1']:.2f} | هدف 2: {s['tp']:.2f}\n"
            f"⏰ سكّر الصفقة الساعة {to_local_hm(AMD_EXIT)} بتوقيت ألمانيا مهما صار (بعدها مرحلة الانعكاس)\n"
            f"{tr}")


def to_local_hm(hm):
    ny = pd.Timestamp.now(tz="America/New_York").normalize() + pd.Timedelta(hours=hm[0], minutes=hm[1])
    return ny.tz_convert("Europe/Berlin").strftime("%H:%M")


def amd_check(t_d1=0):
    """بتشتغل بس بين 9:30 و 10:35 نيويورك، فطلب M5 ما بيصير إلا بهالساعة (توفير طلبات Twelve Data)."""
    if not amd["on"]:
        return
    now = pd.Timestamp.now(tz="America/New_York")
    if now.weekday() >= 5:
        return
    day, m = now.date(), _hm(now)
    if amd["day"] != day:
        amd.update(day=day, sig=None, done=False)
    o_min = AMD_OPEN[0] * 60 + AMD_OPEN[1]
    x_min = AMD_EXIT[0] * 60 + AMD_EXIT[1]
    if m < o_min + 5 or m > x_min + 10:
        return
    s = amd["sig"]
    if s:
        if not s.get("closed") and m >= x_min:
            s["closed"] = True
            p = spot_price() or float(snap["m15"]["Close"].iloc[-1])
            rv = (p - s["entry"]) * s["dir"] / abs(s["entry"] - s["sl"])
            send(f"⏰ {to_local_hm(AMD_EXIT)}: انتهت مرحلة التوسع لصفقة افتتاح نيويورك 🗽\n"
                 f"السعر {p:.2f} ({rv:+.2f}R تقريباً). إذا لسا مفتوحة سكّرها هلأ.")
        return
    if amd["done"] or m >= AMD_TRIG_END[0] * 60 + AMD_TRIG_END[1] + 5:
        return
    raw = shift(get_raw("5m", "1d"))
    if raw.index.tz is None:
        raw.index = raw.index.tz_localize("UTC")
    ny = raw.index.tz_convert("America/New_York")
    w = raw[[t.date() == day for t in ny]]
    w = w.iloc[:-1]                                # آخر شمعة لسا ما سكّرت
    s = amd_scan(w, t_d1)
    if not s:
        return
    amd["done"] = True                             # صفقة وحدة باليوم
    if s["bar"] < pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=15):
        return                                     # إشارة قديمة (بعد إعادة تشغيل) — لا تبعتها
    if amd["trend_only"] and s["with_"] == -1:
        return
    nb = news_block()
    amd["sig"] = s
    send(amd_text(s) + (f"\n📰 انتبه: خبر قوي قريب ({nb['title']})." if nb else "")
         + "\n(إشارة افتتاح نيويورك — القرار إلك)")


def run_amd_bt(cid):
    """اختبار نمط افتتاح نيويورك على آخر ~60 يوم M5، بعد السبريد.
    القاعدة: منخليه بس إذا ≥20 صفقة وربحان بالنصّين، وإلا بينطفي."""
    try:
        reply(cid, "⏳ اختبار نمط افتتاح نيويورك (تلاعب ← توسع) على آخر ~60 يوم M5...")
        raw = get_raw("5m", "60d")
        if raw.index.tz is None:
            raw.index = raw.index.tz_localize("UTC")
        d1 = get_raw("1d", "2y")
        d1_dates = [x.date() for x in d1.index]
        ny = raw.index.tz_convert("America/New_York")
        days = pd.Series(range(len(raw)), index=raw.index).groupby([t.date() for t in ny])
        x_min = AMD_EXIT[0] * 60 + AMD_EXIT[1]
        res = {"all": [], "with": [], "neu": [], "against": []}
        wins_by = {1: [], -1: []}
        for day, g in days:
            idx = list(g.values)
            if len(idx) < 30:
                continue
            sub = d1[[x < day for x in d1_dates]]
            td = trend(sub) if len(sub) >= 60 else 0
            s = amd_scan(raw.iloc[idx[0]:idx[-1] + 1], td)
            if not s:
                continue
            i = idx[0] + s["i"]
            ex = next((j for j in idx if j > i and _hm(ny[j]) >= x_min), None)
            if ex is None or ex - (i + 1) < 1:
                continue
            risk = abs(s["entry"] - s["sl"])
            R, _ = sim_r(raw, i + 1, s["dir"], s["entry"], s["sl"], s["tp1"], s["tp"], ex - (i + 1))
            r = R - SPREAD / risk
            res["all"].append(r)
            res[{1: "with", 0: "neu", -1: "against"}[s["with_"]]].append(r)
            wins_by[s["dir"]].append(r)
        ndays = max((raw.index[-1] - raw.index[0]).days, 1)

        def ok(r):
            h = len(r) // 2
            return len(r) >= 20 and stats(r[:h])["avg"] > 0 and stats(r[h:])["avg"] > 0

        L = [f"📊 افتتاح نيويورك 🗽 تلاعب ← توسع (بعد سبريد {SPREAD}$)",
             f"دخول بعد ما يرجع السعر يسكّر عكس التلاعب، خروج {to_local_hm(AMD_EXIT)} ألمانيا",
             f"بعد الهدف 1: {'📈 وقف متحرك' if trail['on'] else '⚪ وقف ثابت عند الدخول'}"]
        for key, title in (("all", "الكل"), ("with", "✅ مع الترند"), ("neu", "⚪ ترند محايد"),
                           ("against", "⚠️ ضد الترند")):
            r = res[key]
            h = len(r) // 2
            L += ["", f"{'✅' if ok(r) else '❌'} {title}", f"{line(r)} | ~{len(r) / ndays * 7:.1f}/أسبوع"]
            if h:
                L.append(f"   نص1 {stats(r[:h])['avg']:+.2f}R | نص2 {stats(r[h:])['avg']:+.2f}R")
        for d_, t_ in ((1, "شراء"), (-1, "بيع")):
            if wins_by[d_]:
                L.append(f"{t_}: {line(wins_by[d_])}")
        wt = res["with"] + res["neu"]
        if ok(res["all"]):
            amd.update(on=True, trend_only=False)
            L += ["", "🟢 النتيجة: ناجح ← إشارات افتتاح نيويورك شغالة بكل الاتجاهات."]
        elif ok(wt):
            amd.update(on=True, trend_only=True)
            L += ["", "🟡 النتيجة: ناجح بس مع الترند ← بيوصلك بس اللي مع الترند (أو محايد).",
                  "لتثبيتها بعد إعادة التشغيل: AMD_TREND_ONLY=1 على Render."]
        else:
            amd["on"] = False
            L += ["", "🔴 النتيجة: ما نجح (أقل من 20 صفقة أو خسران بنص) ← انطفى حسب الاتفاق.",
                  "لتثبيت الإطفاء بعد إعادة التشغيل: AMD_ON=0 على Render."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


# ---------------- ORB: نطاق أول نص ساعة لافتتاح لندن ونيويورك ----------------
# النطاق = أول شمعتين M15 بعد الافتتاح (لندن 08:00 لندن، نيويورك 9:30 نيويورك).
# نوعين إشارات، كل نوع مرة وحدة بكل جلسة:
#   brk  = اختراق: شمعة 15 دقيقة بتسكّر برا النطاق (افتراضياً مع الترند اليومي بس)
#   fail = اختراق فاشل: السعر بيكسر جهة وبيرجع يسكّر جوا النطاق ← دخول بعكس الكسر
ORB_SESS = {"lon": ("لندن", "Europe/London", (8, 0)), "ny": ("نيويورك", "America/New_York", (9, 30))}
ORB_WIN = 3 * 60                  # الإشارة لازم تطلع خلال 3 ساعات من الافتتاح
ORB_MAXBARS = 16                  # أقصى مدة للصفقة: 4 ساعات
ORB_RMIN = float(os.getenv("ORB_RMIN", "0.5"))   # أقل عرض للنطاق (ATR M15)
ORB_RMAX = float(os.getenv("ORB_RMAX", "3.0"))   # أعرض من هيك = ستوب كبير، منتجاهل
orb = {"brk": os.getenv("ORB_BRK", "0") == "1", "fail": os.getenv("ORB_FAIL", "0") == "1",  # الاختراق مطفي (11-12: /orbbt خسران بالنصّين)، والفاشل مطفي 31-12-2026 (/orbold: 713 صفقة، -0.03R، نص1 -0.10R)
       "brk_trend": os.getenv("ORB_BRK_TREND", "1") == "1",       # الاختراق مع الترند بس (افتراضي)
       "fail_trend": os.getenv("ORB_FAIL_TREND", "0") == "1",
       "sent": set(), "open": []}           # open: صفقات ORB المبعوتة، منتابعها لحد ما تسكّر وتنسجل بـ /stats


def _utc_idx(df):
    return df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")


def orb_open(sess, day):
    """وقت افتتاح الجلسة (UTC) لتاريخ معيّن بتوقيت المدينة"""
    _, tz, (h, m) = ORB_SESS[sess]
    return (pd.Timestamp(day).tz_localize(tz) + pd.Timedelta(hours=h, minutes=m)).tz_convert("UTC")


def orb_scan(m15, op, t_d1=0, upto=None):
    """m15: شموع مكتملة (مع تاريخ قبل الافتتاح لحساب ATR). op: وقت الافتتاح UTC.
    بترجع dict: {"brk": إشارة أو None, "fail": إشارة أو None, "rng": (lo, hi)} أو None."""
    idx = _utc_idx(m15)
    k0 = int(idx.searchsorted(op))
    if k0 < 20 or k0 + 2 >= len(m15) or idx[k0] != op or idx[k0 + 1] != op + pd.Timedelta(minutes=15):
        return None                                # فجوة بيانات حول الافتتاح
    a = float(atr(m15.iloc[:k0]).iloc[-1])
    if not a > 0:
        return None
    hi = float(m15["High"].iloc[k0:k0 + 2].max())
    lo = float(m15["Low"].iloc[k0:k0 + 2].min())
    w = hi - lo
    out = {"brk": None, "fail": None, "rng": (lo, hi), "a": a}
    if not (ORB_RMIN * a <= w <= ORB_RMAX * a):
        out["bad"] = True
        return out
    mid = (hi + lo) / 2
    pad = max(0.1 * a, 0.3)
    end = op + pd.Timedelta(minutes=ORB_WIN)
    last = len(m15) if upto is None else min(upto + 1, len(m15))
    up_x = dn_x = None                             # أبعد نقطة كسر فوق/تحت
    for k in range(k0 + 2, last):
        if idx[k] >= end:
            break
        o, h, l, c = (float(m15[x].iloc[k]) for x in ("Open", "High", "Low", "Close"))
        if h - l > 3 * a:                          # شمعة خبر مجنونة
            continue
        # --- اختراق ---
        if out["brk"] is None:
            d = 1 if c > hi + pad and c > o else (-1 if c < lo - pad and c < o else 0)
            if d:
                sl = min(mid, c - 0.8 * a) if d == 1 else max(mid, c + 0.8 * a)
                risk = abs(c - sl)
                if risk <= 2.5 * a:
                    out["brk"] = {"type": "brk", "dir": d, "entry": c, "sl": sl,
                                  "tp1": c + d * risk, "tp": c + d * 2 * risk, "i": k, "bar": m15.index[k]}
        # --- اختراق فاشل ---
        if h > hi + pad:
            up_x = max(up_x or h, h)
        if l < lo - pad:
            dn_x = min(dn_x or l, l)
        if out["fail"] is None:
            sig = None
            if up_x is not None and c < hi and c < o:        # كسر فوق ورجع سكّر جوا = بيع
                sl = max(up_x + 0.2 * a, c + 0.8 * a)
                sig = {"dir": -1, "x": up_x, "sl": sl}
            elif dn_x is not None and c > lo and c > o:      # كسر تحت ورجع سكّر جوا = شراء
                sl = min(dn_x - 0.2 * a, c - 0.8 * a)
                sig = {"dir": 1, "x": dn_x, "sl": sl}
            if sig:
                risk = abs(c - sig["sl"])
                if risk <= 2.5 * a:
                    d = sig["dir"]
                    sig.update(type="fail", entry=c, tp1=c + d * risk, tp=c + d * 2 * risk,
                               i=k, bar=m15.index[k])
                    out["fail"] = sig
                else:
                    up_x = dn_x = None             # كسر أكبر من اللازم، منبلش من جديد
        if out["brk"] and out["fail"]:
            break
    for s in (out["brk"], out["fail"]):
        if s:
            s["with_"] = 1 if s["dir"] == t_d1 else (0 if t_d1 == 0 else -1)
            s["lo"], s["hi"] = lo, hi
    return out


def orb_text(s, sess):
    buy = s["dir"] == 1
    risk = abs(s["entry"] - s["sl"])
    name = ORB_SESS[sess][0]
    if s["type"] == "brk":
        head = (f"🏁 ORB {name} — اختراق {'صاعد ↑' if buy else 'هابط ↓'}\n"
                f"نطاق أول نص ساعة: {s['lo']:.2f} - {s['hi']:.2f}\n"
                f"شمعة 15 دقيقة سكّرت {'فوقه' if buy else 'تحته'} على {s['entry']:.2f}")
    else:
        head = (f"🔁 ORB {name} — اختراق فاشل\n"
                f"نطاق أول نص ساعة: {s['lo']:.2f} - {s['hi']:.2f}\n"
                f"السعر كسر {'تحت لـ' if buy else 'فوق لـ'} {s['x']:.2f} ورجع سكّر جوا النطاق على {s['entry']:.2f}")
    tr = {1: "✅ مع الترند اليومي.", 0: "⚪ الترند اليومي محايد.",
          -1: "⚠️ ضد الترند اليومي: لوت صغير أو لا تدخل."}[s["with_"]]
    return (f"{head}\n\n"
            f"📥 دخول {'شراء' if buy else 'بيع'}: {s['entry']:.2f}\n"
            f"🛑 وقف: {s['sl']:.2f} (مخاطرة {risk:.2f}$)\n"
            f"🎯 هدف 1: {s['tp1']:.2f} | هدف 2: {s['tp']:.2f}\n"
            f"⏰ إذا ما ضرب شي خلال 4 ساعات سكّرها.\n"
            f"{tr}")


def orb_check(m15, t_d1=0):
    if not (orb["brk"] or orb["fail"]) or m15 is None or len(m15) < 60:
        return
    now = pd.Timestamp.now(tz="UTC")
    w = m15.iloc[:-1]                              # آخر شمعة لسا ما سكّرت
    for sess, (_, tz, _) in ORB_SESS.items():
        day = now.tz_convert(tz).date()
        op = orb_open(sess, day)
        if not (op + pd.Timedelta(minutes=30) <= now <= op + pd.Timedelta(minutes=ORB_WIN + 20)):
            continue
        res = orb_scan(w, op, t_d1)
        if not res:
            continue
        for typ in ("brk", "fail"):
            s = res.get(typ)
            key = (str(day), sess, typ)
            if not s or not orb[typ] or key in orb["sent"]:
                continue
            orb["sent"].add(key)                   # مرة وحدة لكل نوع بكل جلسة
            tb = pd.Timestamp(s["bar"])
            tb = tb.tz_convert("UTC") if tb.tzinfo else tb.tz_localize("UTC")
            if tb < now - pd.Timedelta(minutes=35):
                continue                           # إشارة قديمة (بعد إعادة تشغيل)
            if orb[typ + "_trend"] and s["with_"] != 1:
                continue
            nb = news_block()
            send(orb_text(s, sess) + (f"\n📰 انتبه: خبر قوي قريب ({nb['title']})." if nb else "")
                 + "\n(إشارة ORB — القرار إلك)")
            if typ == "fail":
                orb["open"].append({**s, "kind": "orb", "bar": tb, "tp1_sent": False})
    if len(orb["sent"]) > 40:
        orb["sent"] = set(sorted(orb["sent"])[-12:])


def orb_track(m15):
    """بتتابع صفقات ORB المبعوتة على شموع M15 المسكّرة: تنبيه عند الهدف 1 (انقل الوقف للدخول)،
    ورسالة إغلاق، وتسجيل النتيجة بـ /stats. (بعد الهدف 1 الوقف ثابت عند الدخول، متل ما بيوصلك.)
    ملاحظة: الصفقات المفتوحة بتضيع إذا Render عمل إعادة تشغيل."""
    if not orb["open"] or m15 is None or len(m15) < 3:
        return
    closed = m15.iloc[:-1]
    idx = _utc_idx(closed)
    keep = []
    for p in orb["open"]:
        i0 = int(idx.searchsorted(p["bar"], side="right"))   # أول شمعة بعد شمعة الإشارة
        n_after = len(closed) - i0
        if n_after <= 0:
            keep.append(p)
            continue
        info = {}
        mb = min(ORB_MAXBARS, n_after)
        R_, _ = sim_trade(closed, i0, p["dir"], p["entry"], p["sl"], p["tp1"], p["tp"], mb, False, info)
        d, risk = p["dir"], abs(p["entry"] - p["sl"])
        if info["hit"] is None and n_after < ORB_MAXBARS:
            if info["be"] and not p["tp1_sent"]:
                p["tp1_sent"] = True
                send(f"🔔 ORB: وصل السعر الهدف 1 ({p['tp1']:.2f}). انقل الوقف إلى الدخول {p['entry']:.2f}.")
            keep.append(p)
            continue
        side = "شراء" if d == 1 else "بيع"
        if info["hit"] == "tp":
            res, msg = "tp", f"🎯 ORB: تحقق الهدف النهائي لصفقة {side} من {p['entry']:.2f}! ربح {R_:+.1f}R ✅"
        elif info["hit"] == "stop" and info["be"]:
            res, msg = "be", f"⚪ ORB: صفقة {side} من {p['entry']:.2f} سكّرت على الدخول بعد الهدف 1 (تعادل)."
        elif info["hit"] == "stop":
            res, msg = "sl", f"🛑 ORB: صفقة {side} من {p['entry']:.2f} ضربت الوقف ({R_:+.1f}R)."
        else:
            res, msg = "exp", (f"⌛ ORB: خلصت الـ4 ساعات لصفقة {side} من {p['entry']:.2f}. سكّرها هلأ "
                               f"({R_:+.1f}R تقريباً).")
        send(msg)
        journal_add(p["kind"], d, p["entry"], res, R_ if risk else 0.0)
    orb["open"] = keep


def run_orb_bt(cid):
    """اختبار ORB (اختراق + اختراق فاشل) لجلستي لندن ونيويورك على آخر ~60 يوم M15، بعد السبريد.
    القاعدة: كل نوع منخليه بس إذا ≥20 صفقة وربحان بالنصّين، وإلا بينطفي."""
    try:
        reply(cid, "⏳ اختبار ORB لندن + نيويورك (اختراق واختراق فاشل) على آخر ~60 يوم M15...")
        raw = get_raw("15m", "60d")
        if raw.index.tz is None:
            raw.index = raw.index.tz_localize("UTC")
        d1 = get_raw("1d", "2y")
        d1_dates = [x.date() for x in d1.index]
        idx = raw.index.tz_convert("UTC")
        days = sorted({t.date() for t in idx})
        cats = ("all", "with", "neu", "against")
        res = {t: {c: [] for c in cats} for t in ("brk", "fail")}
        by_sess = {(t, s): [] for t in ("brk", "fail") for s in ORB_SESS}
        busy = {"brk": -1, "fail": -1}
        for day in days:
            if day.weekday() >= 5:
                continue
            sub = d1[[x < day for x in d1_dates]]
            td = trend(sub) if len(sub) >= 60 else 0
            for sess in ORB_SESS:
                op = orb_open(sess, day)
                k0 = int(idx.searchsorted(op))
                if k0 < 60 or k0 >= len(raw) - 20:
                    continue
                w = raw.iloc[k0 - 60:min(k0 + ORB_WIN // 15 + 2, len(raw))]
                out = orb_scan(w, op, td)
                if not out:
                    continue
                for typ in ("brk", "fail"):
                    s = out.get(typ)
                    if not s:
                        continue
                    i = k0 - 60 + s["i"]
                    if i <= busy[typ] or i + 2 >= len(raw):
                        continue
                    risk = abs(s["entry"] - s["sl"])
                    R, j = sim_r(raw, i + 1, s["dir"], s["entry"], s["sl"], s["tp1"], s["tp"], ORB_MAXBARS)
                    busy[typ] = j
                    r = R - SPREAD / risk
                    res[typ]["all"].append(r)
                    res[typ][{1: "with", 0: "neu", -1: "against"}[s["with_"]]].append(r)
                    by_sess[(typ, sess)].append(r)
        ndays = max((raw.index[-1] - raw.index[0]).days, 1)

        def ok(r):
            h = len(r) // 2
            return len(r) >= 20 and stats(r[:h])["avg"] > 0 and stats(r[h:])["avg"] > 0

        L = [f"📊 ORB لندن + نيويورك (بعد سبريد {SPREAD}$، أقصى مدة 4 ساعات)",
             f"بعد الهدف 1: {'📈 وقف متحرك' if trail['on'] else '⚪ وقف ثابت عند الدخول'}"]
        for typ, title, env_ in (("brk", "🏁 الاختراق", "BRK"), ("fail", "🔁 الاختراق الفاشل", "FAIL")):
            L += ["", f"━━ {title} ━━"]
            for key, t_ in (("all", "الكل"), ("with", "✅ مع الترند"), ("neu", "⚪ ترند محايد"),
                            ("against", "⚠️ ضد الترند")):
                r = res[typ][key]
                h = len(r) // 2
                L.append(f"{'✅' if ok(r) else '❌'} {t_}: {line(r)} | ~{len(r) / ndays * 7:.1f}/أسبوع")
                if h:
                    L.append(f"   نص1 {stats(r[:h])['avg']:+.2f}R | نص2 {stats(r[h:])['avg']:+.2f}R")
            for sess, (nm_, _, _) in ORB_SESS.items():
                if by_sess[(typ, sess)]:
                    L.append(f"   {nm_}: {line(by_sess[(typ, sess)])}")
            wt = res[typ]["with"] if typ == "brk" else res[typ]["with"] + res[typ]["neu"]
            if ok(res[typ]["all"]):
                orb.update({typ: True, typ + "_trend": False})
                L.append(f"🟢 ناجح ← {title} شغال بكل الاتجاهات.")
            elif ok(wt):
                orb.update({typ: True, typ + "_trend": True})
                L.append(f"🟡 ناجح بس مع الترند ← بيوصلك بس اللي مع الترند. "
                         f"لتثبيتها: ORB_{env_}_TREND=1 على Render.")
            else:
                orb[typ] = False
                L.append(f"🔴 ما نجح (أقل من 20 صفقة أو خسران بنص) ← انطفى حسب الاتفاق. "
                         f"لتثبيت الإطفاء: ORB_{env_}=0 على Render.")
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


# ---------------- سحب السيولة 💧 (Liquidity Sweep) ----------------
# الفكرة: فوق القمم وتحت القيعان المعروفة في ستوبات كتير. السعر بيسحبها (ذيل برا المستوى وإغلاق جوّا)،
# وبعدين CISD: إغلاق ورا افتتاح آخر سلسلة شموع عكسنا ← هون الدخول. الوقف ورا ذيل السحب، هدف 1R ثم 2R.
# المستويات: قمة/قاع امبارح، قمة/قاع آسيا، قمم/قيعان متساوية (Equal Highs/Lows)، وآخر قمة/قاع سوينغ على M15.
# مختلف عن ICT 🎯: ما في شرط Kill Zone ولا رجوع لـFVG (هاد اللي خلّى ICT يطلع صفر صفقات)، وشغال 24 ساعة.
SWP_MAXBARS = 16                  # أقصى مدة للصفقة: 4 ساعات
SWP_CONF = 8                      # الـCISD لازم يصير خلال 8 شمعات (ساعتين) من السحب
swp = {"on": os.getenv("SWP_ON", "0") == "1",   # مطفي: /sweepbt 11-12-2026 خسران (12 صفقة، -0.52R)
       "trend_only": os.getenv("SWP_TREND_ONLY", "0") == "1",
       "sent": set()}


def swp_arrays(m15):
    """تحضير المصفوفات مرة وحدة (للفحص المباشر وللباك تست)"""
    idx = _utc_idx(m15)
    days = np.array(session_day(idx))
    return {"H": m15["High"].to_numpy(float), "L": m15["Low"].to_numpy(float),
            "C": m15["Close"].to_numpy(float), "O": m15["Open"].to_numpy(float),
            "A": atr(m15).to_numpy(float), "day": days, "hr": np.array(idx.hour), "idx": m15.index}


def swp_levels(X, s):
    """مستويات السيولة اللي لسا ما انسحبت قبل الشمعة s: [(الاسم، المستوى، 1=قاع/-1=قمة)]"""
    H, L, A, day, hr = X["H"], X["L"], X["A"], X["day"], X["hr"]
    out = []
    a = A[s - 1]
    t0 = s
    while t0 > 0 and day[t0 - 1] == day[s]:
        t0 -= 1                                          # أول شمعة باليوم الحالي
    today_h = H[t0:s].max() if s > t0 else -np.inf
    today_l = L[t0:s].min() if s > t0 else np.inf
    # 1) قمة وقاع امبارح (إذا لسا ما انضربت اليوم)
    p0 = t0
    while p0 > 0 and day[p0 - 1] == day[t0 - 1]:
        p0 -= 1
    if t0 - p0 >= 40:
        ph, pl = H[p0:t0].max(), L[p0:t0].min()
        if today_h < ph:
            out.append(("قمة امبارح", ph, -1))
        if today_l > pl:
            out.append(("قاع امبارح", pl, 1))
    # 2) آسيا: من بداية اليوم لحد 07:00 UTC، والسحب بعدها
    if 7 <= hr[s] < 21:
        asia = [k for k in range(t0, s) if hr[k] >= 21 or hr[k] < 7]
        if len(asia) >= 16:
            ah, al = H[asia].max(), L[asia].min()
            last = asia[-1] + 1
            if last >= s or H[last:s].max() < ah:
                out.append(("قمة آسيا", ah, -1))
            if last >= s or L[last:s].min() > al:
                out.append(("قاع آسيا", al, 1))
    # 3) قمم/قيعان متساوية: قمتين سوينغ (فراكتل 2) بآخر 24 ساعة، الفرق بيناتهم أقل من 0.15 ATR
    lo_k = max(2, s - 96)
    for side, P, ext in ((-1, H, np.max), (1, L, np.min)):
        piv = [k for k in range(lo_k, s - 2)
               if (P[k] >= P[k - 2:k + 3].max() if side == -1 else P[k] <= P[k - 2:k + 3].min())]
        found = None
        for b in range(len(piv) - 1, 0, -1):
            for c in range(b - 1, -1, -1):
                k1, k2 = piv[c], piv[b]
                if k2 - k1 < 4 or abs(P[k1] - P[k2]) > 0.15 * a:
                    continue
                lv = ext([P[k1], P[k2]])
                between = P[k1 + 1:k2]
                after = P[k2 + 1:s]
                # ما لازم شي بين القمتين ولا بعدهن يكون كسر المستوى
                if side == -1 and (between.max(initial=-np.inf) > lv or after.max(initial=-np.inf) > lv):
                    continue
                if side == 1 and (between.min(initial=np.inf) < lv or after.min(initial=np.inf) < lv):
                    continue
                found = lv
                break
            if found is not None:
                break
        if found is not None:
            out.append(("قمم متساوية" if side == -1 else "قيعان متساوية", float(found), side))
    # 4) آخر قمة/قاع سوينغ واضح (فراكتل 5) بآخر 24 ساعة، لسا ما انضرب
    for side, P in ((-1, H), (1, L)):
        for k in range(s - 6, max(5, s - 96) - 1, -1):
            seg = P[k - 5:k + 6]
            if (side == -1 and P[k] >= seg.max()) or (side == 1 and P[k] <= seg.min()):
                after = P[k + 1:s]
                if (side == -1 and after.max() <= P[k]) or (side == 1 and after.min() >= P[k]):
                    out.append(("قمة سوينغ" if side == -1 else "قاع سوينغ", float(P[k]), side))
                break
    return out


def swp_eval(X, j, t_d1=0):
    """هل الشمعة j (مسكّرة) هي تأكيد صفقة سحب سيولة؟ بترجع dict أو None."""
    H, L, C, O, A = X["H"], X["L"], X["C"], X["O"], X["A"]
    if j < 200:
        return None
    a = A[j - 1]
    if not a > 0 or H[j] - L[j] > 3 * a:
        return None
    for d in (1, -1):
        # شمعة التأكيد: باتجاهنا وجسمها محترم
        if (C[j] - O[j]) * d < 0.3 * a:
            continue
        for s in range(j, max(j - SWP_CONF, 0) - 1, -1):
            if H[s] - L[s] > 3 * a:
                continue
            ext = L[s] if d == 1 else H[s]
            # ذيل السحب لازم يكون أبعد نقطة من السحب لهلأ
            if (d == 1 and L[s:j + 1].min() < ext) or (d == -1 and H[s:j + 1].max() > ext):
                continue
            # CISD: آخر سلسلة شموع عكسنا (هابطة للشراء) لحد شمعة السحب، والمستوى = افتتاح أول شمعة فيها.
            # التأكيد = أول إغلاق ورا هالمستوى. (كان كسر قمة آخر 3 شمعات، وطلع خسران بـ /sweepbt 11-12-2026)
            k = s
            while k > s - 8 and (C[k] - O[k]) * d >= 0:
                k -= 1                                   # آخر شمعة عكسنا عند السحب أو قبله
            if (C[k] - O[k]) * d >= 0:
                continue
            k0 = k
            while k0 - 1 > s - 20 and (C[k0 - 1] - O[k0 - 1]) * d < 0:
                k0 -= 1                                  # بداية السلسلة
            choch = O[k0]
            if (C[j] - choch) * d <= 0 or any((C[q] - choch) * d > 0 for q in range(k + 1, j)):
                continue
            cache = X.setdefault("_lv", {})
            if s not in cache:
                cache[s] = swp_levels(X, s)
            hit = None
            for name, lv, side in cache[s]:
                if side != d:
                    continue
                depth = (lv - ext) * d                   # قديش طلع برا المستوى
                if 0.05 * a <= depth <= 1.5 * a and (C[s] - lv) * d > 0:
                    if hit is None or depth < hit[2]:
                        hit = (name, lv, depth)
            if not hit:
                continue
            sl = ext - d * 0.2 * a
            risk = max(abs(C[j] - sl), 0.5 * a, 2.0)
            if risk > 2.5 * a:
                continue
            e = C[j]
            return {"dir": d, "entry": e, "sl": e - d * risk, "tp1": e + d * risk, "tp": e + d * 2 * risk,
                    "risk": risk, "name": hit[0], "lv": hit[1], "ext": ext, "choch": choch, "s": s, "i": j,
                    "bar": X["idx"][j], "with_": 1 if d == t_d1 else (0 if t_d1 == 0 else -1)}
    return None


def swp_text(s):
    buy = s["dir"] == 1
    tr = {1: "✅ مع الترند اليومي.", 0: "⚪ الترند اليومي محايد.",
          -1: "⚠️ ضد الترند اليومي: لوت صغير أو لا تدخل."}[s["with_"]]
    return (f"💧 سحب سيولة — {'شراء ↑' if buy else 'بيع ↓'}\n"
            f"السعر سحب {s['name']} ({s['lv']:.2f}) لـ{s['ext']:.2f} ورجع سكّر {'فوقها' if buy else 'تحتها'}،\n"
            f"وبعدين CISD: سكّر {'فوق' if buy else 'تحت'} افتتاح آخر سلسلة {'هابطة' if buy else 'صاعدة'} ({s['choch']:.2f}) على M15.\n\n"
            f"📥 دخول {'شراء' if buy else 'بيع'}: {s['entry']:.2f}\n"
            f"🛑 وقف: {s['sl']:.2f} (مخاطرة {s['risk']:.2f}$)\n"
            f"🎯 هدف 1: {s['tp1']:.2f} | هدف 2: {s['tp']:.2f}\n"
            f"⏰ إذا ما ضرب شي خلال 4 ساعات سكّرها.\n"
            f"{tr}")


def swp_check(m15, t_d1=0):
    if not swp["on"] or m15 is None or len(m15) < 260:
        return
    now = pd.Timestamp.now(tz="UTC")
    w = m15.iloc[-400:-1]                                # آخر شمعة لسا ما سكّرت
    X = swp_arrays(w)
    s = swp_eval(X, len(w) - 1, t_d1)
    if not s:
        return
    tb = pd.Timestamp(s["bar"])
    tb = tb.tz_convert("UTC") if tb.tzinfo else tb.tz_localize("UTC")
    if tb < now - pd.Timedelta(minutes=35):
        return                                           # إشارة قديمة (بعد إعادة تشغيل)
    key = (str(X["day"][s["s"]]), s["name"], s["dir"])
    if key in swp["sent"]:
        return                                           # مرة وحدة لكل مستوى باليوم
    swp["sent"].add(key)
    if len(swp["sent"]) > 60:
        swp["sent"] = set(sorted(swp["sent"])[-20:])
    if swp["trend_only"] and s["with_"] == -1:
        return
    nb = news_block()
    send(swp_text(s) + (f"\n📰 انتبه: خبر قوي قريب ({nb['title']})." if nb else "")
         + "\n(إشارة سحب سيولة — القرار إلك)")


def run_swp_bt(cid):
    """اختبار سحب السيولة على آخر ~60 يوم M15 بعد السبريد.
    القاعدة: منخليه بس إذا ≥20 صفقة وربحان بالنصّين، وإلا بينطفي."""
    try:
        reply(cid, "⏳ اختبار سحب السيولة 💧 على آخر ~60 يوم M15...")
        raw = get_raw("15m", "60d")
        if raw.index.tz is None:
            raw.index = raw.index.tz_localize("UTC")
        d1 = get_raw("1d", "2y")
        d1_dates = [x.date() for x in d1.index]
        X = swp_arrays(raw)
        idx = _utc_idx(raw)
        td_cache = {}
        cats = ("all", "with", "neu", "against")
        res = {c: [] for c in cats}
        by_lv = {}
        seen = set()
        busy = -1
        for j in range(200, len(raw) - 2):
            if j <= busy or idx[j].weekday() >= 5:
                continue
            day = idx[j].date()
            if day not in td_cache:
                sub = d1[[x < day for x in d1_dates]]
                td_cache[day] = trend(sub) if len(sub) >= 60 else 0
            s = swp_eval(X, j, td_cache[day])
            if not s:
                continue
            key = (str(X["day"][s["s"]]), s["name"], s["dir"])
            if key in seen:
                continue
            seen.add(key)
            R, k = sim_r(raw, j + 1, s["dir"], s["entry"], s["sl"], s["tp1"], s["tp"], SWP_MAXBARS)
            busy = k
            r = R - SPREAD / s["risk"]
            res["all"].append(r)
            res[{1: "with", 0: "neu", -1: "against"}[s["with_"]]].append(r)
            by_lv.setdefault(s["name"], []).append(r)
        ndays = max((raw.index[-1] - raw.index[0]).days, 1)

        def ok(r):
            h = len(r) // 2
            return len(r) >= 20 and stats(r[:h])["avg"] > 0 and stats(r[h:])["avg"] > 0

        L = [f"📊 سحب السيولة 💧 + CISD (بعد سبريد {SPREAD}$، أقصى مدة 4 ساعات)",
             f"بعد الهدف 1: {'📈 وقف متحرك' if trail['on'] else '⚪ وقف ثابت عند الدخول'}", ""]
        for key, t_ in (("all", "الكل"), ("with", "✅ مع الترند"), ("neu", "⚪ ترند محايد"),
                        ("against", "⚠️ ضد الترند")):
            r = res[key]
            h = len(r) // 2
            L.append(f"{'✅' if ok(r) else '❌'} {t_}: {line(r)} | ~{len(r) / ndays * 7:.1f}/أسبوع")
            if h:
                L.append(f"   نص1 {stats(r[:h])['avg']:+.2f}R | نص2 {stats(r[h:])['avg']:+.2f}R")
        L += ["", "حسب المستوى:"] + [f"   {n_}: {line(r)}" for n_, r in by_lv.items()]
        wt = res["with"] + res["neu"]
        if ok(res["all"]):
            swp.update(on=True, trend_only=False)
            L.append("\n🟢 ناجح ← سحب السيولة شغال بكل الاتجاهات.")
        elif ok(wt):
            swp.update(on=True, trend_only=True)
            L.append("\n🟡 ناجح بس مش ضد الترند ← بيوصلك بس اللي مع الترند. لتثبيتها: SWP_TREND_ONLY=1 على Render.")
        else:
            swp["on"] = False
            L.append("\n🔴 ما نجح (أقل من 20 صفقة أو خسران بنص) ← انطفى حسب الاتفاق. لتثبيت الإطفاء: SWP_ON=0 على Render.")
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


# ---------------- التحليل الكامل ----------------
def evaluate(d1, h1, h4, m15, price, hour, mom=None,
             orb=("pre", "قبل الافتتاح أو لا بيانات"), today=None, ts=None, mom_lim=None):
    orb_state, orb_txt = orb
    mom = mom or {"15": 0.0, "1h": 0.0, "2h": 0.0}
    t_d1, t_h4 = trend(d1), trend(h4)
    cyc = cycle(d1, today)
    c4, c1 = cycle_tf(h4, "H4"), cycle_tf(h1, "H1")
    st = session_time(ts)
    tline = (f"{cyc['txt']}\n⏳ {c4['txt']}\n⏳ {c1['txt']}\n"
             f"🕐 التوقيت: {st['name']}{' ✅' if st['kind'] == 'kz' else (' ⚠️' if st['kind'] == 'dead' else '')}")
    r = {"price": price, "t_d1": t_d1, "t_h4": t_h4, "cycle": tline, "mom": mom, "sess": st,
         "orb": orb_txt, "dir": None, "score": 0, "notes": [], "missing": [],
         "met": 0, "elite": False, "in_session": SESSION[0] <= hour < SESSION[1]}
    if t_h4 == 0 or t_d1 == -t_h4:
        return r

    d = t_h4
    kind = "صاعد" if d == 1 else "هابط"
    score, notes = 20, [f"اتجاه H4 {nm(d)} (+20)"]
    if t_d1 == d:
        score += 10
        notes.append("D1 يوافق (+10)")

    c = h1["Close"]
    a = float(atr(h1).iloc[-2])
    am = float(atr(m15).iloc[-2]) if m15 is not None else a
    ax = float(adx(h1).iloc[-2])
    if ax >= 20:
        score += 10
        notes.append(f"سوق ذو اتجاه ADX={ax:.0f} (+10)")
    elif ax < 15:
        score -= 15
        notes.append(f"سوق عرضي ADX={ax:.0f} (-15)")

    e21, e50 = ema(c, 21), ema(c, 50)
    ema_ok = bool((e21.iloc[-2] > e50.iloc[-2]) == (d == 1))
    if ema_ok:
        score += 5
        notes.append("ترتيب المتوسطات H1 (+5)")

    in_fib = fib_zone(h4, d, price)
    dist = abs(price - float(e21.iloc[-2]))
    # "سعر ممتد" لازم يكون باتجاه الصفقة (للبيع: السعر تحت EMA21 بكتير). قبل كان abs() فكان يحسب
    # الصعود القوي عكس الترند "اندفاع مع الاتجاه" ويطلع بيع بنص موجة صاعدة (15-10-2026).
    ext = d * (price - float(e21.iloc[-2])) > 2 * a
    lvl = near_level(h1, d, price, a)
    if in_fib or dist <= a:
        score += 10
        notes.append("منطقة تصحيح (فيبو 38-62% أو EMA21) (+10)")
    elif ext:
        score += 10                                  # /optimize + /validate: الاندفاع مع الترند أفاد بكل الفترات
        notes.append("اندفاع قوي مع الاتجاه (سعر ممتد) (+10)")
    if lvl is not None:
        score += 5
        notes.append(f"قرب {'دعم' if d == 1 else 'مقاومة'} {lvl:.2f} (+5)")

    e4, e1 = engulf(h4), engulf(h1)
    em = engulf(m15) if m15 is not None else 0
    p4, p1 = pinbar(h4), pinbar(h1)
    candle_txt = "لا ابتلاع"
    if e4 == d or e1 == d:
        score += 10
        candle_txt = f"ابتلاع {kind} {'H4' if e4 == d else 'H1'}"
        notes.append(f"{candle_txt} (+10)")
    elif p4 == d or p1 == d:
        score += 7
        candle_txt = f"شمعة رفض (Pin Bar) {kind}"
        notes.append(f"{candle_txt} (+7)")
    elif em == d:
        score += 5
        candle_txt = f"ابتلاع {kind} M15"
        notes.append(f"{candle_txt} (+5)")

    sw, sw_ext = sweep(h1, d, 20, 2)
    if not sw and m15 is not None:
        sw, sw_ext = sweep(m15, d, 24, 4)
    if sw:
        score += 10
        notes.append(f"{'كسر قاع وهمي' if d == 1 else 'كسر قمة وهمي'} (+10)")

    bq = bos_quality(h1, d)
    if bq:
        notes.append(("كسر هيكل قوي بعد سحب سيولة (قاع محمي)" if d == 1 else "كسر هيكل قوي بعد سحب سيولة (قمة محمية)")
                     if bq["state"] == "strong" else
                     ("كسر هيكل ضعيف بدون سحب سيولة (قاع غير محمي)" if d == 1 else "كسر هيكل ضعيف بدون سحب سيولة (قمة غير محمية)"))
    fv = (fvg(m15, d, price, am) if m15 is not None else None) or fvg(h1, d, price, a)
    if fv:
        score += 5
        notes.append(f"FVG {fv} (+5)")
    ob = order_block(h1, d, price, a) or (order_block(m15, d, price, am) if m15 is not None else False)
    if ob:
        score += 5
        notes.append("بلوك أوامر OB (+5)")
    if orb_state == d:
        score += 5
        notes.append("اختراق نطاق لندن باتجاه الصفقة (+5)")
    # ---- التحليل الزمني ----
    if cyc["support"] == d:
        score += 10
        notes.append("نافذة دورة زمنية يومية تدعم (+10)")
    elif cyc["support"] == -d:
        score -= 5
        notes.append("الدورة اليومية عكس الصفقة (-5)")
    if c4["support"] == d:
        score += 5
        notes.append("دورة H4 تدعم (+5)")
    if c1["support"] == d:
        score += 5
        notes.append("دورة H1 تدعم (+5)")
    if st["kind"] == "kz":
        score += TIME_W["kz"]
        notes.append(f"توقيت قوي: {st['name']} (+{TIME_W['kz']})")
    elif st["kind"] == "dead":
        score += TIME_W["dead"]
        notes.append(f"وقت ميت: {st['name']} ({TIME_W['dead']})")
    tcyc = cyc["support"] == d or c4["support"] == d or c1["support"] == d

    lv = daily_levels(d1)
    dc = daily_conf(lv, d, price, a)
    if dc["zone"]:
        score += 5
        notes.append(f"{'منطقة خصم (تحت 50% امبارح)' if d == 1 else 'منطقة غلاء (فوق 50% امبارح)'} (+5)")
    if dc["near"]:
        score += 5
        notes.append(f"قرب {dc['near']} (+5)")
    if dc["block"]:
        score -= 20
        notes.append(f"{'شراء تحت قمة امبارح' if d == 1 else 'بيع فوق قاع امبارح'} مباشرة (-20)")

    missing = []
    if t_d1 != d:
        missing.append("D1 لا يوافق الاتجاه")
    if ax < 20:
        missing.append("الاتجاه ضعيف أو السوق عرضي")
    if not (e4 == d or e1 == d or p4 == d or p1 == d or sw):
        missing.append("لا ابتلاع/رفض/كسر وهمي")
    if not (in_fib or lvl is not None or dist <= a or fv or ob):
        missing.append("السعر ليس عند منطقة دخول")

    sl_dist = 1.5 * a
    if sw and sw_ext is not None:
        sl_dist = min(max(abs(price - (sw_ext - d * 0.3 * a)), 1.0 * a), 2.5 * a)
    elif lvl is not None:
        sl_dist = min(max(abs(price - (lvl - d * 0.4 * a)), 1.0 * a), 2.2 * a)
    # فلتر الزخم المعاكس: إذا السعر ماشي بقوة عكس الصفقة بآخر 1-2 ساعة، ما منطلع توصية
    # إلا إذا في تأكيد انعكاس فعلي (ابتلاع M15 باتجاهنا، أو كسر وهمي وآخر 15د صارت معنا).
    if any(mom.values()):
        mv = mom
    else:                                            # الباك تست ما بيبعت زخم: منحسبه من H1
        mv = {"15": 0.0, "1h": price - float(h1["Open"].iloc[-2]),
              "2h": price - float(h1["Open"].iloc[-3])}
    against2, against1 = -d * mv["2h"], -d * mv["1h"]
    ml = MOM_LIM if mom_lim is None else mom_lim       # لأسواق تانية (/fxbt) الحد بيتناسب مع السعر
    lim2, lim1 = max(ml, 1.5 * a), max(0.6 * ml, 1.0 * a)
    # تأكيد الانعكاس لازم يكون شمعة مسكّرة، مش حركة لحظية: آخر شمعة M15 مسكّرة باتجاهنا
    # بجسم معقول (≥30% من ATR M15) + الساعة الأخيرة صارت معنا + كسر وهمي. أو ابتلاع M15.
    cf = m15 if m15 is not None else h1
    cb = d * (float(cf["Close"].iloc[-2]) - float(cf["Open"].iloc[-2]))
    closed_ok = cb >= 0.3 * (am if m15 is not None else a)
    reversal = em == d or (sw and closed_ok and d * mv["1h"] > 0)
    mblock = bool((against2 > lim2 or against1 > lim1) and not reversal)
    if mblock:
        score -= 25
        notes.append(f"زخم قوي عكس الصفقة ({mv["2h"]:+.1f}$ بساعتين) بدون تأكيد انعكاس (-25)")
    final = max(0, min(100, score))
    fl = {"D1 يوافق": t_d1 == d, "ADX>=20": ax >= 20, "فيبو 38-62": bool(in_fib),
          "قرب EMA21": dist <= a, "سعر ممتد": ext, "دعم/مقاومة": lvl is not None,
          "ابتلاع H1/H4": (e4 == d or e1 == d), "Pin Bar": (p4 == d or p1 == d),
          "كسر وهمي": bool(sw), "FVG": bool(fv), "OB": bool(ob), "دورة زمنية": cyc["support"] == d,
          "منطقة 50% يومي": dc["zone"], "قرب مستوى يومي": bool(dc["near"]),
          "عكس مستوى يومي": dc["block"], "زخم معاكس": mblock,
          "دورة H4": c4["support"] == d, "دورة H1": c1["support"] == d,
          "كيل زون": st["kind"] == "kz", "وقت ميت": st["kind"] == "dead",
          "BOS محمي": bool(bq and bq["state"] == "strong"), "BOS ضعيف": bool(bq and bq["state"] == "weak")}
    # القاعدة القوية (ثبتت بـ /validate على سنة ما استُخدمت بالاختيار): 2 أو أكثر من 3 عناصر
    core = ("D1 يوافق", "ابتلاع H1/H4", "سعر ممتد")
    got = [k for k in core if fl[k]]
    elite_raw = bool(len(got) >= 2 and not dc["block"] and not mblock)
    tblock = bool(timef["on"] and st["kind"] == "dead")     # فلتر الوقت الميت (اختياري /timef_on)
    bblock = bool(bosf["on"] and bq and bq["state"] == "weak")   # فلتر الكسر الضعيف (اختياري /bosf_on)
    elite = elite_raw and not tblock and not bblock
    trig = []
    if em == d:
        trig.append("ابتلاع M15")
    if p1 == d:
        trig.append("Pin Bar H1")
    if sw:
        trig.append("كسر وهمي")
    zone = []
    if ob:
        zone.append("OB")
    if fv:
        zone.append("FVG")
    if lvl is not None:
        zone.append("دعم" if d == 1 else "مقاومة")
    if dist <= a:
        zone.append("EMA21")
    if in_fib:
        zone.append("فيبو")
    # السريعة القديمة: D1 + أي إشارة + أي منطقة → خسرت 3 من 3 بأسبوع 14-18/10/2026.
    # الجديدة: كمان لازم سوق فيه اتجاه (ADX≥20) + متوسطات H1 مرتبة معنا + تجمّع 3 عناصر على الأقل
    # (يعني إشارتين عند منطقة، أو إشارة عند منطقتين) بدل عنصر واحد من كل نوع.
    fast_old = bool(not elite and fl["D1 يوافق"] and trig and zone and not dc["block"] and not mblock)
    fast = bool(fast_old and ax >= 20 and ema_ok and len(trig) + len(zone) >= 3 and not tblock and not bblock)
    r.update(dir=d, score=final, notes=notes, missing=missing, met=4 - len(missing), flags=fl,
             elite=elite, elite_raw=elite_raw, tcyc=tcyc, fast=fast, fast_old=fast_old, fast_txt=f"{' + '.join(trig)} عند {' / '.join(zone)}" if fast else "",
             elite_txt=" + ".join(got),
             need=([f"يلزم 2 من 3 (D1 يوافق، ابتلاع H1/H4، اندفاع مع الاتجاه)، متوفر: {' + '.join(got) or 'ولا واحد'}"]
                   if len(got) < 2 else []) +
                  (["السعر لاصق بمستوى امبارح المعاكس"] if dc["block"] else []) +
                  ([f"وقت ميت ({st['name']}) وفلتر الوقت شغال"] if tblock and elite_raw else []) +
                  (["كسر الهيكل ضعيف (بدون سحب سيولة) وفلتر الهيكل شغال"] if bblock and elite_raw else []) +
                  (["زخم قوي عكس الصفقة، ناطرين تأكيد انعكاس"] if mblock else []),
             levels=lv, dconf=dc, bos=bq,
             sweep=sw, fvg=fv, ob=ob, candle=candle_txt,
             entry=price, sl=price - d * sl_dist, sl0=price - d * sl_dist,
             tp=price + d * 2 * sl_dist, tp1=price + d * sl_dist, rr=2.0)
    return r


def analyze():
    raw15 = get_raw("15m", "5d")
    refresh_offset(float(raw15["Close"].iloc[-1]))
    d1 = get("1d", "2y", 3600)
    h1 = get("1h", "60d")
    h4 = h1.resample("4h").agg(OHLC).dropna()
    m15 = shift(raw15)
    price = float(m15["Close"].iloc[-1])
    if used["sym"].startswith("XAU/USD"):
        # بين تحديثات Twelve Data (كل ~3 دقائق) منحدّث آخر سعر من مصدر السبوت المجاني
        sp = spot_price()
        if sp and abs(sp - price) < 10:
            price = sp + offset["manual"]
            m15 = m15.copy()
            i = m15.index[-1]
            m15.loc[i, "Close"] = price
            m15.loc[i, "High"] = max(float(m15.loc[i, "High"]), price)
            m15.loc[i, "Low"] = min(float(m15.loc[i, "Low"]), price)
    mc = m15["Close"]
    mom = {"15": price - float(mc.iloc[-2]), "1h": price - float(mc.iloc[-5]),
           "2h": price - float(mc.iloc[-9])}
    hour = datetime.now(timezone.utc).hour
    snap["m15"], snap["h1"] = m15, h1
    snap["t_hi"] = [trend(d1), trend(h4)]
    snap["d1"], snap["h4"] = d1, h4
    r = evaluate(d1, h1, h4, m15, price, hour, mom, london_orb(m15))
    if not fast_mode["on"]:
        r["fast"] = False
    if not strong_mode["on"] and r["elite"]:             # هون بس (الحي): الاختبارات بتستعمل evaluate() مباشرة
        r["elite"], r["strong_off"] = False, True
        r["need"] = ["التوصيات القوية 🚨 مطفية (فشلت على 2020-2024)"]
    if r["dir"] is None and rng_mode["on"]:
        rg = range_eval(h1, m15, price, lo_=False, d1dir=r["t_d1"])
        if not rg and loose["on"]:
            rg = range_eval(h1, m15, price, lo_=True, d1dir=r["t_d1"])
            if rg:
                rg["light"] = True
        if rg:
            r.update(rg, score=0, met=0, notes=rg["notes"], missing=[], elite=False, fast=False,
                     sweep=False, ob=False, fvg=None, levels=daily_levels(d1))
    return r


# ---------------- وضع تداول النطاق (لما H4 محايد) ----------------
MOM_LIM = float(os.getenv("MOM_LIM", "20"))     # $: أقصى حركة معاكسة بساعتين قبل منع التوصية
rng_mode = {"on": os.getenv("RANGE_ON", "0") == "1"}   # مطفي (15-11): خسران بالباك تست (9 صفقات -0.42R، نص2 -1.03R)
loose = {"on": os.getenv("LOOSE_ON", "0") == "1"}   # توصيات خفيفة 🟡 — مطفية: خسرانة بالباك تست (13-10)
strong_mode = {"on": os.getenv("STRONG_ON", "0") == "1"}   # القوية 🚨 مطفية 31-12-2026: /strongold (2020-2024) 925 صفقة، -0.06R، نص1 -0.12R
fast_mode = {"on": os.getenv("FAST_ON", "0") == "1"}  # السريعة ⚡ مطفية: خسرانة بباك تست 360 يوم (قديمة PF 0.90، جديدة PF 0.85) 18-10


def range_eval(h1, m15, price, lo_=None, d1dir=None):
    """شراء قرب أرضية نطاق آخر 24 ساعة وبيع قرب سقفه، بعد ابتلاع أو رفض على M15.
    الوقف ورا طرف النطاق، الهدف 1 نص النطاق، الهدف 2 الطرف الثاني.
    lo_=True: شروط أخف (ADX<30، نطاق 1.5-10 ATR، منطقة الطرف 35%، عائد 1.2R)."""
    L = loose["on"] if lo_ is None else lo_
    if len(h1) < 60 or len(m15) < 40:
        return None
    seg = h1.iloc[-25:-1]
    top, bot = float(seg["High"].max()), float(seg["Low"].min())
    a = float(atr(h1).iloc[-2])
    width = top - bot
    wmin, wmax, adx_max, edge, rr_min = (1.5, 10, 30, 0.35, 1.2) if L else (2, 8, 25, 0.3, 1.5)
    if not a > 0 or width < wmin * a or width > wmax * a or float(adx(h1).iloc[-2]) >= adx_max:
        return None
    e, p = engulf(m15), pinbar(m15)
    pos = (price - bot) / width
    if pos <= edge and (e == 1 or p == 1):
        d = 1
    elif pos >= 1 - edge and (e == -1 or p == -1):
        d = -1
    else:
        return None
    if d1dir and d == -d1dir:                 # لا نطاق ضد اتجاه D1
        return None
    sl = (bot - 0.25 * a) if d == 1 else (top + 0.25 * a)
    min_sd = max(1.0 * float(atr(m15).iloc[-2]), 5.0)   # وقف مو أقرب من 1×ATR M15 ولا من 5$
    if abs(price - sl) < min_sd:
        sl = price - d * min_sd
    risk = abs(price - sl)
    mid = (top + bot) / 2
    tp = (top - 0.1 * width) if d == 1 else (bot + 0.1 * width)
    if (tp - price) * d < rr_min * risk:
        return None
    trig = ("ابتلاع" if e == d else "رفض Pin Bar") + " M15"
    return {"dir": d, "range": True, "entry": price, "sl": sl, "sl0": sl, "tp1": mid, "tp": tp,
            "rr": round(abs(tp - price) / risk, 1), "candle": trig,
            "rng_txt": f"{trig} عند {'أرضية' if d == 1 else 'سقف'} النطاق {bot:.1f}-{top:.1f}",
            "notes": [f"نطاق آخر 24 ساعة: {bot:.2f} - {top:.2f}", f"إشارة: {trig}"]}


# ---------------- تحسين مع تقسيم تدريب/اختبار ----------------
def take(cands, pred, cool=6):
    out, last = [], {1: -99, -1: -99}
    for c in cands:
        if not pred(c):
            continue
        if c["i"] - last[c["d"]] < cool:
            continue
        last[c["d"]] = c["i"]
        out.append(c["R"])
    return out


def line(R):
    if not R:
        return "لا صفقات"
    st = stats(R)
    pf = "∞" if st["pf"] == float("inf") else f"{st['pf']:.2f}"
    return f"{st['n']} صفقة | نجاح {st['win']:.0f}% | متوسط {st['avg']:+.2f}R | PF {pf}"


def run_optimize(cid, days):
    try:
        reply(cid, f"⏳ بدأ اختبار العناصر ({days} يوم، تدريب/اختبار). ممكن ياخد 15-30 دقيقة، لا تعيد الأمر.")
        raw = get_raw("1h", "730d")
        idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
        n = len(raw)
        start = max(300, n - int(days * 23))
        cands = []
        for i in range(start, n - 2, 2):
            if not (SESSION[0] <= idx[i].hour < SESSION[1]):
                continue
            try:
                w = raw.iloc[max(0, i - 1500):i + 1].copy()
                o = float(w["Open"].iloc[-1])
                for k in ("Open", "High", "Low", "Close"):
                    w.iloc[-1, w.columns.get_loc(k)] = o
                h4 = w.resample("4h").agg(OHLC).dropna()
                d1 = w.resample("1D").agg(OHLC).dropna()
                if len(d1) < 60 or len(h4) < 60:
                    continue
                r = evaluate(d1, w, h4, None, o, idx[i].hour, today=idx[i].date(), ts=idx[i])
                if not r["dir"]:
                    continue
                cands.append({"i": i, "d": r["dir"], "score": r["score"], "f": r["flags"],
                              "R": simulate(raw, i, r["dir"], r["entry"], r["sl"], r["tp1"], r["tp"])})
            except Exception:
                pass
        if len(cands) < 60:
            reply(cid, f"عدد الإشارات قليل ({len(cands)}) لا يكفي للاختبار.")
            return
        mid = cands[len(cands) // 2]["i"]
        tr = [c for c in cands if c["i"] < mid]
        te = [c for c in cands if c["i"] >= mid]
        L = [f"🔬 اختبار العناصر | {len(cands)} إشارة: تدريب {len(tr)} / اختبار {len(te)}",
             "الأرقام = متوسط R للصفقات اللي فيها العنصر ناقص اللي ما فيها (الأكبر = أفضل).", ""]
        good = []
        for name in cands[0]["f"]:
            row, ok = [], True
            for part in (tr, te):
                a = [c["R"] for c in part if c["f"][name]]
                b = [c["R"] for c in part if not c["f"][name]]
                if len(a) < 15 or len(b) < 15:
                    row.append("قليل")
                    ok = False
                else:
                    dlt = sum(a) / len(a) - sum(b) / len(b)
                    row.append(f"{dlt:+.2f}")
                    ok = ok and dlt > 0
            neg = name in ("سعر ممتد", "عكس مستوى يومي", "زخم معاكس", "وقت ميت", "BOS ضعيف")
            tag = "✅" if ok else ("⚠️" if neg else "▫️")
            if ok and not neg:
                good.append(name)
            L.append(f"{tag} {name}: تدريب {row[0]} | اختبار {row[1]}")
        L += ["", "✅ = مفيد بالنصفين (احتمال حقيقي). ▫️ = غير ثابت (غالباً ضجيج).", ""]
        base = lambda c: True
        L.append("الأساس (كل الإشارات)، نصف الاختبار: " + line(take(te, base)))
        L.append("الاستراتيجية الحالية (سكور≥70 + شروط)، نصف الاختبار: " + line(take(te, lambda c: c["score"] >= 70)))
        for k in (2, 3):
            if len(good) >= k:
                rule = lambda c, k=k: sum(1 for g in good if c["f"][g]) >= k
                L.append(f"قاعدة: {k}+ من العناصر المفيدة | تدريب: {line(take(tr, rule))}")
                L.append(f"                            | اختبار: {line(take(te, rule))}")
        L += ["", "العناصر المفيدة: " + ("، ".join(good) if good else "لا يوجد عنصر ثابت"),
              "⚠️ العبرة بنصف الاختبار فقط (لم يُستخدم بالاختيار). إذا ما تحسّن فيه، فلا في ميزة حقيقية."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل: {e}")
    finally:
        bt["running"] = False


def run_validate(cid):
    """اختبار نظيف: قواعد ثابتة مسبقاً على السنة السابقة (لم تُستخدم بأي اختيار)"""
    try:
        reply(cid, "⏳ بدأ التحقق على السنة السابقة (فترة جديدة تماماً). ممكن ياخد 15-30 دقيقة، لا تعيد الأمر.")
        raw = get_raw("1h", "730d")
        idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
        n = len(raw)
        end = n - int(365 * 23)
        start = max(300, n - int(715 * 23))
        if end - start < 1000:
            reply(cid, "البيانات المتاحة لا تكفي لفترة سابقة.")
            return
        cands = []
        for i in range(start, end, 2):
            if not (SESSION[0] <= idx[i].hour < SESSION[1]):
                continue
            try:
                w = raw.iloc[max(0, i - 1500):i + 1].copy()
                o = float(w["Open"].iloc[-1])
                for k in ("Open", "High", "Low", "Close"):
                    w.iloc[-1, w.columns.get_loc(k)] = o
                h4 = w.resample("4h").agg(OHLC).dropna()
                d1 = w.resample("1D").agg(OHLC).dropna()
                if len(d1) < 60 or len(h4) < 60:
                    continue
                r = evaluate(d1, w, h4, None, o, idx[i].hour, today=idx[i].date(), ts=idx[i])
                if not r["dir"]:
                    continue
                cands.append({"i": i, "d": r["dir"], "score": r["score"], "f": r["flags"],
                              "miss": bool(r["missing"]),
                              "R": simulate(raw, i, r["dir"], r["entry"], r["sl"], r["tp1"], r["tp"])})
            except Exception:
                pass
        days = (end - start) / 23
        wk = max(days / 7, 1)
        rules = [
            ("كل الإشارات (اتجاه H4 فقط)", lambda c: True),
            ("الاستراتيجية الحالية (سكور≥70 + شروط)", lambda c: c["score"] >= 70 and not c["miss"]),
            ("قاعدة جديدة: D1 يوافق + ابتلاع H1/H4", lambda c: c["f"]["D1 يوافق"] and c["f"]["ابتلاع H1/H4"]),
            ("ابتلاع H1/H4 فقط", lambda c: c["f"]["ابتلاع H1/H4"]),
            ("D1 يوافق فقط", lambda c: c["f"]["D1 يوافق"]),
            ("مرشّح جديد: 2+ من (D1 يوافق، ابتلاع H1/H4، سعر ممتد)",
             lambda c: sum(1 for g in ("D1 يوافق", "ابتلاع H1/H4", "سعر ممتد") if c["f"][g]) >= 2),
            ("مرشّح جديد: سعر ممتد + D1 يوافق", lambda c: c["f"]["سعر ممتد"] and c["f"]["D1 يوافق"]),
        ]
        L = [f"✅ تحقق على فترة جديدة ({days:.0f} يوم، {len(cands)} إشارة)", ""]
        for name, fn in rules:
            R = take(cands, fn)
            L.append(name)
            if R:
                st = stats(R)
                L.append(f"   {line(R)} | هبوط {st['dd']:.1f}R | ~{len(R) / wk:.1f} صفقة/أسبوع")
                for dd_, lbl in ((1, "شراء"), (-1, "بيع")):
                    Rd = take(cands, lambda c, fn=fn, dd_=dd_: c["d"] == dd_ and fn(c))
                    L.append(f"   ↳ {lbl}: {line(Rd)}")
            else:
                L.append("   لا صفقات")
        L += ["", "إذا القاعدة الجديدة موجبة وPF فوق 1.3 هنا كمان (فترة ما استخدمناها بأي اختيار)، فاحتمال الأفضلية حقيقي أكثر.",
              "إذا ضاعت، فالسابقة كانت صدفة ولا نعتمد عليها."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل: {e}")
    finally:
        bt["running"] = False


# ---------------- الذكاء الاصطناعي (Claude) ----------------
def call_claude(prompt, max_tokens=700, search=True):
    if not ANTHROPIC_KEY:
        return None
    hdr = {"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
           "content-type": "application/json"}
    use_search = search
    for attempt in range(3):
        body = {"model": AI_MODEL, "max_tokens": max_tokens + (1500 if use_search else 0),
                "messages": [{"role": "user", "content": prompt}]}
        if use_search:
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}]
        try:
            resp = requests.post("https://api.anthropic.com/v1/messages",
                                 headers=hdr, json=body, timeout=120)
        except Exception as e:
            ai_err["msg"] = f"{type(e).__name__}: {str(e)[:200]}"
            print(f"[ai] error: {ai_err['msg']}", flush=True)
            return None
        if resp.status_code != 200:
            ai_err["msg"] = f"{resp.status_code}: {resp.text[:250]}"
            print(f"[ai] {ai_err['msg']}", flush=True)
            if use_search:
                use_search = False          # أعد المحاولة بدون بحث الويب
                continue
            return None
        j = resp.json()
        txt = "".join(b.get("text", "") for b in j.get("content", [])
                      if b.get("type") == "text").strip()
        if txt:
            return txt.replace("**", "").replace("##", "").replace("# ", "")
        ai_err["msg"] = f"رد فارغ (stop_reason={j.get('stop_reason')})"
        print(f"[ai] {ai_err['msg']}", flush=True)
        use_search = False                  # جرب بدون بحث
    return None


def brief(r):
    m = r["mom"]
    t = (f"الوقت UTC: {datetime.now(timezone.utc):%Y-%m-%d %H:%M}\n"
         f"سعر الذهب: {r['price']:.2f}\nD1: {nm(r['t_d1'])} | H4: {nm(r['t_h4'])}\n"
         f"زخم 15د/1س/2س: {m['15']:+.1f}/{m['1h']:+.1f}/{m['2h']:+.1f}$\n")
    if r["dir"]:
        side = "شراء" if r["dir"] == 1 else "بيع"
        t += (f"الإشارة: {side} | سكور {r['score']}/100 | شروط ناقصة: {', '.join(r['missing']) or 'لا'}\n"
              f"دخول {r['entry']:.2f} | وقف {r['sl']:.2f} | هدف1 {r['tp1']:.2f} | هدف2 {r['tp']:.2f}\n"
              f"التفاصيل: {'; '.join(r['notes'])}\n")
    return t + r["cycle"]


def ai_review(r):
    prompt = ("أنت مدير مخاطر خبير في الذهب XAUUSD. راجع هذه الإشارة الآلية.\n\n" + brief(r) +
              "\n\nابحث بسرعة عن أخبار الذهب اليوم وأي حدث أمريكي عالي التأثير (CPI, NFP, FOMC, خطابات الفيدرالي) "
              "خلال الساعات الست القادمة وأي حدث جيوسياسي كبير. ارفض الإشارة إذا كان هناك خبر وشيك أو سياق "
              "كلي يعاكسها بوضوح. أجب فقط بـ JSON بدون أي نص آخر:\n"
              '{"verdict":"approve" أو "reject","confidence":0-100,"reason":"سبب عربي في جملتين كحد أقصى (أقل من 300 حرف)"}')
    txt = call_claude(prompt, 800)
    if not txt:
        return None
    try:
        j = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
        v = str(j.get("verdict", "")).lower()
        return {"verdict": "approve" if v.startswith("approve") else "reject",
                "confidence": int(j.get("confidence", 0)),
                "reason": str(j.get("reason", ""))[:700]}
    except Exception:
        return None


def ai_commentary(r):
    prompt = ("أنت محلل ذهب خبير. هذه قراءة البوت الآلية الآن:\n\n" + brief(r) +
              "\n\nابحث عن أخبار الذهب والأحداث الاقتصادية المهمة اليوم، ثم اكتب قراءة سوق مختصرة بالعربية "
              "(حتى 10 أسطر): الصورة العامة، ما الذي يجب انتظاره، مستويات الشراء/البيع المهمة، وأهم المخاطر. "
              "لا تضمن أرباحاً.")
    return call_claude(prompt, 800) or f"تعذر الاتصال بالذكاء الاصطناعي.\nالسبب: {ai_err['msg'] or 'غير معروف'}"


# ---------------- اختبار تاريخي ----------------
def trail_level(d, entry, risk, best):
    """مستوى الوقف المتحرك: أفضل سعر ناقص TRAIL_K×R، وما بينزل عن الدخول"""
    lvl = best - d * TRAIL_K * risk
    return max(lvl, entry) if d == 1 else min(lvl, entry)


def sim_trade(raw, i, d, entry, sl, tp1, tp, maxbars, tr=False, info=None, gap=False):
    """بترجع (R، رقم شمعة الخروج). tr=True: وقف متحرك بعد الهدف 1 بدل وقف التعادل الثابت.
    جوا الشمعة الواحدة منفحص الوقف أولاً (الأسوأ)، والوقف الجديد بيشتغل من الشمعة اللي بعدها.
    gap=True: إذا الشمعة فتحت ورا الوقف، الخروج على الافتتاح (بدونها النتيجة متفائلة شوي: ~0.06R على أسعار عشوائية)."""
    n, risk, be, stop = len(raw), abs(entry - sl), False, sl
    best = entry
    end = min(i + maxbars, n)
    for j in range(i, end):
        hi, lo = float(raw["High"].iloc[j]), float(raw["Low"].iloc[j])
        if (lo <= stop) if d == 1 else (hi >= stop):
            if info is not None:
                info.update(hit="stop", be=be)
            if gap and j > i:
                op = float(raw["Open"].iloc[j])
                return ((min(stop, op) if d == 1 else max(stop, op)) - entry) * d / risk, j
            return ((stop - entry) * d / risk if be else -1.0), j
        if (hi >= tp) if d == 1 else (lo <= tp):
            if info is not None:
                info.update(hit="tp", be=be)
            return (tp - entry) * d / risk, j
        if not be and ((hi >= tp1) if d == 1 else (lo <= tp1)):
            be, stop = True, entry
        if be and tr:
            best = max(best, hi) if d == 1 else min(best, lo)
            nl = trail_level(d, entry, risk, best)
            stop = max(stop, nl) if d == 1 else min(stop, nl)
    if info is not None:
        info.update(hit=None, be=be)
    return (float(raw["Close"].iloc[end - 1]) - entry) * d / risk, end - 1


def simulate(raw, i, d, entry, sl, tp1, tp, maxbars=24, tr=False):
    return sim_trade(raw, i, d, entry, sl, tp1, tp, maxbars, tr)[0]


def stats(R):
    n = len(R)
    gp = sum(x for x in R if x > 0)
    gl = -sum(x for x in R if x < 0)
    eq = peak = dd = 0.0
    for x in R:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"n": n, "win": 100 * sum(1 for x in R if x > 0) / n, "avg": sum(R) / n,
            "tot": sum(R), "pf": (gp / gl if gl > 0 else float("inf")), "dd": dd}


def run_backtest(cid, days):
    try:
        reply(cid, f"⏳ بدأ الاختبار التاريخي ({days} يوم). ممكن ياخد عدة دقائق على السيرفر المجاني...")
        raw = get_raw("1h", "730d")
        idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
        n = len(raw)
        start = max(300, n - int(days * 23))
        cands, last_i, errs = [], {1: -99, -1: -99}, 0
        tinfo = []                                       # لكل توصية قوية: (نوع التوقيت، دورة داعمة؟، دورة يومية؟)
        fq = {"old": [], "new": []}                      # السريعة ⚡: الشروط القديمة مقابل الجديدة
        fl_i = {"old": {1: -99, -1: -99}, "new": {1: -99, -1: -99}}
        for i in range(start, n - 2):
            if not (SESSION[0] <= idx[i].hour < SESSION[1]):
                continue
            try:
                w = raw.iloc[max(0, i - 1500):i + 1].copy()
                o = float(w["Open"].iloc[-1])
                for k in ("Open", "High", "Low", "Close"):
                    w.iloc[-1, w.columns.get_loc(k)] = o     # الشمعة الحالية لم تُغلق بعد
                h4 = w.resample("4h").agg(OHLC).dropna()
                d1 = w.resample("1D").agg(OHLC).dropna()
                if len(d1) < 60 or len(h4) < 60:
                    continue
                r = evaluate(d1, w, h4, None, o, idx[i].hour, today=idx[i].date(), ts=idx[i])
                if not r["dir"]:
                    continue
                d = r["dir"]
                for key, ok in (("old", r.get("fast_old")), ("new", r.get("fast"))):
                    if ok and i - fl_i[key][d] >= 6:
                        fl_i[key][d] = i
                        fq[key].append(simulate(raw, i, d, r["entry"], r["sl"], r["tp1"], r["tp"],
                                                tr=trail["on"]))
                if not r["elite_raw"]:                   # بدون فلتر الوقت، لنقارن معه وبدونه تحت
                    continue
                if i - last_i[d] < 6:
                    continue
                last_i[d] = i
                cands.append((r["score"], simulate(raw, i, d, r["entry"], r["sl"], r["tp1"], r["tp"]),
                              simulate(raw, i, d, r["entry"], r["sl"], r["tp1"], r["tp"], tr=True)))
                tinfo.append((r["sess"]["kind"], r["tcyc"], r["flags"]["دورة زمنية"],
                              (r.get("bos") or {}).get("state")))
            except Exception:
                errs += 1
        L = [f"📊 اختبار تاريخي: آخر {days} يوم على H1 (سبوت)",
             "⚠️ تقريبي: بدون مؤشرات M15 (ORB وغيرها)، والوقف/الهدف بالـR (1R = مسافة الوقف).", ""]
        Ra = [x for _, x, _ in cands]
        Rt = [y for _, _, y in cands]
        if Ra:
            a_, t_ = stats(Ra), stats(Rt)
            pfa = "∞" if a_["pf"] == float("inf") else f"{a_['pf']:.2f}"
            L += [f"⭐ كل التوصيات القوية (2 من 3، بدون حد سكور): {a_['n']} صفقة | نجاح {a_['win']:.0f}% | "
                  f"متوسط {a_['avg']:+.2f}R | المجموع {a_['tot']:+.1f}R | PF {pfa} | أقصى هبوط {a_['dd']:.1f}R",
                  f"   مع الوقف المتحرك: المجموع {t_['tot']:+.1f}R | متوسط {t_['avg']:+.2f}R | أقصى هبوط {t_['dd']:.1f}R", ""]
        for th in (60, 70, 80, 90):
            R = [x for sc, x, _ in cands if sc >= th]
            if not R:
                L.append(f"سكور ≥{th}: لا صفقات")
                continue
            st = stats(R)
            pf = "∞" if st["pf"] == float("inf") else f"{st['pf']:.2f}"
            L.append(f"سكور ≥{th}: {st['n']} صفقة | نجاح {st['win']:.0f}% | متوسط {st['avg']:+.2f}R | "
                     f"المجموع {st['tot']:+.1f}R | PF {pf} | أقصى هبوط {st['dd']:.1f}R")
        R0 = [x for sc, x, _ in cands if sc >= MIN_SCORE]
        R1 = [y for sc, _, y in cands if sc >= MIN_SCORE]
        L += ["", f"🔁 مقارنة إدارة الصفقة بعد الهدف 1 (سكور ≥{MIN_SCORE}):"]
        if R0:
            a, b = stats(R0), stats(R1)
            L += [f"⚪ وقف ثابت عند الدخول: المجموع {a['tot']:+.1f}R | متوسط {a['avg']:+.2f}R | أقصى هبوط {a['dd']:.1f}R",
                  f"📈 وقف متحرك ({TRAIL_K:g}R): المجموع {b['tot']:+.1f}R | متوسط {b['avg']:+.2f}R | أقصى هبوط {b['dd']:.1f}R",
                  f"الأفضل بهالفترة: {'📈 المتحرك' if b['tot'] > a['tot'] else '⚪ الثابت'}"
                  f" | المفعّل حالياً: {'📈 المتحرك' if trail['on'] else '⚪ الثابت'} (/trail_on /trail_off)"]
        else:
            L.append("لا صفقات كافية للمقارنة.")
        L += ["", "⏰ التحليل الزمني (على التوصيات القوية، بدون فلتر):"]

        def tl(lbl, R):
            if not R:
                return f"{lbl}: لا صفقات"
            s = stats(R)
            pf = "∞" if s["pf"] == float("inf") else f"{s['pf']:.2f}"
            return f"{lbl}: {s['n']} | نجاح {s['win']:.0f}% | متوسط {s['avg']:+.2f}R | المجموع {s['tot']:+.1f}R | PF {pf}"
        R_ = [x for _, x, _ in cands]
        L += [tl("🟢 بوقت كيل زون/ماكرو", [x for x, t in zip(R_, tinfo) if t[0] == "kz"]),
              tl("⚪ توقيت عادي", [x for x, t in zip(R_, tinfo) if t[0] == "normal"]),
              tl("🔴 وقت ميت", [x for x, t in zip(R_, tinfo) if t[0] == "dead"]),
              tl("🔁 مع دورة زمنية داعمة (D1/H4/H1)", [x for x, t in zip(R_, tinfo) if t[1]]),
              tl("▫️ بدون دورة داعمة", [x for x, t in zip(R_, tinfo) if not t[1]]),
              tl("📅 مع الدورة اليومية بالذات", [x for x, t in zip(R_, tinfo) if t[2]]),
              "", tl(f"🧪 لو فلتر الوقت الميت شغال (/timef_on){' ← مفعّل' if timef['on'] else ''}",
                     [x for x, t in zip(R_, tinfo) if t[0] != "dead"]),
              "القرار: إذا \"الوقت الميت\" متوسطه سالب و\"فلتر الوقت\" أعلى من الكل بفرق واضح وعدد ≥30، شغّل /timef_on."]
        h = len(R_) // 2
        Rf = [x for x, t in zip(R_, tinfo) if t[3] != "weak"]
        hf1 = [x for x, t in zip(R_[:h], tinfo[:h]) if t[3] != "weak"]
        hf2 = [x for x, t in zip(R_[h:], tinfo[h:]) if t[3] != "weak"]
        L += ["", "🧱 جودة كسر الهيكل (على التوصيات القوية، بدون فلتر):",
              tl("✅ كسر قوي (بعد سحب سيولة، قاع/قمة محمية)", [x for x, t in zip(R_, tinfo) if t[3] == "strong"]),
              tl("⚠️ كسر ضعيف (بدون سحب سيولة)", [x for x, t in zip(R_, tinfo) if t[3] == "weak"]),
              tl("▫️ ما في كسر هيكل حديث", [x for x, t in zip(R_, tinfo) if t[3] is None]),
              tl(f"🧪 لو فلتر الكسر الضعيف شغال (/bosf_on){' ← مفعّل' if bosf['on'] else ''}", Rf),
              tl("   النص الأول: الكل", R_[:h]), tl("   النص الأول: مع الفلتر", hf1),
              tl("   النص التاني: الكل", R_[h:]), tl("   النص التاني: مع الفلتر", hf2)]
        ok = (len(Rf) >= 20 and hf1 and hf2 and sum(hf1) > 0 and sum(hf2) > 0
              and sum(hf1) / len(hf1) > sum(R_[:h]) / max(1, h)
              and sum(hf2) / len(hf2) > sum(R_[h:]) / max(1, len(R_) - h))
        L.append("القرار: " + ("✅ الفلتر حسّن النصين وربحان بالاتنين (≥20 صفقة) → شغّل /bosf_on"
                              if ok else "❌ الفلتر ما ثبت بالنصين → خليه مطفي (/bosf_off)، والمعلومة بتضل تظهر بالرسالة بس"))
        L += ["", "⚡ التوصيات السريعة (بدون ابتلاع M15 لأنه ما في بيانات M15 تاريخية):"]
        for key, lbl in (("old", "الشروط القديمة"), ("new", "الشروط الجديدة (المفعّلة)")):
            if fq[key]:
                st = stats(fq[key])
                pf = "∞" if st["pf"] == float("inf") else f"{st['pf']:.2f}"
                L.append(f"{lbl}: {st['n']} صفقة | نجاح {st['win']:.0f}% | متوسط {st['avg']:+.2f}R | "
                         f"المجموع {st['tot']:+.1f}R | PF {pf}")
            else:
                L.append(f"{lbl}: لا صفقات")
        L += ["", "كيف تقرأها: الاستراتيجية تستحق الثقة فقط إذا كان المتوسط موجباً وPF أكبر من 1.3 "
                  "وعدد الصفقات 30 أو أكثر. أقل من ذلك = عينة صغيرة لا يعتمد عليها."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


def run_revg_bt(cid, days):
    """مقارنة التوصيات القوية بدون/مع الحماية بعد الخسارة. محاكاة متسلسلة متل البث المباشر:
    صفقة وحدة مفتوحة بنفس الوقت، نفس الاتجاه بعد ساعة على الأقل، انتهاء بعد 24 ساعة."""
    try:
        reply(cid, f"⏳ بدأ اختبار الحماية بعد الخسارة 🛡️ ({days} يوم على H1). ممكن ياخد عدة دقائق...")
        raw = get_raw("1h", "730d")
        idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
        n = len(raw)
        start = max(300, n - int(days * 23))
        sig, errs = {}, 0
        for i in range(start, n - 2):
            if not allday["on"] and not (SESSION[0] <= idx[i].hour < SESSION[1]):
                continue
            try:
                w = raw.iloc[max(0, i - 1500):i + 1].copy()
                o = float(w["Open"].iloc[-1])
                for k in ("Open", "High", "Low", "Close"):
                    w.iloc[-1, w.columns.get_loc(k)] = o     # الشمعة الحالية لم تُغلق بعد
                h4 = w.resample("4h").agg(OHLC).dropna()
                d1 = w.resample("1D").agg(OHLC).dropna()
                if len(d1) < 60 or len(h4) < 60:
                    continue
                r = evaluate(d1, w, h4, None, o, idx[i].hour, today=idx[i].date(), ts=idx[i])
                if r["dir"] and r["elite"]:
                    sig[i] = (r["dir"], r["entry"], r["sl"], r["tp1"], r["tp"])
            except Exception:
                errs += 1

        def run(guard):
            out, cut = [], []                    # cut: صفقات كانت الحماية رح تمنعها (بدون الحماية)
            free, last_d, last_x = start, None, -99
            st = {1: [None, 0], -1: [None, 0]}   # [شمعة آخر خسارة، عدد الخسارات ورا بعض]
            for i in sorted(sig):
                if i < free:
                    continue
                d, e, sl, t1, tp = sig[i]
                if d == last_d and i - last_x < 2:
                    continue                     # نفس الاتجاه: ساعة على الأقل بعد آخر خروج
                blocked = False
                if st[d][0] is not None and st[d][1]:
                    el = i - st[d][0]
                    blocked = (st[d][1] >= 2 and el < REVG_DAY) or el < REVG_H
                if blocked and guard:
                    continue
                info = {}
                R, j = sim_trade(raw, i, d, e, sl, t1, tp, 24, tr=trail["on"], info=info)
                out.append((i, R))
                if blocked:
                    cut.append(R)
                free, last_d, last_x = j + 1, d, j
                if info.get("hit") == "stop" and not info.get("be"):
                    st[d] = [j, st[d][1] + 1]
                elif info.get("hit") in ("tp", "stop") and R >= 0.1:
                    st[d][1] = 0
            return out, cut

        B, cut = run(False)
        G, _ = run(True)
        mid = (start + n) // 2

        def line(lbl, X):
            if not X:
                return f"{lbl}: لا صفقات"
            s_ = stats(X)
            pf = "∞" if s_["pf"] == float("inf") else f"{s_['pf']:.2f}"
            return (f"{lbl}: {s_['n']} صفقة | نجاح {s_['win']:.0f}% | متوسط {s_['avg']:+.2f}R | "
                    f"المجموع {s_['tot']:+.1f}R | PF {pf} | أقصى هبوط {s_['dd']:.1f}R")
        b1 = [R for i, R in B if i < mid]
        b2 = [R for i, R in B if i >= mid]
        g1 = [R for i, R in G if i < mid]
        g2 = [R for i, R in G if i >= mid]
        L = [f"🛡️ اختبار الحماية بعد الخسارة: آخر {days} يوم على H1 (التوصيات القوية بس)",
             f"القاعدة: بعد وقف، ما في نفس الاتجاه {REVG_H:g} ساعات | بعد خسارتين ورا بعض: 24 ساعة",
             "⚠️ تقريبي: بدون بيانات M15، صفقة وحدة مفتوحة بنفس الوقت متل البوت.", "",
             line("⚪ بدون حماية (متل هلأ)", [R for _, R in B]),
             line("🛡️ مع الحماية", [R for _, R in G]),
             line("✂️ الصفقات اللي كانت الحماية رح تمنعها", cut), "",
             line("النص الأول بدون", b1), line("النص الأول مع", g1),
             line("النص التاني بدون", b2), line("النص التاني مع", g2)]
        ok = (len(G) >= 20 and g1 and g2 and sum(g1) > 0 and sum(g2) > 0
              and sum(g1) > sum(b1) and sum(g2) > sum(b2))
        L += ["", "القرار: " + ("✅ الحماية ربحانة بالنصين وأحسن من بدونها بالنصين (≥20 صفقة) → شغّل /revg_on"
                               if ok else "❌ الحماية ما ثبتت بالنصين → خليها مطفية (/revg_off)")]
        if errs:
            L.append(f"(تجاوز {errs} شمعة بسبب أخطاء بيانات)")
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل اختبار الحماية: {e}")
    finally:
        bt["running"] = False


def dist_line(r):
    """المسافات بالدولار، لتحطها من سعر دخولك الفعلي على منصتك"""
    e = r["entry"]
    return (f"📏 من سعر دخولك على منصتك: الوقف {abs(r['sl'] - e):.1f}$ | "
            f"الهدف1 {abs(r['tp1'] - e):.1f}$ | الهدف2 {abs(r['tp'] - e):.1f}$")


def fmt(r, header="تحليل الذهب", full=False):
    m = r["mom"]
    L = [f"🚨 {header} 🚨", f"💰 السعر: {r['price']:.2f}",
         f"D1: {nm(r['t_d1'])} | H4: {nm(r['t_h4'])}",
         f"📈 15د: {m['15']:+.1f}$ | 1س: {m['1h']:+.1f}$ | 2س: {m['2h']:+.1f}$"]
    if r["dir"] is None:
        L.append("⚪ لا توصية: لا اتجاه مشترك واضح")
    else:
        side = "بيع 🔴" if r["dir"] == -1 else "شراء 🟢"
        L.append(f"{side} | 🔄 تداول نطاق (H4 محايد)" if r.get("range")
                 else f"{side} | سكور {r['score']}/100 | شروط {r['met']}/4")
        sw_name = "كسر قاع وهمي" if r["dir"] == 1 else "كسر قمة وهمي"
        L += [f"{'🟢' if r['sweep'] else '⚪'} {sw_name if r['sweep'] else 'لا كسر وهمي'}"
              f" | OB: {'نعم' if r['ob'] else 'لا'} | FVG: {r['fvg'] or 'لا'}",
              f"🕯️ {r['candle']}", f"🏦 ORB لندن: {r['orb']}"]
        if not r.get("range"):
            L.append(bos_text(r.get("bos"), r["dir"]))
        lv = r.get("levels")
        if lv:
            L.append(f"📊 امبارح: قمة {lv['high']:.2f} | 50% {lv['mid']:.2f} | قاع {lv['low']:.2f}")
        if r["elite"]:
            L += [f"✅ توصية قوية: {r.get('elite_txt', '')}",
                  f"🎯 الدخول: {r['entry']:.2f}", f"🛑 الوقف: {r['sl']:.2f}",
                  f"✅ الهدف 1 (انقل الوقف للتعادل): {r['tp1']:.2f}",
                  f"💰 الهدف 2: {r['tp']:.2f} (2:1)", dist_line(r)]
        elif r.get("range"):
            L += [f"🔄 توصية نطاق: {r['rng_txt']} (أضعف من توصيات الترند، حجم صغير)",
                  f"🎯 الدخول: {r['entry']:.2f}", f"🛑 الوقف: {r['sl']:.2f}",
                  f"✅ الهدف 1 نص النطاق (انقل الوقف للتعادل): {r['tp1']:.2f}",
                  f"💰 الهدف 2: {r['tp']:.2f} ({r['rr']}:1)",
                  dist_line(r), "⚠️ إذا انكسر النطاق بقوة، اطلع فوراً."]
        elif r.get("fast"):
            L += [f"⚡ توصية سريعة: {r['fast_txt']} (أضعف من التوصية القوية، حجم أصغر)",
                  f"🎯 الدخول: {r['entry']:.2f}", f"🛑 الوقف: {r['sl']:.2f}",
                  f"✅ الهدف 1 (انقل الوقف للتعادل): {r['tp1']:.2f}",
                  f"💰 الهدف 2: {r['tp']:.2f} (2:1)", dist_line(r)]
        else:
            L.append(f"⚪ لا توصية الآن ({side.split()[0]} محتمل)، الأفضل الانتظار")
            if r.get("need"):
                L.append("شروط ناقصة: " + "، ".join(r["need"]))
        if r.get("ai"):
            ai = r["ai"]
            L.append(f"🧠 مراجعة ذكية: {'موافقة ✅' if ai['verdict'] == 'approve' else 'رفض ❌'}"
                     f" (ثقة {ai['confidence']}%) — {ai['reason']}")
        if full:
            L += ["• " + n for n in r["notes"]]
    if full:
        L.append(r["cycle"])
    elif r.get("sess"):
        st = r["sess"]
        L.append(f"🕐 التوقيت: {st['name']}{' ✅' if st['kind'] == 'kz' else (' ⚠️' if st['kind'] == 'dead' else '')}"
                 f"{' | 🔁 دورة زمنية داعمة' if r.get('tcyc') else ''}")
    if not r["in_session"]:
        L.append("🕒 خارج جلسة لندن/نيويورك: سيولة أقل")
    L.append("⚠️ تحليل آلي وليس توصية مالية. خاطر بأقل من 1% من الرصيد.")
    return "\n".join(L)


# ---------------- سجل النتائج (محفوظ برسالة مثبتة على تليجرام) ----------------
KINDS = {"strong": "قوية 🚨", "fast": "سريعة ⚡", "range": "نطاق 🔄", "scalp": "سكالب ⚡⚡", "light": "خفيفة 🟡", "trend": "ترند 📈", "brt": "اختراق 🔁", "ict": "ICT 🎯", "orb": "ORB فاشل 🔁"}
RES = {"tp": "🎯 هدف", "tr": "📈 وقف متحرك بربح", "sl": "🛑 وقف", "be": "⚪ تعادل", "exp": "⌛ انتهت"}
JTAG = "📒 سجل البوت (لا تحذف ولا تلغي تثبيت هالرسالة)\n"


def zk():
    return {"tp": 0, "tr": 0, "sl": 0, "be": 0, "exp": 0, "R": 0.0}


def kn(x):
    """عدد صفقات نوع واحد"""
    return sum(x.get(r, 0) for r in RES)


journal = {"loaded": False, "msg_id": None,
           "db": {"k": {k: zk() for k in KINDS}, "last": []}}


def tg(method, **data):
    try:
        return requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data, timeout=15).json()
    except Exception as e:
        print(f"[journal] {method}: {e}", flush=True)
        return {}


def journal_load():
    """يقرأ السجل من الرسالة المثبتة (لأن ملفات Render المجاني بتنمسح مع كل إعادة تشغيل)"""
    if journal["loaded"] or not TOKEN or not CHAT:
        return
    res = tg("getChat", chat_id=CHAT)
    if not res.get("ok"):                    # فشل الاتصال: لا نعتبره محمّل، نعيد المحاولة لاحقاً
        print(f"[journal] getChat failed: {str(res)[:150]}", flush=True)
        return
    pm = (res.get("result") or {}).get("pinned_message") or {}
    txt = pm.get("text") or ""
    if txt.startswith(JTAG.strip()[:12]):
        db = journal_parse(txt)
        if db is None:
            return                           # رسالة السجل موجودة بس ما انقرت: لا نكتب فوقها
        journal["db"], journal["msg_id"] = db, pm.get("message_id")
        print("[journal] loaded from pinned message", flush=True)
    else:
        # ما لقينا رسالة السجل المثبتة (20-12-2026: بعد إعادة تشغيل انكتب سجل فاضي فوق السجل القديم).
        # منبلّش بسجل فاضي بس ما منحفظه لحد ما تصير صفقة حقيقية، ومنبعت تنبيه لصاحب البوت.
        journal["fresh"] = True
        print(f"[journal] no pinned journal found (pinned starts: {txt[:30]!r})", flush=True)
        try:
            tg("sendMessage", chat_id=CHAT,
               text="⚠️ ما لقيت رسالة السجل 📒 المثبتة. إذا عندك رسالة السجل القديمة، "
                    "اعمل Reply عليها واكتب /restore لترجع النتائج.")
        except Exception:
            pass
    journal["loaded"] = True


def journal_parse(txt):
    try:
        db = json.loads(txt[txt.index("{"):])
        db.setdefault("k", {})
        db.setdefault("last", [])
        for k in KINDS:
            db["k"].setdefault(k, zk())
            for r_ in RES:
                db["k"][k].setdefault(r_, 0)
            if "expw" not in db["k"][k]:                 # الصفقات اللي انتهت مدتها بربح (من آخر الصفقات المحفوظة)
                db["k"][k]["expw"] = sum(1 for x in db["last"] if x[0] == k and x[3] == "exp" and x[4] > 0)
        return db
    except Exception as e:
        print(f"[journal] parse error: {e}", flush=True)
        return None


def journal_save():
    if not TOKEN or not CHAT:
        return
    journal_load()
    if not journal["loaded"]:                # ما قدرنا نقرأ السجل القديم: لا ننشئ سجل فاضي يمسحه
        print("[journal] save skipped (journal not loaded)", flush=True)
        return
    if journal.get("fresh"):
        db_ = journal["db"]
        if not db_.get("last") and not db_.get("my") and not db_.get("sra") and not db_.get("srb") and not db_.get("nb") and not db_.get("smg") and not db_.get("smb") and not db_.get("acc") and not any(kn(v) for v in db_["k"].values()):
            print("[journal] save skipped (fresh empty journal, waiting for a trade or /restore)", flush=True)
            return
        journal["fresh"] = False
    txt = JTAG + json.dumps(journal["db"], ensure_ascii=False, separators=(",", ":"))
    while len(txt) > 4000 and len(journal["db"].get("last") or []) > 3:      # حد تلغرام 4096 حرف: منقصّر قائمة آخر الصفقات
        journal["db"]["last"] = journal["db"]["last"][1:]
        txt = JTAG + json.dumps(journal["db"], ensure_ascii=False, separators=(",", ":"))
    if journal["msg_id"]:
        r = tg("editMessageText", chat_id=CHAT, message_id=journal["msg_id"], text=txt)
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    r = tg("sendMessage", chat_id=CHAT, text=txt, disable_notification=True)
    mid = (r.get("result") or {}).get("message_id")
    if mid:
        journal["msg_id"] = mid
        tg("pinChatMessage", chat_id=CHAT, message_id=mid, disable_notification=True)


def journal_add(kind, d, entry, res, r_mult):
    try:
        journal_load()
        db = journal["db"]
        k = db["k"][kind]
        k[res] += 1
        if res == "exp" and r_mult > 0:
            k["expw"] = k.get("expw", 0) + 1                # انتهت مدتها وهي ربحانة = نجاح
        k["R"] = round(k["R"] + r_mult, 2)
        db["last"].append([kind, d, round(entry, 1), res, round(r_mult, 2),
                           local_now().strftime("%m-%d %H:%M")])
        db["last"] = db["last"][-20:]
        journal_save()
    except Exception as e:
        print(f"[journal] add error: {e}", flush=True)


def local_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(os.getenv("TZ_LOCAL", "Europe/Berlin")))
    except Exception:
        return datetime.now(timezone.utc)


def mtm(s, risk_key="risk"):
    """ربح/خسارة الصفقة بالـR عند انتهاء صلاحيتها، حسب السعر الحالي"""
    try:
        p = float(get("15m", "1d")["Close"].iloc[-1])
        risk = s.get(risk_key) or abs(s["entry"] - s.get("sl0", s["sl"]))
        return (p - s["entry"]) * s["dir"] / risk if risk else 0.0
    except Exception:
        return 0.0


def stats_text():
    journal_load()
    db = journal["db"]
    L = ["📒 نتائج التوصيات (من وقت ما بلّش السجل)", ""]
    for k, name in KINDS.items():
        x = db["k"][k]
        n = kn(x)
        if not n:
            L.append(f"{name}: لا صفقات بعد")
            continue
        L.append(f"{name}: {n} صفقة | 🎯{x['tp']} 📈{x.get('tr', 0)} 🛑{x['sl']} ⚪{x['be']} ⌛{x['exp']}")
        L.append(f"   نسبة النجاح {100 * (x['tp'] + x.get('tr', 0) + x.get('expw', 0)) / n:.0f}% | المجموع {x['R']:+.1f}R | المتوسط {x['R'] / n:+.2f}R")
    if db["last"]:
        L += ["", "آخر الصفقات:"]
        for kind, d, e, res, rm, t in db["last"][-10:][::-1]:
            L.append(f"{t} | {KINDS[kind].split()[0]} {'شراء' if d == 1 else 'بيع'} {e} | {RES[res]} ({rm:+.1f}R)")
    L += ["", "📏 R يعني مسافة الوقف (‎-1R = خسارة وقف كاملة)",
          "✅ العلامة الجيدة: متوسط موجب بعد ثلاثين صفقة أو أكثر"]
    return "\n".join(L)


# ---------------- التقرير الأسبوعي ----------------
WEEK_HOUR = int(os.getenv("WEEK_HOUR", "20"))   # الأحد الساعة 20:00 بتوقيت ألمانيا (قبل افتتاح السوق)


def week_snap():
    return {k: dict(v) for k, v in journal["db"]["k"].items()}


def week_base():
    db = journal["db"]
    if not db.get("wk"):
        db["wk"] = {"since": local_now().strftime("%Y-%m-%d"), "k": week_snap()}
        journal_save()
    return db["wk"]


def week_text(header="📅 ملخص الأسبوع لحد هلأ"):
    journal_load()
    db, wk = journal["db"], week_base()
    rows, tot = [], zk()
    for k, name in KINDS.items():
        cur, b = db["k"][k], wk["k"].get(k) or zk()
        x = {r: cur.get(r, 0) - b.get(r, 0) for r in RES}
        x["R"] = round(cur["R"] - b.get("R", 0.0), 2)
        if min(x[r] for r in RES) < 0:              # السجل انصفّر بنص الأسبوع
            x = {**{r: cur.get(r, 0) for r in RES}, "R": cur["R"]}
        n = kn(x)
        if not n:
            continue
        for r in list(RES) + ["R"]:
            tot[r] += x[r]
        rows.append((x["R"], f"{name}: {n} صفقة | 🎯{x['tp']} 📈{x['tr']} 🛑{x['sl']} ⚪{x['be']} ⌛{x['exp']} | {x['R']:+.1f}R"))
    L = [header, f"من {wk['since']} لليوم", ""]
    n = kn(tot)
    if not n:
        L.append("ما في صفقات مسكّرة هالأسبوع.")
        return "\n".join(L)
    L += [t for _, t in rows]
    wins = tot["tp"] + tot["tr"]
    L += ["", f"📊 المجموع: {n} صفقة | ربح {wins} | خسارة {tot['sl']} | تعادل {tot['be']} | انتهت {tot['exp']}",
          f"💰 صافي الأسبوع: {tot['R']:+.1f}R (متوسط {tot['R'] / n:+.2f}R للصفقة)"]
    if len(rows) > 1:
        best, worst = max(rows)[1].split(":")[0], min(rows)[1].split(":")[0]
        L.append(f"🏆 الأحسن: {best} | 👎 الأضعف: {worst}")
    L += ["", "✅ أسبوع رابح" if tot["R"] > 0 else ("⚪ أسبوع متعادل" if tot["R"] == 0 else "🔻 أسبوع خاسر"),
          "📏 R = مسافة الوقف. أسبوع واحد عينة صغيرة، الحكم الحقيقي بعد 30 صفقة أو أكثر (/stats)."]
    return "\n".join(L)


def weekly_check():
    """كل أحد بعد WEEK_HOUR: بيبعت تقرير الأسبوع وبيبلّش أسبوع جديد"""
    now = local_now()
    if now.weekday() != 6 or now.hour < WEEK_HOUR or not TOKEN or not CHAT:
        return
    journal_load()
    key = now.strftime("%Y-%m-%d")
    if journal["db"].get("wk_sent") == key:
        return
    send(week_text("📅 التقرير الأسبوعي"))
    journal["db"]["wk"] = {"since": key, "k": week_snap()}
    journal["db"]["wk_sent"] = key
    journal_save()


# ---------------- الوقف المتحرك (حي) ----------------
def risk_of(s):
    """مسافة الوقف الأصلية (1R)"""
    r0 = abs(s["entry"] - s.get("sl0", s["entry"]))
    return r0 if r0 > 1e-9 else abs(s["tp1"] - s["entry"])


def exit_res(s, be):
    """نتيجة الخروج لما يضرب الوقف: (نوع، R)"""
    if not be:
        return "sl", -1.0
    rv = (s["sl"] - s["entry"]) * s["dir"] / max(risk_of(s), 1e-9)
    return ("tr", round(rv, 2)) if rv >= 0.1 else ("be", 0.0)


def exit_msg(res, rv, prefix=""):
    return prefix + {"sl": "🛑 ضرب وقف الخسارة.",
                     "be": "⚪ خرجت عند التعادل (الوقف المنقول).",
                     "tr": f"📈 ضرب الوقف المتحرك وطلعت بربح {rv:+.1f}R ✅"}[res]


def trail_live(st, s, bars, prefix=""):
    """بعد الهدف 1: بيحرّك الوقف ورا أفضل سعر. st = active أو scalp"""
    if not trail["on"] or not st["be"] or bars.empty:
        return
    d, risk = s["dir"], risk_of(s)
    ext = float(bars["High"].max()) if d == 1 else float(bars["Low"].min())
    best = st.get("best") or s["entry"]
    best = max(best, ext) if d == 1 else min(best, ext)
    st["best"] = best
    nl = trail_level(d, s["entry"], risk, best)
    if (nl - s["sl"]) * d >= TRAIL_STEP * risk:
        s["sl"] = round(nl, 2)
        st["t0"] = pd.Timestamp.now(tz="UTC")
        lock = (s["sl"] - s["entry"]) * d / risk
        send(f"{prefix}📈 حرّك الوقف إلى {s['sl']:.2f} (ربح مضمون {lock:+.1f}R)")


# ---------------- حفظ التوصية القوية المفتوحة (Render المجاني بيعمل إعادة تشغيل وبتضيع) ----------------
# ---------------- تشخيص: ليش التوصيات القوية ما عم توصل؟ ----------------
# كل "ظهور" لتوصية قوية (الشروط الأساسية 2 من 3 متوفرة، من أول فحص لحد ما تختفي) منعدّه مرة وحدة،
# ومنسجل إذا انبعتت أو شو منعها. بينحفظ بالسجل المثبت ومنعرضه بـ /status.
sdiag = {"cur": None}


def sdiag_seen(d, why):
    cur = sdiag["cur"]
    if cur and cur["dir"] != d:
        sdiag_end()
        cur = None
    if not cur:
        cur = sdiag["cur"] = {"dir": d, "why": None, "sent": False}
    if why:
        cur["why"] = why


def sdiag_end():
    cur = sdiag["cur"]
    sdiag["cur"] = None
    if not cur:
        return
    try:
        journal_load()
        g = journal["db"].setdefault("diag", {"n": 0, "sent": 0, "why": {},
                                              "since": local_now().strftime("%m-%d")})
        g["n"] += 1
        if cur["sent"]:
            g["sent"] += 1
        else:
            w = cur["why"] or "غير معروف"
            g["why"][w] = g["why"].get(w, 0) + 1
        journal_save()
    except Exception as e:
        print(f"[diag] error: {e}", flush=True)


def sdiag_text():
    g = journal["db"].get("diag")
    if not g:
        return "التوصيات القوية: لسا ما ظهرت ولا وحدة من وقت ما بلّش العدّ"
    why = "، ".join(f"{k} {v}" for k, v in sorted(g["why"].items(), key=lambda x: -x[1]))
    return (f"التوصيات القوية من {g['since']}: ظهرت {g['n']} | انبعتت {g['sent']}"
            + (f" | انمنعت: {why}" if why else ""))


def active_persist():
    try:
        journal_load()
        s = active["sig"]
        journal["db"]["active_open"] = None if not s else {
            "sig": {k: (float(s[k]) if k in ("entry", "sl", "sl0", "tp1", "tp") else int(s[k]))
                    for k in ("dir", "entry", "sl", "sl0", "tp1", "tp") if s.get(k) is not None},
            "kind": active.get("kind", "strong"), "be": bool(active["be"]), "best": active.get("best"),
            "t0": str(active["t0"]), "t0_orig": str(active["t0_orig"])}
        journal_save()
    except Exception as e:
        print(f"[active] persist error: {e}", flush=True)


def active_restore():
    try:
        journal_load()
        o = journal["db"].get("active_open")
        if not o:
            return
        t_orig = pd.Timestamp(o["t0_orig"])
        if pd.Timestamp.now(tz="UTC") - t_orig > pd.Timedelta(hours=24):
            return
        active.update(sig=o["sig"], kind=o["kind"], be=o["be"], best=o.get("best"),
                      t0=pd.Timestamp(o["t0"]), t0_orig=t_orig)
        s = o["sig"]
        send(f"♻️ البوت تذكّر التوصية المفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {s['entry']:.2f}"
             f" | الوقف {s['sl']:.2f} | الهدف {s['tp']:.2f}")
    except Exception as e:
        print(f"[active] restore error: {e}", flush=True)


def track():
    sl_ = lambda: (active["sig"] or {}).get("sl")
    before = (id(active["sig"]), active["be"], sl_())
    _track()
    if (id(active["sig"]), active["be"], sl_()) != before:
        active_persist()


# ---------------- تتبع الصفقة ----------------
def _track():
    s = active["sig"]
    if not s:
        return
    now = pd.Timestamp.now(tz="UTC")
    if holiday_closed(active["t0_orig"]):
        send(f"🚫 إلغاء: توصية {'شراء' if s['dir'] == 1 else 'بيع'} من {s['entry']:.2f} طلعت بالغلط والسوق مسكّر "
             f"({holiday_closed(active['t0_orig'])}). تجاهلها، وما رح تنحسب بالنتائج.")
        active.update(sig=None, best=None)
        return
    if holiday_closed(now):
        return                                   # السوق مسكّر: ما منحكم على الصفقة بأسعار وهمية
    if now - active["t0_orig"] > pd.Timedelta(hours=24):
        send("⌛ انتهت صلاحية التوصية (24 ساعة). تجاهلها وانتظر إعداداً جديداً.")
        journal_add(active.get("kind", "strong"), s["dir"], s["entry"], "exp", mtm(s))
        active.update(sig=None, best=None)
        return
    m = get("15m", "1d")
    bars = m[m.index > active["t0"]]
    if bars.empty:
        return
    hi, lo, d = float(bars["High"].max()), float(bars["Low"].min()), s["dir"]
    hit_sl = lo <= s["sl"] if d == 1 else hi >= s["sl"]
    hit_tp = hi >= s["tp"] if d == 1 else lo <= s["tp"]
    reach1 = hi >= s["tp1"] if d == 1 else lo <= s["tp1"]
    if hit_sl:
        res, rv = exit_res(s, active["be"])
        send(exit_msg(res, rv))
        revg_record(active.get("kind", "strong"), d, res)
        journal_add(active.get("kind", "strong"), d, s["entry"], res, rv)
        last["t"] = time.time()
        active.update(sig=None, best=None)
    elif hit_tp:
        rr_ = abs(s["tp"] - s["entry"]) / max(abs(s["entry"] - s.get("sl0", s["entry"])), 1e-9)
        send(f"🎯 تحقق الهدف النهائي! ربح {rr_:.1f}R ✅")
        revg_record(active.get("kind", "strong"), d, "tp")
        journal_add(active.get("kind", "strong"), d, s["entry"], "tp", round(rr_, 2))
        last["t"] = time.time()
        active.update(sig=None, best=None)
    elif reach1 and not active["be"]:
        s["sl"] = s["entry"]
        best = hi if d == 1 else lo
        active.update(be=True, t0=now, best=best)
        send(f"🔔 وصل السعر الهدف 1 ({s['tp1']:.2f}). انقل الوقف إلى الدخول {s['entry']:.2f}."
             + ("\n📈 الوقف المتحرك شغال: البوت رح يقلك كل ما لازم تقدّم الوقف." if trail["on"] else ""))
    else:
        trail_live(active, s, bars)


# ---------------- فلتر الأخبار الاقتصادية ----------------
# المصدر: تقويم ForexFactory المجاني (JSON). نوقف التوصيات الجديدة حول الأخبار القوية للدولار.
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_BEFORE = int(os.getenv("NEWS_BEFORE", "30"))     # دقائق قبل الخبر
NEWS_AFTER = int(os.getenv("NEWS_AFTER", "30"))       # دقائق بعد الخبر
NEWS_CCY = {c.strip().upper() for c in os.getenv("NEWS_CCY", "USD").split(",") if c.strip()}
news = {"on": os.getenv("NEWS_ON", "1") == "1", "events": [], "t": 0, "err": "", "warned": set(),
        "ok_t": 0, "wait": 600}                         # ok_t: آخر تحميل ناجح، wait: مهلة إعادة المحاولة بعد الفشل


def news_load(force=False):
    """يجيب أخبار الأسبوع مرة كل 3 ساعات (المصدر يحظر الطلبات الكثيرة). يحتفظ بآخر نسخة سليمة عند الفشل."""
    if not force and news["events"] and time.time() - news["t"] < 3 * 3600:
        return news["events"]
    if news["err"] and time.time() - news["t"] < news["wait"]:
        return news["events"]                            # فشل قبل قليل، لا نعيد بسرعة (حتى مع force)
    try:
        r = requests.get(NEWS_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0 gold-bot"})
        r.raise_for_status()
        ev = []
        for x in r.json():
            if str(x.get("impact", "")).lower() != "high":
                continue
            if str(x.get("country", "")).upper() not in NEWS_CCY:
                continue
            try:
                t = pd.Timestamp(x["date"]).tz_convert("UTC")
            except Exception:
                continue
            ev.append({"t": t, "title": x.get("title", "?"), "ccy": x.get("country", ""),
                       "fc": x.get("forecast") or "", "prev": x.get("previous") or ""})
        news.update(events=sorted(ev, key=lambda e: e["t"]), t=time.time(), err="", ok_t=time.time(), wait=600)
        print(f"[news] loaded {len(ev)} high-impact events", flush=True)
    except Exception as e:
        # 429 = المصدر حاظرنا مؤقتاً: كل ما نلح أكتر بيطول الحظر، فمنضاعف المهلة (10د ← 20 ← 40 ... لحد 3 ساعات)
        busy429 = "429" in str(e)
        news.update(err=("المصدر رافض الطلبات مؤقتاً (429)" if busy429 else str(e)[:120]), t=time.time(),
                    wait=min(news["wait"] * 2, 3 * 3600) if busy429 else 600)
        print(f"[news] error: {e}", flush=True)
    return news["events"]


def news_block(now=None):
    """يرجع الخبر اللي ضمن نافذة الحظر حالياً، أو None"""
    if not news["on"]:
        return None
    now = now or pd.Timestamp.now(tz="UTC")
    for e in news_load():
        if e["t"] - pd.Timedelta(minutes=NEWS_BEFORE) <= now <= e["t"] + pd.Timedelta(minutes=NEWS_AFTER):
            return e
    return None


def news_local(t):
    try:
        from zoneinfo import ZoneInfo
        return t.tz_convert(ZoneInfo(os.getenv("TZ_LOCAL", "Europe/Berlin")))
    except Exception:
        return t


def news_warn():
    """تنبيه مرة واحدة قبل كل خبر قوي، مع تذكير بالصفقات المفتوحة"""
    if not news["on"]:
        return
    now = pd.Timestamp.now(tz="UTC")
    soon = [e for e in news_load()
            if now <= e["t"] <= now + pd.Timedelta(minutes=NEWS_BEFORE)
            and (e["t"], e["title"]) not in news["warned"]]
    if not soon:
        return
    t0 = soon[0]["t"]
    group = [e for e in soon if e["t"] == t0]
    for e in group:
        news["warned"].add((e["t"], e["title"]))
    mins = max(int((t0 - now).total_seconds() // 60), 0)
    names = "\n".join(f"• {e['title']} ({e['ccy']})"
                      + (f" | المتوقع {e['fc']} السابق {e['prev']}" if e["fc"] or e["prev"] else "")
                      for e in group)
    open_ = []
    if active["sig"]:
        open_.append("التوصية")
    if scalp["sig"]:
        open_.append("السكالب")
    tail = (f"\n⚠️ عندك صفقة مفتوحة ({' و'.join(open_)}): فكّر بتقريب الوقف أو أخذ الربح قبل الخبر."
            if open_ else "")
    send(f"📰 خبر قوي بعد {mins} دقيقة ({news_local(t0):%H:%M}):\n{names}\n"
         f"⏸️ التوصيات الجديدة متوقفة من {NEWS_BEFORE} دقيقة قبل الخبر حتى {NEWS_AFTER} دقيقة بعده.{tail}")


NEWS_REACT = int(os.getenv("NEWS_REACT", "15"))      # دقائق بعد الخبر لقراءة ردة فعل الذهب


def news_actual(group):
    """بيدوّر على الرقم الفعلي للخبر (Claude + بحث ويب) وبيبعته برسالة لحالها"""
    try:
        items = "\n".join(f"- {e['title']} ({e['ccy']}) | المتوقع {e['fc'] or '?'} | السابق {e['prev'] or '?'}"
                          for e in group)
        txt = call_claude(
            f"صدرت هالأخبار الاقتصادية الساعة {group[0]['t']:%Y-%m-%d %H:%M} UTC:\n{items}\n"
            "ابحث عن الرقم الفعلي لكل خبر. جاوب بالعربي بسطرين أو تلاتة بس: الفعلي مقابل المتوقع لكل خبر، "
            "وهل النتيجة بتقوّي الدولار (عادةً سلبي للذهب) أو بتضعفه (عادةً إيجابي للذهب). "
            "إذا ما لقيت الرقم الفعلي قول هيك بوضوح وما تخمّن.", 300, search=True)
        if txt:
            send("📰🧠 النتيجة الفعلية:\n" + txt[:900])
    except Exception as e:
        print(f"[news] actual error: {e}", flush=True)


def news_after():
    """بعد الخبر القوي بـ NEWS_REACT دقيقة: شو عمل الذهب، ومتى بترجع التوصيات"""
    if not news["on"]:
        return
    now = pd.Timestamp.now(tz="UTC")
    done = news.setdefault("after", set())
    due = [e for e in news_load()
           if e["t"] + pd.Timedelta(minutes=NEWS_REACT) <= now <= e["t"] + pd.Timedelta(minutes=90)
           and (e["t"], e["title"]) not in done]
    if not due:
        return
    t0 = due[0]["t"]
    group = [e for e in due if e["t"] == t0]
    m = snap.get("m15")
    if m is None or m.index[-1] < t0:
        m = get("15m", "1d")
    pre, post = m[m.index < t0], m[m.index >= t0]
    if pre.empty or post.empty:                      # البيانات لسا ما وصلت لوقت الخبر، منجرب بعدين
        return
    for e in group:
        done.add((e["t"], e["title"]))
    p0, p1 = float(pre["Close"].iloc[-1]), float(m["Close"].iloc[-1])
    hi, lo = float(post["High"].max()), float(post["Low"].min())
    a = max(float(atr(pre).iloc[-1]), 0.01)
    mv = p1 - p0
    k = abs(mv) / a
    side = "صعود 🟢" if mv > 0 else "هبوط 🔴"
    size = "ردة فعل هادية" if k < 0.5 else ("حركة واضحة" if k < 1.5 else "حركة قوية 🔥")
    names = "\n".join(f"• {e['title']}" + (f" | المتوقع {e['fc']} السابق {e['prev']}" if e["fc"] or e["prev"] else "")
                      for e in group)
    L = [f"📰 بعد الخبر ({news_local(t0):%H:%M}) بـ {int((now - t0).total_seconds() // 60)} دقيقة:", names, "",
         f"💰 الذهب: {p0:.2f} قبل الخبر ← {p1:.2f} الآن ({mv:+.1f}$) {side if k >= 0.5 else ''}",
         f"📏 {size} ({k:.1f}× الحركة العادية لشمعة 15د) | أعلى {hi:.2f} | أدنى {lo:.2f}"]
    if hi - p0 > a and p0 - lo > a:
        L.append("⚠️ ضرب بالاتجاهين: السوق متذبذب، الأفضل تستنى يهدى.")
    if active["sig"] or scalp["sig"]:
        L.append("👀 عندك صفقة مفتوحة: راجع الوقف حسب الحركة.")
    resume = t0 + pd.Timedelta(minutes=NEWS_AFTER)
    if resume > now:
        L.append(f"⏸️ التوصيات الجديدة بترجع الساعة {news_local(resume):%H:%M}.")
    send("\n".join(L))
    if ANTHROPIC_KEY:
        threading.Thread(target=news_actual, args=(group,), daemon=True).start()


def news_text():
    ev = news_load(force=not news["events"])
    now = pd.Timestamp.now(tz="UTC")
    up = [e for e in ev if e["t"] >= now - pd.Timedelta(minutes=NEWS_AFTER)]
    L = [f"📰 الأخبار القوية ({', '.join(sorted(NEWS_CCY))}) هذا الأسبوع",
         f"الفلتر: {'شغال ✅' if news['on'] else 'متوقف ⏸️'} | يوقف التوصيات {NEWS_BEFORE} د قبل و{NEWS_AFTER} د بعد", ""]
    if news["err"] and not ev:
        L.append(f"⚠️ ما قدرت أجيب التقويم: {news['err']}")
    elif not up:
        L.append("لا أخبار قوية متبقية هذا الأسبوع.")
    else:
        days = {0: "الاثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس", 4: "الجمعة", 5: "السبت", 6: "الأحد"}
        for e in up[:15]:
            lt = news_local(e["t"])
            L.append(f"{days[lt.weekday()]} {lt:%d.%m %H:%M} | {e['title']}")
    b = news_block()
    if b:
        L += ["", f"⏸️ الآن داخل نافذة الخبر: {b['title']}"]
    return "\n".join(L)


# ---------------- تليجرام ----------------
# ناس إضافيين بتوصلهن التوصيات (أرقام chat id مفصولة بفاصلة) — EXTRA_CHATS على Render
EXTRA_BASE = ["1829888080", "6195368272", "1714974765"]        # حكيم، خالد الصالح، القلب الحنون (@M7amad983)
EXTRA = list(dict.fromkeys(EXTRA_BASE + [x.strip() for x in os.getenv("EXTRA_CHATS", "").split(",") if x.strip()]))
# الأوامر المسموحة للإضافيين (قراءة بس، ما بيقدروا يغيروا إعدادات البوت)
VIEW_CMDS = ("/smcs", "/smc", "/tw", "/acc", "حسابي", "/bias", "/sr", "/start", "/id", "/price", "/tawsiya", "/levels", "/cam", "/time", "/bos", "/ict",
             "/news", "/stats", "/week", "/status")
asked = set()                                    # الغرباء اللي انبعت عنهم إشعار للمالك


# ---------------- فترة الأعياد (سيولة ضعيفة) ----------------
# من 23 ديسمبر لحد 4 يناير: التوصيات ما بتتغير، بس كل توصية بيجي معها تنبيه، وفي تذكير مرة باليوم.
HOLI_NOTE = ("⚠️ فترة أعياد (23 ديسمبر ← 4 يناير): السيولة ضعيفة، والسعر ممكن يكون عرضي "
             "أو يعمل قفزات مفاجئة مع سبريد عالي. خفّف الحجم.")


def holiday(now=None):
    d = (now or pd.Timestamp.now(tz="Europe/Berlin")).tz_convert("Europe/Berlin")
    return (d.month == 12 and d.day >= 23) or (d.month == 1 and d.day <= 4)


def holiday_loop():
    time.sleep(60)
    while True:
        try:
            now = pd.Timestamp.now(tz="Europe/Berlin")
            if holiday(now) and now.hour >= 8 and now.weekday() < 5:
                journal_load()
                day = str(now.date())
                if journal["db"].get("holi_day") != day:
                    journal["db"]["holi_day"] = day
                    journal_save()
                    send("🎄 تذكير: " + HOLI_NOTE)
        except Exception as e:
            print(f"[holiday] {e}", flush=True)
        time.sleep(600)


def send(text):
    if holiday() and "الدخول:" in str(text):
        text = f"{text}\n{HOLI_NOTE}"
    if not TOKEN or not CHAT:
        print(text, flush=True)
        return
    for c in [CHAT] + [x for x in EXTRA if x != str(CHAT)]:
        try:
            requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          data={"chat_id": c, "text": text}, timeout=15)
        except Exception as e:
            print(f"[send] {c}: {e}", flush=True)


def reply(chat_id, text):
    """بيقسم الرسائل الطويلة، وبيعيد المحاولة إذا فشل الإرسال (حتى ما تضيع نتيجة اختبار)"""
    text = str(text)
    parts = [text[i:i + 3500] for i in range(0, len(text), 3500)] or [""]
    for part in parts:
        for attempt in range(3):
            try:
                j = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                                  data={"chat_id": chat_id, "text": part}, timeout=20).json()
                if j.get("ok"):
                    break
                print(f"[reply] telegram error: {j}", flush=True)
            except Exception as e:
                print(f"[reply] error: {e}", flush=True)
            time.sleep(3)


# ---------------- وضع الصفقات السريعة (سكالب) ----------------
def scalp_eval(m15, h1, price, lo_=None, trig=None, emad=None, sdmin=2.0):
    """ابتلاع M15 مع اتجاه H1 وعند منطقة تصحيح قرب EMA21. وقف 1.2×ATR، هدف 1R ثم 2R.
    trig: "e" ابتلاع بس، "ep" ابتلاع أو Pin Bar. emad: أقصى بعد عن EMA21 بوحدات ATR.
    lo_=True (الشروط الأخف): ep و 2.0. بتنفع كمان لفريم 5 دقايق (m15=M5، h1=M15)."""
    L = loose["on"] if lo_ is None else lo_
    trig = trig or ("ep" if L else "e")
    emad = emad or (2.0 if L else SCALP_EMAD)
    if len(m15) < 80 or len(h1) < 60:
        return None
    t, e = trend(h1), engulf(m15)
    if t == 0 or (e != t and not (trig == "ep" and pinbar(m15) == t)):
        return None
    c = m15["Close"]
    a = float(atr(m15).iloc[-2])
    if not a > 0:
        return None
    if abs(float(c.iloc[-2]) - float(ema(c, 21).iloc[-2])) > emad * a:
        return None
    sd = max(1.2 * a, sdmin)
    return {"dir": t, "entry": price, "sl": price - t * sd, "tp1": price + t * sd,
            "tp": price + t * 2 * sd, "risk": sd}


trend_mode = {"on": os.getenv("TREND_ON", "0") == "1"}   # مطفي: خسران بالنصّين بالباك تست (13-10)


def trend_eval(m15, h1, price, hi_dirs):
    """مع الترند 📈: اتجاه H1 + (D1 أو H4) نفس الاتجاه وما في فريم كبير معاكس.
    الدخول لما شمعة M15 ترجع تلمس EMA21 وتسكر باتجاه الترند (ما بدها ابتلاع).
    وقف 1.2×ATR M15 (أقل شي 3$)، هدف 1R ثم 2R."""
    if len(m15) < 80 or len(h1) < 60:
        return None
    t = trend(h1)
    if t == 0 or any(x == -t for x in hi_dirs) or not any(x == t for x in hi_dirs):
        return None
    c, o = float(m15["Close"].iloc[-2]), float(m15["Open"].iloc[-2])
    lo, hi = float(m15["Low"].iloc[-2]), float(m15["High"].iloc[-2])
    e = float(ema(m15["Close"], 21).iloc[-2])
    a = float(atr(m15).iloc[-2])
    if not a > 0:
        return None
    if t == 1:
        ok = lo <= e + 0.3 * a and c > e and c > o and c - e < a
    else:
        ok = hi >= e - 0.3 * a and c < e and c < o and e - c < a
    if not ok:
        return None
    sd = max(1.2 * a, 3.0)
    return {"dir": t, "entry": price, "sl": price - t * sd, "tp1": price + t * sd,
            "tp": price + t * 2 * sd, "risk": sd}


brt_mode = {"on": os.getenv("BRT_ON", "0") == "1"}   # مطفي (31-12-2026): 42 صفقة +0.14R بس النص التاني -0.02R، ما نجح بالقاعدة
BRT_EXT = float(os.getenv("BRT_EXT", "0"))   # مطفي (15-11: خرّب الباك تست 32→16 صفقة، +0.10R→-0.06R). فلتر الملاحقة: أقصى بعد عن EMA21 على H1 بوحدات ATR H1 (0 = بدون فلتر)


def brt_extended(h1, price, t, mx=None):
    """True إذا السعر ممدود كتير باتجاه الصفقة (بيع بعد هبوط كبير أو شراء بعد صعود كبير)."""
    mx = BRT_EXT if mx is None else mx
    if not mx:
        return False
    a = float(atr(h1).iloc[-2])
    if not a > 0:
        return False
    e = float(ema(h1["Close"], 21).iloc[-2])
    return (e - price) * t < 0 and abs(price - e) > mx * a


def brt_eval(m15, h1, price, hi_dirs, ext=None):
    """اختراق وإعادة اختبار 🔁: مع اتجاه H1 (والفريم الكبير مش معاكس)،
    السعر سكّر فوق قمة سابقة (أو تحت قاع)، رجع لمسها وسكّر شمعة باتجاه الترند.
    الوقف ورا المستوى (أقل شي 1×ATR و3$)، هدف 1R ثم 2R."""
    if len(m15) < 80 or len(h1) < 60:
        return None
    t = trend(h1)
    if t == 0 or any(x == -t for x in hi_dirs) or not any(x == t for x in hi_dirs):
        return None
    if brt_extended(h1, price, t, ext):                # السعر ماشي كتير: لا تلاحق
        return None
    hi, lo, c, o = m15["High"], m15["Low"], m15["Close"], m15["Open"]
    a = float(atr(m15).iloc[-2])
    if not a > 0:
        return None
    base = (hi if t == 1 else lo).iloc[-40:-12]
    level = float(base.max() if t == 1 else base.min())
    brk = [(float(x) - level) * t > 0.2 * a for x in c.iloc[-11:-2]]
    if not any(brk):
        return None
    c2, o2 = float(c.iloc[-2]), float(o.iloc[-2])
    touch = float(lo.iloc[-2]) <= level + 0.3 * a if t == 1 else float(hi.iloc[-2]) >= level - 0.3 * a
    if not (touch and (c2 - level) * t > 0 and (c2 - o2) * t > 0):
        return None
    sd = max(abs(price - (level - t * 0.5 * a)), 1.0 * a, 3.0)
    if sd > 3 * a:
        return None
    return {"dir": t, "entry": price, "sl": price - t * sd, "tp1": price + t * sd,
            "tp": price + t * 2 * sd, "risk": sd}


# ---------------- نموذج ICT 🎯 ----------------
# بوقت الـKill Zone: السعر بيسحب سيولة (قاع/قمة آسيا أو امبارح أو سوينغ) ← بيكسر الهيكل باندفاع
# تارك FVG ← بيرجع للـFVG وهو بمنطقة الخصم (للشراء) أو الغلاء (للبيع) ← دخول مع الترند الكبير.
ict_mode = {"on": os.getenv("ICT_ON", "0") == "1"}   # مطفي: صفر صفقات بـ60 يوم حتى بعد التخفيف (9-11-2026)
ICT_KZ = {"لندن": (2, 5), "نيويورك": (7, 11)}           # ساعات نيويورك (الشتوي والصيفي تلقائياً)
ICT_DISC = float(os.getenv("ICT_DISC", "0.5"))          # الدخول لازم يكون رجع 50% على الأقل من الموجة


def _ny(ts):
    ts = pd.Timestamp(ts)
    return (ts.tz_localize("UTC") if ts.tzinfo is None else ts).tz_convert("America/New_York")


def ict_kz(ts):
    h = _ny(ts).hour
    for name, (a, b) in ICT_KZ.items():
        if a <= h < b:
            return name
    return None


def ict_liq(m15, end):
    """مستويات السيولة المعروفة قبل الشمعة رقم end: [(الاسم، المستوى، 1=قاع/-1=قمة)]"""
    w = m15.iloc[max(0, end - 200):end]
    if len(w) < 40:
        return []
    out = []
    ny = w.index.tz_convert("America/New_York") if w.index.tz is not None else w.index.tz_localize("UTC").tz_convert("America/New_York")
    recent = ny >= ny[-1] - pd.Timedelta(hours=15)
    asia = w[recent & (ny.hour >= 20)]                   # جلسة آسيا 20:00-00:00 نيويورك
    if len(asia) >= 8:
        out += [("قاع آسيا", float(asia["Low"].min()), 1), ("قمة آسيا", float(asia["High"].max()), -1)]
    days = pd.Series(session_day(w.index if w.index.tz is not None else w.index.tz_localize("UTC")), index=w.index)
    keys = sorted(set(days))
    if len(keys) >= 2:
        pv = w[days == keys[-2]]
        if len(pv) >= 20:
            out += [("قاع امبارح", float(pv["Low"].min()), 1), ("قمة امبارح", float(pv["High"].max()), -1)]
    sw = w.iloc[-40:-14]
    if len(sw):
        out += [("قاع سوينغ", float(sw["Low"].min()), 1), ("قمة سوينغ", float(sw["High"].max()), -1)]
    return out


def ict_eval(m15, h1, price, hi_dirs, disc=None):
    """صفقة ICT 🎯 على M15. الاتجاه من H1 (وD1/H4 مش معاكسين)، سحب سيولة بآخر 6 ساعات،
    كسر هيكل باندفاع، ودخول من FVG أو OB. الوقف ورا ذيل السحب، هدف 1R ثم 2R.
    (نسخة 9-11-2026: فرصة وحدة. إذا /scalpbt ما طلع ≥20 صفقة وربحان بالنصّين ← منطفيه.)"""
    disc = ICT_DISC if disc is None else disc
    n = len(m15)
    if n < 120:
        return None
    j = n - 2                                            # آخر شمعة مسكّرة
    kz = ict_kz(m15.index[j])
    if not kz:
        return None
    if h1 is None or len(h1) < 60:
        return None
    d = trend(h1)
    if d == 0 or any(x == -d for x in hi_dirs):          # اتجاه H1، والفريم الكبير مش معاكس
        return None
    H, L, C, O = m15["High"], m15["Low"], m15["Close"], m15["Open"]
    a = float(atr(m15).iloc[j])
    if not a > 0:
        return None
    # 1) سحب السيولة: أبعد طرف بآخر 24 شمعة (6 ساعات)
    win = range(j - 24, j)
    k = min(win, key=lambda i: float(L.iloc[i])) if d == 1 else max(win, key=lambda i: float(H.iloc[i]))
    ext = float(L.iloc[k]) if d == 1 else float(H.iloc[k])
    swept = None
    for name, lv, side in ict_liq(m15, j - 24):
        if side != d:
            continue
        depth = (lv - ext) * d                           # قديش نزل تحت القاع (أو طلع فوق القمة)
        if 0.05 * a <= depth <= 1.5 * a and (float(C.iloc[j]) - lv) * d > 0:
            if swept is None or abs(lv - ext) < abs(swept[1] - ext):
                swept = (name, lv)
    if not swept:
        return None
    # 2) كسر الهيكل (MSS): إغلاق ورا آخر قمة (أو قاع) قبل السحب، بشمعة اندفاع
    pre = range(max(0, k - 8), k)
    sh = max(float(H.iloc[i]) for i in pre) if d == 1 else min(float(L.iloc[i]) for i in pre)
    mss = next((m for m in range(k + 1, j) if (float(C.iloc[m]) - sh) * d > 0), None)
    if mss is None:
        return None
    if max(abs(float(C.iloc[m]) - float(O.iloc[m])) for m in range(k, mss + 1)) < 0.8 * a:
        return None                                      # ما في اندفاع حقيقي
    # 3) مناطق الدخول من موجة الاندفاع: FVG، وOB (آخر شمعة عكسية قبل الكسر). كل وحدة ما انكسرت بإغلاق
    zones = []
    for i in range(min(mss + 1, j - 1), k + 1, -1):
        if d == 1 and float(L.iloc[i]) - float(H.iloc[i - 2]) >= 0.2 * a:
            zones.append(("FVG", float(H.iloc[i - 2]), float(L.iloc[i]), i))
            break
        if d == -1 and float(L.iloc[i - 2]) - float(H.iloc[i]) >= 0.2 * a:
            zones.append(("FVG", float(H.iloc[i]), float(L.iloc[i - 2]), i))
            break
    for i in range(mss - 1, k - 1, -1):
        if (float(C.iloc[i]) - float(O.iloc[i])) * d < 0:
            zones.append(("OB", float(L.iloc[i]), float(H.iloc[i]), mss))
            break
    hit = None
    for name, bot, top, gi in zones:
        after = C.iloc[gi + 1:j + 1]
        if j <= gi or (d == 1 and (after < bot).any()) or (d == -1 and (after > top).any()):
            continue
        # 4) الدخول: آخر شمعة رجعت لمست المنطقة وسكّرت باتجاهنا
        if d == 1:
            ok = float(L.iloc[j]) <= top and float(C.iloc[j]) > bot and float(C.iloc[j]) >= float(O.iloc[j])
        else:
            ok = float(H.iloc[j]) >= bot and float(C.iloc[j]) < top and float(C.iloc[j]) <= float(O.iloc[j])
        if ok:
            hit = (name, bot, top)
            break
    if not hit:
        return None
    # 5) خصم/غلاء: السعر رجع نص الموجة على الأقل (من ذيل السحب لأبعد نقطة بعد الكسر)
    far = float(H.iloc[k:j + 1].max()) if d == 1 else float(L.iloc[k:j + 1].min())
    leg = abs(far - ext)
    if leg <= 0 or abs(far - price) / leg < disc:
        return None
    sl = ext - d * 0.2 * a
    sd = max(abs(price - sl), 3.0)
    if sd > 3 * a:
        return None
    return {"dir": d, "entry": price, "sl": price - d * sd, "tp1": price + d * sd,
            "tp": price + d * 2 * sd, "risk": sd, "kz": kz,
            "ict_txt": f"سحب {swept[0]} ({swept[1]:.2f}) ← كسر هيكل ← رجوع لـ{hit[0]} {hit[1]:.2f}-{hit[2]:.2f}"}


def ict_text(m15, price, hi_dirs):
    """شرح الوضع الحالي حسب ICT (للأمر /ict)"""
    now = pd.Timestamp.now(tz="UTC")
    kz = ict_kz(now)
    bias = [x for x in hi_dirs if x]
    b = nm(bias[0]) if bias and len(set(bias)) == 1 else "مو واضح (D1 وH4 مختلفين أو محايدين)"
    L = ["🎯 نموذج ICT", f"💰 السعر: {price:.2f}",
         f"🧭 الاتجاه الكبير (D1/H4): {b}",
         f"⏰ Kill Zone: {('شغالة الآن — جلسة ' + kz) if kz else 'لا (لندن 08-11 ونيويورك 13-17 بتوقيت ألمانيا تقريباً)'}",
         "", "💧 مستويات السيولة:"]
    rec = m15.iloc[-17:]
    for name, lv, side in ict_liq(m15, len(m15) - 17):
        hit = float(rec["Low"].min()) < lv if side == 1 else float(rec["High"].max()) > lv
        L.append(f"{'🔻' if side == 1 else '🔺'} {name}: {lv:.2f}"
                 f"{' ✅ انسحبت بآخر 4 ساعات' if hit else ''}")
    L += ["", "الفكرة: بنستنى السعر يسحب سيولة عكس الاتجاه الكبير، يكسر الهيكل باندفاع، "
              "وبعدين يرجع للـFVG ← هون الدخول."]
    return "\n".join(L)


def sim_r(raw, i, d, entry, sl, tp1, tp, maxbars, tr=None):
    """بترجع (R الحقيقي، رقم شمعة الخروج). افتراضياً حسب إعداد الوقف المتحرك الحالي."""
    return sim_trade(raw, i, d, entry, sl, tp1, tp, maxbars, trail["on"] if tr is None else tr)


def _bt_pass(raw, step_fn, maxbars, slots):
    """يمشي على الشموع بجلسة لندن+نيويورك، وما بيفتح أكتر من slots صفقات بنفس الوقت (متل البوت الحقيقي)."""
    idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
    out, last_i, busy = {}, {}, {}
    for i in range(250, len(raw) - 2):
        if not (SESSION[0] <= idx[i].hour < SESSION[1]):
            continue
        try:
            sigs = step_fn(raw, i)
        except Exception:
            continue
        for key, s, mb in sigs:
            if not s:
                continue
            li = last_i.setdefault(key, {1: -99, -1: -99})
            if i - li[s["dir"]] < 4:
                continue
            for k2, sl_ in slots.get(key, [(key, 1)]):
                b = busy.setdefault(k2, [])
                b[:] = [x for x in b if x > i]
                if len(b) >= sl_:
                    continue
                risk = abs(s["entry"] - s["sl"])
                R, j = sim_r(raw, i, s["dir"], s["entry"], s["sl"], s["tp1"], s["tp"], mb)
                b.append(j)
                out.setdefault(k2, []).append(R - SPREAD / risk)
            li[s["dir"]] = i
    return out


def run_scalp_bt(cid):
    """مقارنة نسخ السكالب (والنطاق) على آخر ~60 يوم، بعد السبريد، صفقة وحدة بنفس الوقت."""
    try:
        reply(cid, "⏳ اختبار نسخ السكالب (M15 + M5) والنطاق على آخر ~60 يوم. ممكن ياخد 5-10 دقائق...")
        variants = [("base", "e", 1.2), ("pin", "ep", 1.2), ("e15", "e", 1.5), ("pin15", "ep", 1.5), ("loose", "ep", 2.0)]

        pre = {}

        def step15(raw, i):
            if "h1" not in pre:                       # الفريمات الكبيرة مرة وحدة بدل كل شمعة (أسرع بكتير)
                pre["h1"] = raw.resample("1h").agg(OHLC).dropna()
                pre["h4"] = raw.resample("4h").agg(OHLC).dropna()
            w = raw.iloc[max(0, i - 300):i + 1].copy()
            o = float(w["Open"].iloc[-1])
            for k in ("Open", "High", "Low", "Close"):
                w.iloc[-1, w.columns.get_loc(k)] = o
            t_i = raw.index[i]
            def upto(big, fr, n):                     # الشموع المكتملة + الشمعة الحالية من شموع M15 لحد هلأ (بدون نظر للمستقبل)
                st = t_i.floor(fr)
                done = big[big.index < st].iloc[-n:]
                cur = w[w.index >= st].resample(fr).agg(OHLC).dropna()
                return pd.concat([done, cur])
            h1, h4 = upto(pre["h1"], "1h", 300), upto(pre["h4"], "4h", 120)
            sigs = [(v, scalp_eval(w, h1, o, trig=t, emad=e), 16) for v, t, e in variants]
            if len(h4) >= 60:
                sigs.append(("trend", trend_eval(w, h1, o, [trend(h4)]), 16))
                sigs.append(("brt", brt_eval(w, h1, o, [trend(h4)]), 16))
                sigs.append(("brt_x", brt_eval(w, h1, o, [trend(h4)], ext=1.5), 16))
                sigs.append(("ict", ict_eval(w, h1, o, [trend(h4)]), 16))
                sigs.append(("ict_x", ict_eval(w, h1, o, [trend(h4)], disc=0.0), 16))
            if len(h4) >= 60 and trend(h4) == 0:
                for v, L in (("range", False), ("range_l", True)):
                    sigs.append((v, range_eval(h1, w, o, lo_=L), 32))
            return sigs

        raw = get_raw("15m", "60d")
        days15 = max((raw.index[-1] - raw.index[0]).days, 1)
        slots = {v: [(v, 1)] for v, _, _ in variants}
        slots["base"] = [("base", 1), ("base2", 2)]       # نفس الشروط بس صفقتين بنفس الوقت
        r15 = _bt_pass(raw, step15, 16, slots)
        reply(cid, "⏳ خلص M15، هلأ عم يختبر M5...")

        def step5(raw, i):
            w = raw.iloc[max(0, i - 900):i + 1].copy()
            o = float(w["Open"].iloc[-1])
            for k in ("Open", "High", "Low", "Close"):
                w.iloc[-1, w.columns.get_loc(k)] = o
            m15 = w.resample("15min").agg(OHLC).dropna()
            return [("m5", scalp_eval(w, m15, o, trig="e", emad=1.2, sdmin=1.5), 48),
                    ("m5p", scalp_eval(w, m15, o, trig="ep", emad=1.2, sdmin=1.5), 48)]

        r5, days5 = {}, 1
        try:
            raw5 = get_raw("5m", "60d")
            days5 = max((raw5.index[-1] - raw5.index[0]).days, 1)
            r5 = _bt_pass(raw5, step5, 48, {})
            del raw5
        except Exception as e:
            r5 = {"err": str(e)[:100]}

        names = [("base", "القديم (ابتلاع، EMA 1.2)", days15), ("base2", "القديم + صفقتين بنفس الوقت", days15),
                 ("pin", "ابتلاع أو Pin Bar، EMA 1.2", days15), ("e15", "الحالي ✔️ (ابتلاع، EMA 1.5)", days15),
                 ("pin15", "ابتلاع أو Pin Bar، EMA 1.5", days15), ("loose", "الأخف (Pin Bar، EMA 2.0)", days15),
                 ("m5", "M5 ابتلاع (اتجاه M15)", days5), ("m5p", "M5 ابتلاع أو Pin Bar", days5),
                 ("trend", "📈 مع الترند (رجوع EMA21)", days15),
                 ("brt", "🔁 اختراق وإعادة اختبار (الحالي)", days15),
                 ("brt_x", "🔁 اختراق + فلتر ملاحقة 1.5×ATR", days15),
                 ("ict", "🎯 ICT (الحالي: بمنطقة خصم/غلاء)", days15),
                 ("ict_x", "🎯 ICT بدون شرط الخصم/الغلاء", days15),
                 ("range", "🔄 النطاق الحالي", days15), ("range_l", "🔄 النطاق الأخف", days15)]
        L = [f"📊 مقارنة النسخ (بعد سبريد {SPREAD}$، جلسة لندن+نيويورك)",
             f"بعد الهدف 1: {'📈 وقف متحرك' if trail['on'] else '⚪ وقف ثابت عند الدخول'} (حسب الإعداد الحالي)"]
        allr = {**r15, **{k: v for k, v in r5.items() if k != "err"}}
        for k, title, dd in names:
            r = allr.get(k, [])
            h = len(r) // 2
            ok = bool(h and stats(r[:h])["avg"] > 0 and stats(r[h:])["avg"] > 0)
            L += ["", f"{'✅' if ok else '❌'} {title}",
                  f"{line(r)} | ~{len(r) / dd * 7:.1f}/أسبوع"]
            if h:
                L.append(f"   نص1 {stats(r[:h])['avg']:+.2f}R | نص2 {stats(r[h:])['avg']:+.2f}R")
        if "err" in r5:
            L.append(f"\n⚠️ M5 ما اشتغل: {r5['err']}")
        L += ["", "✅ = ربحان بالنصّين. ابعت الصورة لـ Claude ليختار ويفعّل الأحسن."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"❌ فشل الاختبار: {e}")
    finally:
        bt["running"] = False


def scalp_persist():
    """بيحفظ صفقة السكالب المفتوحة بالسجل المثبت، حتى ما ينساها البوت إذا أعاد التشغيل"""
    try:
        journal_load()
        s = scalp["sig"]
        journal["db"]["scalp_open"] = None if not s else {
            "sig": {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in s.items()},
            "kind": scalp.get("kind", "scalp"), "be": scalp["be"], "best": scalp.get("best"),
            "t0": scalp["t0"].isoformat(), "t_orig": scalp["t_orig"].isoformat()}
        journal_save()
    except Exception as e:
        print(f"[scalp] persist error: {e}", flush=True)


def scalp_restore():
    try:
        journal_load()
        o = journal["db"].get("scalp_open")
        if not o:
            return
        t_orig = pd.Timestamp(o["t_orig"])
        if pd.Timestamp.now(tz="UTC") - t_orig > pd.Timedelta(hours=4):
            return
        scalp.update(sig=o["sig"], kind=o["kind"], be=o["be"], t0=pd.Timestamp(o["t0"]), t_orig=t_orig,
                     best=o.get("best"))
        s = o["sig"]
        send(f"♻️ البوت تذكّر صفقته المفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {s['entry']:.2f}"
             f" | الوقف {s['sl']:.2f} | الهدف {s['tp']:.2f}")
    except Exception as e:
        print(f"[scalp] restore error: {e}", flush=True)


def scalp_step():
    sl_ = lambda: (scalp["sig"] or {}).get("sl")
    before = (id(scalp["sig"]), scalp["be"], sl_())
    _scalp_step()
    if (id(scalp["sig"]), scalp["be"], sl_()) != before:
        scalp_persist()


def _scalp_step():
    m15, h1 = snap.get("m15"), snap.get("h1")
    if m15 is None:
        return
    if not scalp["sig"] and not (scalp["on"] or ict_mode["on"] or brt_mode["on"]
                                 or trend_mode["on"] or loose["on"]):
        return
    now = pd.Timestamp.now(tz="UTC")
    s = scalp["sig"]
    if s:
        if now - scalp["t_orig"] > pd.Timedelta(hours=4):
            send("⌛ انتهت صلاحية صفقة السكالب (4 ساعات).")
            journal_add(scalp.get("kind", "scalp"), s["dir"], s["entry"], "exp", mtm(s))
            scalp.update(sig=None, best=None)
        else:
            bars = m15[m15.index > scalp["t0"]]
            if not bars.empty:
                hi, lo, d = float(bars["High"].max()), float(bars["Low"].min()), s["dir"]
                if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
                    res, rv = exit_res(s, scalp["be"])
                    send(exit_msg(res, rv, "⚡ السكالب: "))
                    journal_add(scalp.get("kind", "scalp"), d, s["entry"], res, rv)
                    scalp.update(sig=None, best=None)
                elif (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
                    rv = round(abs(s["tp"] - s["entry"]) / max(risk_of(s), 1e-9), 2)
                    send(f"⚡🎯 السكالب: تحقق الهدف 2 ({rv:+.1f}R) ✅")
                    journal_add(scalp.get("kind", "scalp"), d, s["entry"], "tp", rv)
                    scalp.update(sig=None, best=None)
                elif not scalp["be"] and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
                    s["sl"] = s["entry"]
                    scalp.update(be=True, t0=now, best=hi if d == 1 else lo)
                    send(f"⚡🔔 السكالب: وصل الهدف 1 ({s['tp1']:.2f}). انقل الوقف إلى {s['entry']:.2f}."
                         + ("\n📈 الوقف المتحرك شغال." if trail["on"] else ""))
                else:
                    trail_live(scalp, s, bars, "⚡ السكالب: ")
        return
    bar = m15.index[-2]
    if bar == scalp["bar"]:
        return
    scalp["bar"] = bar
    if now - bar > pd.Timedelta(minutes=45):          # بيانات ياهو متأخرة ~10-15 دقيقة
        return
    if not live_ok(now):
        return
    if news_block(now):                               # خبر قوي قريب: لا صفقات سكالب جديدة
        return
    px = float(m15["Close"].iloc[-1])
    r, kind = None, "scalp"
    if ict_mode["on"]:
        r, kind = ict_eval(m15, h1, px, snap.get("t_hi", [])), "ict"
    if not r and scalp["on"]:
        r, kind = scalp_eval(m15, h1, px, lo_=False), "scalp"
    if not r and loose["on"]:
        r, kind = scalp_eval(m15, h1, px, lo_=True), "light"
    if not r and trend_mode["on"]:
        r, kind = trend_eval(m15, h1, px, snap.get("t_hi", [])), "trend"
    if not r and brt_mode["on"]:
        r, kind = brt_eval(m15, h1, px, snap.get("t_hi", [])), "brt"
    if r and active["sig"] and active["sig"]["dir"] == r["dir"]:
        print(f"[scalp] skip {kind}: توصية {active.get('kind')} مفتوحة بنفس الاتجاه", flush=True)
        r = None                                      # لا تضاعف المخاطرة على نفس الحركة
    if r:
        side = "شراء 🟢" if r["dir"] == 1 else "بيع 🔴"
        title = {"light": "🟡 صفقة خفيفة (شروط أخف)", "trend": "📈 صفقة مع الترند (رجوع لـ EMA21)",
                 "brt": "🔁 صفقة اختراق وإعادة اختبار",
                 "ict": f"🎯 صفقة ICT — جلسة {r.get('kz', '')}"}.get(
            kind, "⚡ صفقة سريعة (سكالب)")
        send(f"{title} — {side}\n" + (f"📝 {r['ict_txt']}\n" if kind == "ict" else "") + f"🎯 الدخول: {r['entry']:.2f}\n🛑 الوقف: {r['sl']:.2f}\n"
             f"✅ الهدف 1 (انقل الوقف للتعادل): {r['tp1']:.2f}\n💰 الهدف 2: {r['tp']:.2f}\n"
             f"{dist_line(r)}\n⚠️ صفقة قصيرة (حتى 4 ساعات)، حجم صغير.")
        r.setdefault("sl0", r["sl"])
        scalp.update(sig=r, t0=now, t_orig=now, be=False, kind=kind, best=None)


# ================= ₿ توصيات البتكوين (منفصلة عن الذهب، شغالة 24/7 حتى بالويكند) =================
# الفكرة: مع الترند بس. ترند H4 + فوق/تحت EMA200 على H1 ← السعر يرجع لـEMA21 ← شمعة H1 تسكر وتكسر
# قمة/قاع الشمعة اللي قبلها. الوقف ورا آخر قاع/قمة، الهدف 1 = 1R (نقل الوقف للدخول)، الهدف 2 = 2R.
# التشغيل والإيقاف: /btc_on و /btc_off (بينحفظ بالسجل المثبت فبيضل حتى بعد إعادة التشغيل).
BTC_CB = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
BTC_COST = float(os.getenv("BTC_COST", "0.0004"))   # سبريد/عمولة تقريبية كنسبة من السعر (للاختبار)
BTC_MAXBARS = 48                                    # أقصى مدة للصفقة: 48 ساعة
BTC_COOL = 4 * 3600                                 # 4 ساعات راحة بعد كل صفقة
# مطفي 31-12-2026: /oldbt (2019-2025) 1446 صفقة، -0.02R، خسران بالنصّين
btc = {"on": os.getenv("BTC_ON", "0") == "1", "sig": None, "be": False, "t0": None, "t_open": None,
       "last_bar": None, "last_exit": 0, "src": "", "loaded": False,
       "smc": os.getenv("BTC_SMC", "0") == "1",       # فلتر SMC (متوقف لحد ما ينجح /btcsmcbt)
       "smce": os.getenv("BTC_SMCE", "0") == "1"}     # دخول SMC (متوقف لحد ما ينجح /btcsmcbt)
btc_bt = {"running": False}
_btc_cache = {}
_btc_lock = threading.Lock()


def btc_coinbase(gran, n):
    """شموع BTC-USD من Coinbase (مجاني وبدون مفتاح، 300 شمعة بالطلب)"""
    end = pd.Timestamp.now(tz="UTC").floor("min")
    out = []
    while sum(len(x) for x in out) < n:
        start = end - pd.Timedelta(seconds=gran * 300)
        j = requests.get(BTC_CB, params={"granularity": gran, "start": start.isoformat(),
                                         "end": end.isoformat()},
                         headers={"User-Agent": "gold-bot"}, timeout=20).json()
        if not isinstance(j, list):
            raise RuntimeError(str(j)[:150])
        if not j:
            break
        out.append(pd.DataFrame(j, columns=["t", "Low", "High", "Open", "Close", "V"]))
        end = start
        if len(out) > 1:
            time.sleep(0.25)                        # احترام حد الطلبات
    df = pd.concat(out).drop_duplicates("t")
    df.index = pd.to_datetime(df["t"], unit="s", utc=True)
    return df[["Open", "High", "Low", "Close"]].astype(float).sort_index()


def btc_yahoo(gran, n):
    import yfinance as yf
    if gran == 86400:
        interval, period = "1d", "5y"
    else:
        interval, period = ("1h", "720d" if n > 1400 else "60d") if gran == 3600 else ("15m", "60d")
    df = yf.download("BTC-USD", interval=interval, period=period, progress=False,
                     auto_adjust=True, timeout=20)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    return df.tail(n)


def btc_get(gran, n, ttl=0):
    """شموع مسكّرة بس (منشيل الشمعة اللي لسا ما سكرت)"""
    k = (gran, n)
    with _btc_lock:
        if ttl and k in _btc_cache and time.time() - _btc_cache[k][0] < ttl:
            return _btc_cache[k][1]
        df = None
        for src, fn in (("Coinbase", btc_coinbase), ("Yahoo", btc_yahoo)):
            try:
                df = fn(gran, n)
                if len(df) >= min(n, 250) * 0.8:
                    btc["src"] = src
                    break
            except Exception as e:
                print(f"[btc] {src} {gran}: {e}", flush=True)
            df = None
        if df is None:
            raise RuntimeError("no BTC data")
        now = pd.Timestamp.now(tz="UTC")
        df = df[df.index + pd.Timedelta(seconds=gran) <= now]
        _btc_cache[k] = (time.time(), df)
        return df


def btc_prep(h1):
    """كل المؤشرات مرة وحدة (للتحليل الحي وللاختبار)"""
    c = h1["Close"]
    h4 = h1.resample("4h").agg(OHLC).dropna()
    c4 = h4["Close"]
    e21_4, e50_4 = ema(c4, 21), ema(c4, 50)
    t4 = pd.Series(np.where((c4 > e50_4) & (e21_4 > e50_4), 1,
                            np.where((c4 < e50_4) & (e21_4 < e50_4), -1, 0)), index=h4.index)
    t4 = t4.shift(1).reindex(h1.index, method="ffill").fillna(0)   # بس شموع H4 المسكّرة (بلا نظر للمستقبل)
    return {"o": h1["Open"].values, "h": h1["High"].values, "l": h1["Low"].values, "c": c.values,
            "e21": ema(c, 21).values, "e50": ema(c, 50).values, "e200": ema(c, 200).values,
            "a": atr(h1).values, "rsi": rsi(c).values, "t4": t4.values, "idx": h1.index}


def btc_eval(X, i):
    """إشارة على الشمعة i (مسكّرة) أو None"""
    if i < 250:
        return None
    o, h, l, c, a = X["o"], X["h"], X["l"], X["c"], X["a"][i]
    e21, r = X["e21"][i], X["rsi"][i]
    for d in (1, -1):
        if X["t4"][i] != d:
            continue
        if (c[i] - X["e200"][i]) * d <= 0 or (e21 - X["e50"][i]) * d <= 0:
            continue
        if d == 1:
            touch = l[i - 2:i + 1].min() <= e21 + 0.2 * a
            trig = c[i] > e21 and c[i] > o[i] and c[i] > h[i - 1] and 45 <= r <= 70
            stop = l[i - 4:i + 1].min() - 0.3 * a
        else:
            touch = h[i - 2:i + 1].max() >= e21 - 0.2 * a
            trig = c[i] < e21 and c[i] < o[i] and c[i] < l[i - 1] and 30 <= r <= 55
            stop = h[i - 4:i + 1].max() + 0.3 * a
        if not (touch and trig):
            continue
        entry = c[i]
        risk = max(abs(entry - stop), 0.8 * a)
        if risk > 3 * a:
            return None                                  # وقف كبير كتير، منتجاهل
        return {"dir": d, "entry": entry, "sl": entry - d * risk, "sl0": entry - d * risk,
                "tp1": entry + d * risk, "tp": entry + 2 * d * risk, "risk": risk,
                "t": str(X["idx"][i]), "rsi": r}
    return None


# ---------------- مفاهيم SMC للبتكوين (OB / FVG / سويب / BOS) ----------------
# نفس دوال الذهب بالضبط. فلتر SMC: توصية البتكوين العادية لازم يكون معها مفهوم SMC واحد عالأقل
# وما يكون كسر الهيكل ضعيف. دخول SMC: صفقة إضافية لما السعر يلمس OB/FVG بعد سويب أو كسر قوي.
# الاتنين متوقفين افتراضياً لحد ما ينجحوا بـ /btcsmcbt (≥20 صفقة + ربح بالنصين).
BTC_SMC_WIN = 260                                   # عدد الشموع اللي منمررها لدوال SMC


def btc_smc(df, d, price, a):
    """df = شموع ساعة مسكّرة. دوال الذهب بتعتبر آخر شمعة مفتوحة، فمنكرر آخر شمعة كشمعة وهمية"""
    w = pd.concat([df, df.iloc[-1:]])
    ob = order_block(w, d, price, a)
    fv = fvg(w, d, price, a)
    sw, _ = sweep(w, d, look=20, bars=3)
    bq = bos_quality(w, d)
    bos = bq["state"] if bq else None
    n = int(bool(ob)) + int(bool(fv)) + int(bool(sw)) + int(bos == "strong")
    return {"ob": bool(ob), "fvg": fv, "sw": bool(sw), "bos": bos, "n": n}


def btc_smc_ok(m):
    """فلتر SMC: مفهوم واحد عالأقل + الكسر مو ضعيف"""
    return m["n"] >= 1 and m["bos"] != "weak"


def btc_smc_text(m):
    t = []
    if m["ob"]:
        t.append("أوردر بلوك ✅")
    if m["fvg"]:
        t.append(f"FVG ({m['fvg']}) ✅")
    if m["sw"]:
        t.append("سحب سيولة 💧✅")
    if m["bos"] == "strong":
        t.append("كسر هيكل قوي 🧱✅")
    elif m["bos"] == "weak":
        t.append("كسر هيكل ضعيف ⚠️")
    return "SMC: " + (" + ".join(t) if t else "ما في")


def btc_smc_at(h1, X, i, d, price):
    df = h1.iloc[max(0, i + 1 - BTC_SMC_WIN):i + 1]
    return btc_smc(df, d, price, X["a"][i])


def btc_smc_entry(h1, X, i):
    """دخول SMC: ترند H4 + السعر لمس OB أو FVG + (سويب أو كسر قوي) + شمعة تأكيد"""
    if i < 250:
        return None
    o, h, l, c, a, r = X["o"], X["h"], X["l"], X["c"], X["a"][i], X["rsi"][i]
    for d in (1, -1):
        if X["t4"][i] != d or (c[i] - X["e200"][i]) * d <= 0:
            continue
        if d == 1:
            trig = c[i] > o[i] and c[i] > h[i - 1] and 40 <= r <= 70
            tap, stop = l[i - 2:i + 1].min(), l[i - 4:i + 1].min() - 0.3 * a
        else:
            trig = c[i] < o[i] and c[i] < l[i - 1] and 30 <= r <= 60
            tap, stop = h[i - 2:i + 1].max(), h[i - 4:i + 1].max() + 0.3 * a
        if not trig:
            continue
        m = btc_smc_at(h1, X, i, d, tap)
        if not ((m["ob"] or m["fvg"]) and (m["sw"] or m["bos"] == "strong")):
            continue
        entry = c[i]
        risk = max(abs(entry - stop), 0.8 * a)
        if risk > 3 * a:
            return None
        return {"dir": d, "entry": entry, "sl": entry - d * risk, "sl0": entry - d * risk,
                "tp1": entry + d * risk, "tp": entry + 2 * d * risk, "risk": risk,
                "t": str(X["idx"][i]), "rsi": r, "kind": "smc", "smc": m}
    return None


def run_btcsmc_bt(cid):
    try:
        reply(cid, "⏳ اختبار SMC على البتكوين (سنة، شموع ساعة)... ممكن ياخد كم دقيقة.")
        h1 = btc_get(3600, 24 * 365)
        X = btc_prep(h1)
        n = len(X["c"])
        mid = 250 + (n - 250) // 2

        def base(i):
            return btc_eval(X, i)

        def filt(i):
            s = btc_eval(X, i)
            if s and not btc_smc_ok(btc_smc_at(h1, X, i, s["dir"], s["entry"])):
                return None
            return s

        def combo(i):
            return filt(i) or btc_smc_entry(h1, X, i)

        def run(fn):
            R, i, cool = [], 250, 0
            while i < n - 1:
                s = fn(i) if i >= cool else None
                if s:
                    j, r_ = btc_sim(X, i, s)
                    R.append((i, r_))
                    i, cool = j + 1, j + 1 + 4
                    continue
                i += 1
            return R

        def line(name, R):
            if not R:
                return f"{name}: ما طلعت صفقات", False
            a_ = sum(r for k, r in R if k < mid)
            b_ = sum(r for k, r in R if k >= mid)
            win = sum(1 for _, r in R if r > 0)
            ok = len(R) >= 20 and a_ > 0 and b_ > 0
            return (f"{name}: {len(R)} صفقة | رابحة {100 * win / len(R):.0f}% | "
                    f"المجموع {sum(r for _, r in R):+.1f}R | النص1 {a_:+.1f}R | النص2 {b_:+.1f}R "
                    f"{'✅' if ok else '❌'}"), ok

        l0, _ = line("1) البتكوين الحالي (بدون SMC)", run(base))
        l1, ok1 = line("2) مع فلتر SMC", run(filt))
        l2, ok2 = line("3) فلتر SMC + دخول SMC", run(combo))
        rec = []
        rec.append("✅ فلتر SMC نجح حسب قاعدتك: شغّله /btcsmc_on" if ok1
                   else "❌ فلتر SMC ما نجح: بيضل متوقف.")
        rec.append("✅ دخول SMC نجح حسب قاعدتك: شغّله /btcsmce_on" if ok2
                   else "❌ دخول SMC ما نجح: بيضل متوقف.")
        reply(cid, f"₿ اختبار SMC للبتكوين ({h1.index[0]:%Y-%m-%d} ← {h1.index[-1]:%Y-%m-%d}، {btc['src']})\n"
                   f"(القاعدة: 20 صفقة أو أكتر + ربح بالنصين، بعد السبريد)\n\n{l0}\n{l1}\n{l2}\n\n"
                   + "\n".join(rec))
    except Exception as e:
        reply(cid, f"₿ خطأ باختبار SMC: {e}")
    finally:
        btc_bt["running"] = False


def btc_sim(X, i, s):
    """نتيجة الصفقة على شموع H1 اللي بعد الإشارة (الوقف قبل الهدف إذا انضربوا بنفس الشمعة)"""
    d, sl, be = s["dir"], s["sl"], False
    cost = BTC_COST * s["entry"] / s["risk"]
    n = len(X["c"])
    for j in range(i + 1, min(i + 1 + BTC_MAXBARS, n)):
        hi, lo = X["h"][j], X["l"][j]
        if (lo <= sl) if d == 1 else (hi >= sl):
            return j, (0.0 if be else -1.0) - cost
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            return j, 2.0 - cost
        if not be and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            be, sl = True, s["entry"]
    j = min(i + BTC_MAXBARS, n - 1)
    return j, (X["c"][j] - s["entry"]) * d / s["risk"] - cost


def run_btc_bt(cid):
    try:
        reply(cid, "⏳ اختبار البتكوين على آخر سنة (شموع ساعة)... ممكن ياخد دقيقة.")
        h1 = btc_get(3600, 24 * 365)
        X = btc_prep(h1)
        R, i, n, cool = [], 250, len(X["c"]), 0
        while i < n - 1:
            s = btc_eval(X, i) if i >= cool else None
            if s:
                j, r_ = btc_sim(X, i, s)
                R.append((i, r_))
                i, cool = j + 1, j + 1 + 4
                continue
            i += 1
        if not R:
            reply(cid, "₿ ما طلعت ولا صفقة بالاختبار.")
            return
        mid = 250 + (n - 250) // 2
        h1_r = [r for k, r in R if k < mid]
        h2_r = [r for k, r in R if k >= mid]
        win = sum(1 for _, r in R if r > 0)
        tot = sum(r for _, r in R)
        ok = len(R) >= 20 and sum(h1_r) > 0 and sum(h2_r) > 0
        reply(cid, f"₿ نتيجة اختبار البتكوين ({h1.index[0]:%Y-%m-%d} ← {h1.index[-1]:%Y-%m-%d}، {btc['src']})\n"
                   f"الصفقات: {len(R)} | الرابحة: {win} ({100 * win / len(R):.0f}%)\n"
                   f"المجموع: {tot:+.1f}R | المتوسط: {tot / len(R):+.2f}R (بعد السبريد)\n"
                   f"النص الأول: {len(h1_r)} صفقة {sum(h1_r):+.1f}R\n"
                   f"النص التاني: {len(h2_r)} صفقة {sum(h2_r):+.1f}R\n\n"
                   + ("✅ ناجح حسب قاعدتك (20 صفقة أو أكتر + ربح بالنصين). خليه شغال."
                      if ok else "❌ ما نجح حسب قاعدتك (لازم 20 صفقة أو أكتر + ربح بالنصين). الأفضل: /btc_off"))
    except Exception as e:
        reply(cid, f"₿ خطأ بالاختبار: {e}")
    finally:
        btc_bt["running"] = False


def btc_fmt(p):
    return f"{p:,.0f}"


def btc_persist():
    try:
        journal_load()
        s = btc["sig"]
        b = journal["db"].setdefault("btc", {})
        b["on"] = btc["on"]
        b["smc"], b["smce"] = btc["smc"], btc["smce"]
        b["open"] = None if not s else {
            "sig": {k: (int(s[k]) if k == "dir" else float(s[k]))
                    for k in ("dir", "entry", "sl", "sl0", "tp1", "tp", "risk")},
            "be": btc["be"], "t0": str(btc["t0"]), "t_open": str(btc["t_open"])}
        journal_save()
    except Exception as e:
        print(f"[btc] persist error: {e}", flush=True)


def btc_restore():
    try:
        journal_load()
        b = journal["db"].get("btc") or {}
        if "on" in b:
            btc["on"] = bool(b["on"])
        for k in ("smc", "smce"):
            if k in b:
                btc[k] = bool(b[k])
        o = b.get("open")
        if o:
            t_open = pd.Timestamp(o.get("t_open") or o["t0"])
            if pd.Timestamp.now(tz="UTC") - t_open < pd.Timedelta(hours=BTC_MAXBARS):
                btc.update(sig=o["sig"], be=o["be"], t0=pd.Timestamp(o["t0"]), t_open=t_open)
    except Exception as e:
        print(f"[btc] restore error: {e}", flush=True)
    btc["loaded"] = True


def btc_record(res, rv):
    try:
        b = journal["db"].setdefault("btc", {})
        st = b.setdefault("st", {"tp": 0, "tr": 0, "sl": 0, "be": 0, "exp": 0, "R": 0.0})
        st[res] = st.get(res, 0) + 1
        st["R"] = round(st.get("R", 0.0) + rv, 2)
    except Exception as e:
        print(f"[btc] record error: {e}", flush=True)


def btc_close(res, rv, text):
    send(f"₿ {text}")
    btc_record(res, rv)
    btc.update(sig=None, be=False, t0=None, t_open=None, last_exit=time.time())
    btc_persist()


def btc_track():
    s = btc["sig"]
    if not s:
        return
    now = pd.Timestamp.now(tz="UTC")
    m = btc_get(900, 300)
    bars = m[m.index > btc["t0"]]
    p = float(m["Close"].iloc[-1])
    d = s["dir"]
    for _, b in bars.iterrows():
        hi, lo = float(b["High"]), float(b["Low"])
        if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
            if btc["be"]:
                btc_close("be", 0.0, "⚪ صفقة البتكوين طلعت عالتعادل (الوقف عند الدخول).")
            else:
                btc_close("sl", -1.0, f"🛑 صفقة البتكوين ضربت الوقف عند {btc_fmt(s['sl'])}.")
            return
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            btc_close("tp", 2.0, f"🎯 صفقة البتكوين حققت الهدف النهائي {btc_fmt(s['tp'])}! ربح 2R ✅")
            return
        if not btc["be"] and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            btc["be"], s["sl"] = True, s["entry"]
            btc_persist()
            send(f"₿ 🔔 البتكوين وصل الهدف 1 ({btc_fmt(s['tp1'])}). انقل الوقف للدخول {btc_fmt(s['entry'])}.")
    if now - btc["t_open"] > pd.Timedelta(hours=BTC_MAXBARS):
        rv = round((p - s["entry"]) * d / s["risk"], 2)
        btc_close("exp", rv, f"⌛ انتهت مدة صفقة البتكوين (48 ساعة). السعر {btc_fmt(p)} ({rv:+.1f}R). سكّرها إذا لسا فاتحها.")
        return
    if not bars.empty:
        btc["t0"] = bars.index[-1]               # الشموع اللي انفحصت ما منرجع نفحصها


def btc_signal_text(s):
    d = s["dir"]
    side = "شراء 🟢" if d == 1 else "بيع 🔴"
    return (f"₿ توصية بتكوين جديدة — {side}\n"
            f"الدخول: {btc_fmt(s['entry'])}\n"
            f"الوقف: {btc_fmt(s['sl'])} ({btc_fmt(s['risk'])} $)\n"
            f"الهدف 1: {btc_fmt(s['tp1'])} (بعده انقل الوقف للدخول)\n"
            f"الهدف 2: {btc_fmt(s['tp'])}\n"
            + (f"السبب: دخول SMC 🧩 — ترند {'صاعد' if d == 1 else 'هابط'} على H4 + لمس OB/FVG بعد سحب سيولة أو كسر قوي + شمعة تأكيد\n"
               if s.get("kind") == "smc" else
               f"السبب: ترند {'صاعد' if d == 1 else 'هابط'} على H4 + رجوع لـEMA21 على الساعة + كسر "
               f"{'قمة' if d == 1 else 'قاع'} الشمعة اللي قبلها\n")
            + (f"🧩 {btc_smc_text(s['smc'])}\n" if s.get("smc") else "")
            +
            f"المدة: لحد 48 ساعة | السعر من {btc['src'] or 'Coinbase'} (منصتك ممكن تفرق شوي)\n"
            "⚠️ البتكوين متقلب كتير: حجم صغير ورافعة قليلة.\n"
            "لإيقاف توصيات البتكوين: /btc_off")


def btc_step():
    if not btc["loaded"]:
        btc_restore()
    if not btc["on"]:
        return
    btc_track()
    if btc["sig"] or time.time() - btc["last_exit"] < BTC_COOL:
        return
    h1 = btc_get(3600, 1200, ttl=240)
    if h1.empty or h1.index[-1] == btc["last_bar"]:
        return                                           # منحلل بس لما تسكر شمعة ساعة جديدة
    btc["last_bar"] = h1.index[-1]
    X = btc_prep(h1)
    i = len(X["c"]) - 1
    s = btc_eval(X, i)
    if s:
        try:
            s["smc"] = btc_smc_at(h1, X, i, s["dir"], s["entry"])
        except Exception as e:
            print(f"[btc] smc error: {e}", flush=True)
        if btc["smc"] and s.get("smc") and not btc_smc_ok(s["smc"]):
            print(f"[btc] signal skipped by SMC filter: {s['smc']}", flush=True)
            s = None
    if not s and btc["smce"]:
        s = btc_smc_entry(h1, X, i)
    if not s:
        return
    now = pd.Timestamp.now(tz="UTC")
    btc.update(sig=s, be=False, t0=now, t_open=now)
    send(btc_signal_text(s))
    btc_persist()


def btc_loop():
    time.sleep(30)
    while True:
        try:
            btc_step()
        except Exception as e:
            print(f"[btc] error: {e}", flush=True)
        try:
            bf_step()
        except Exception as e:
            print(f"[btcf] error: {e}", flush=True)
        try:
            bh_step()
        except Exception as e:
            print(f"[btch] error: {e}", flush=True)
        try:
            b30_step()
        except Exception as e:
            print(f"[btc30] error: {e}", flush=True)
        try:
            nb_step()
        except Exception as e:
            print(f"[nb] error: {e}", flush=True)
        try:
            srb_step()
        except Exception as e:
            print(f"[srb] error: {e}", flush=True)
        try:
            sms_step("smb")
        except Exception as e:
            print(f"[sms] btc: {e}", flush=True)
        try:
            ba_step()
        except Exception as e:
            print(f"[btca] error: {e}", flush=True)
        try:
            d1_step()
        except Exception as e:
            print(f"[d1] error: {e}", flush=True)
        time.sleep(CHECK_EVERY)


def btc_status():
    L = [f"₿ توصيات البتكوين: {'شغالة ✅' if btc['on'] else 'متوقفة ⏸️'}"]
    try:
        h1 = btc_get(3600, 1200, ttl=240)
        X = btc_prep(h1)
        t = {1: "صاعد 📈", -1: "هابط 📉", 0: "ما في ترند واضح ↔️"}[int(X["t4"][-1])]
        L.append(f"السعر: {btc_fmt(X['c'][-1])} | ترند H4: {t}")
    except Exception as e:
        L.append(f"ما قدرت جيب السعر: {e}")
    s = btc["sig"]
    L.append(f"صفقة مفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {btc_fmt(s['entry'])} | الوقف {btc_fmt(s['sl'])}"
             f" | الهدف {btc_fmt(s['tp'])}" if s else "لا صفقة مفتوحة")
    st = (journal["db"].get("btc") or {}).get("st")
    if st:
        n = sum(st.get(k, 0) for k in ("tp", "tr", "sl", "be", "exp"))
        if n:
            L.append(f"النتائج: {n} صفقة | 🎯{st['tp']} 🛑{st['sl']} ⚪{st['be']} ⌛{st['exp']} | المجموع {st['R']:+.1f}R")
    L.append(f"🧩 فلتر SMC: {'شغال ✅' if btc['smc'] else 'متوقف ⏸️'} | دخول SMC: {'شغال ✅' if btc['smce'] else 'متوقف ⏸️'}")
    L.append("/btc_on تشغيل | /btc_off إيقاف | /btcbt اختبار على سنة | /btcsmcbt اختبار SMC")
    return "\n".join(L)


# ===================== البتكوين السريع ⚡₿ (M15) =====================
# ترند على شموع الساعة + دخول على ربع الساعة بعد رجوع لـEMA20 + كسر قمة/قاع الشمعة اللي قبلها.
# أهداف أقرب (1R ثم 1.5R) ومدة قصيرة (لحد 6 ساعات). متوقف افتراضياً لحد ما ينجح /btcfbt.
BF_MAXBARS = 24                                     # 24 شمعة M15 = 6 ساعات
BF_COOL = 3600                                      # ساعة راحة بعد كل صفقة
BF_TP = 1.5
BF_DAYS = int(os.getenv("BTCF_DAYS", "180"))
bf = {"on": os.getenv("BTCF_ON", "0") == "1", "sig": None, "be": False, "t0": None, "t_open": None,
      "last_bar": None, "last_exit": 0, "loaded": False}
bf_bt = {"running": False}


def bf_prep(m15):
    c = m15["Close"]
    h1 = m15.resample("1h").agg(OHLC).dropna()
    c1 = h1["Close"]
    e21_1, e50_1 = ema(c1, 21), ema(c1, 50)
    t1 = pd.Series(np.where((c1 > e50_1) & (e21_1 > e50_1), 1,
                            np.where((c1 < e50_1) & (e21_1 < e50_1), -1, 0)), index=h1.index)
    t1 = t1.shift(1).reindex(m15.index, method="ffill").fillna(0)   # بس شموع الساعة المسكّرة
    return {"o": m15["Open"].values, "h": m15["High"].values, "l": m15["Low"].values, "c": c.values,
            "e20": ema(c, 20).values, "e50": ema(c, 50).values,
            "a": atr(m15).values, "rsi": rsi(c).values, "t1": t1.values, "idx": m15.index}


def bf_eval(X, i):
    if i < 300:
        return None
    o, h, l, c, a = X["o"], X["h"], X["l"], X["c"], X["a"][i]
    e20, r = X["e20"][i], X["rsi"][i]
    for d in (1, -1):
        if X["t1"][i] != d or (e20 - X["e50"][i]) * d <= 0:
            continue
        if d == 1:
            touch = l[i - 3:i + 1].min() <= e20 + 0.25 * a
            trig = c[i] > e20 and c[i] > o[i] and c[i] > h[i - 1] and 45 <= r <= 72
            stop = l[i - 4:i + 1].min() - 0.3 * a
        else:
            touch = h[i - 3:i + 1].max() >= e20 - 0.25 * a
            trig = c[i] < e20 and c[i] < o[i] and c[i] < l[i - 1] and 28 <= r <= 55
            stop = h[i - 4:i + 1].max() + 0.3 * a
        if not (touch and trig):
            continue
        entry = c[i]
        risk = max(abs(entry - stop), 0.8 * a)
        if risk > 3 * a:
            return None
        return {"dir": d, "entry": entry, "sl": entry - d * risk, "sl0": entry - d * risk,
                "tp1": entry + d * risk, "tp": entry + BF_TP * d * risk, "risk": risk,
                "t": str(X["idx"][i]), "rsi": r}
    return None


def bf_sim(X, i, s):
    d, sl, be = s["dir"], s["sl"], False
    cost = BTC_COST * s["entry"] / s["risk"]
    n = len(X["c"])
    for j in range(i + 1, min(i + 1 + BF_MAXBARS, n)):
        hi, lo = X["h"][j], X["l"][j]
        if (lo <= sl) if d == 1 else (hi >= sl):
            return j, (0.0 if be else -1.0) - cost
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            return j, BF_TP - cost
        if not be and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            be, sl = True, s["entry"]
    j = min(i + BF_MAXBARS, n - 1)
    return j, (X["c"][j] - s["entry"]) * d / s["risk"] - cost


def run_bf_bt(cid):
    try:
        reply(cid, f"⏳ اختبار البتكوين السريع ⚡ على آخر {BF_DAYS} يوم (شموع 15 دقيقة)... ممكن ياخد 2-3 دقايق.")
        m15 = btc_get(900, 96 * BF_DAYS)
        X = bf_prep(m15)
        R, i, n, cool = [], 300, len(X["c"]), 0
        while i < n - 1:
            s = bf_eval(X, i) if i >= cool else None
            if s:
                j, r_ = bf_sim(X, i, s)
                R.append((i, r_))
                i, cool = j + 1, j + 1 + 4
                continue
            i += 1
        if not R:
            reply(cid, "⚡₿ ما طلعت ولا صفقة بالاختبار.")
            return
        mid = 300 + (n - 300) // 2
        a_ = [r for k, r in R if k < mid]
        b_ = [r for k, r in R if k >= mid]
        win = sum(1 for _, r in R if r > 0)
        tot = sum(r for _, r in R)
        ok = len(R) >= 20 and sum(a_) > 0 and sum(b_) > 0
        reply(cid, f"⚡₿ نتيجة اختبار البتكوين السريع ({m15.index[0]:%Y-%m-%d} ← {m15.index[-1]:%Y-%m-%d}، {btc['src']})\n"
                   f"الصفقات: {len(R)} (≈ {len(R) / max(1, (m15.index[-1] - m15.index[0]).days) * 7:.1f} بالأسبوع)"
                   f" | الرابحة: {win} ({100 * win / len(R):.0f}%)\n"
                   f"المجموع: {tot:+.1f}R | المتوسط: {tot / len(R):+.2f}R (بعد السبريد)\n"
                   f"النص الأول: {len(a_)} صفقة {sum(a_):+.1f}R\n"
                   f"النص التاني: {len(b_)} صفقة {sum(b_):+.1f}R\n\n"
                   + ("✅ ناجح حسب قاعدتك (20 صفقة أو أكتر + ربح بالنصين). شغّله: /btcf_on"
                      if ok else "❌ ما نجح حسب قاعدتك. منخليه متوقف بلا تعديل."))
    except Exception as e:
        reply(cid, f"⚡₿ خطأ بالاختبار: {e}")
    finally:
        bf_bt["running"] = False


def bf_persist():
    try:
        journal_load()
        s = bf["sig"]
        b = journal["db"].setdefault("btcf", {})
        b["on"] = bf["on"]
        b["open"] = None if not s else {
            "sig": {k: (int(s[k]) if k == "dir" else float(s[k]))
                    for k in ("dir", "entry", "sl", "sl0", "tp1", "tp", "risk")},
            "be": bf["be"], "t0": str(bf["t0"]), "t_open": str(bf["t_open"])}
        journal_save()
    except Exception as e:
        print(f"[btcf] persist error: {e}", flush=True)


def bf_restore():
    try:
        journal_load()
        b = journal["db"].get("btcf") or {}
        if "on" in b:
            bf["on"] = bool(b["on"])
        o = b.get("open")
        if o:
            t_open = pd.Timestamp(o.get("t_open") or o["t0"])
            if pd.Timestamp.now(tz="UTC") - t_open < pd.Timedelta(minutes=15 * BF_MAXBARS):
                bf.update(sig=o["sig"], be=o["be"], t0=pd.Timestamp(o["t0"]), t_open=t_open)
    except Exception as e:
        print(f"[btcf] restore error: {e}", flush=True)
    bf["loaded"] = True


def bf_close(res, rv, text):
    send(f"⚡₿ {text}")
    try:
        b = journal["db"].setdefault("btcf", {})
        st = b.setdefault("st", {"tp": 0, "sl": 0, "be": 0, "exp": 0, "R": 0.0})
        st[res] = st.get(res, 0) + 1
        st["R"] = round(st.get("R", 0.0) + rv, 2)
    except Exception as e:
        print(f"[btcf] record error: {e}", flush=True)
    bf.update(sig=None, be=False, t0=None, t_open=None, last_exit=time.time())
    bf_persist()


def bf_track(m):
    s = bf["sig"]
    if not s:
        return
    bars = m[m.index > bf["t0"]]
    p = float(m["Close"].iloc[-1])
    d = s["dir"]
    for _, b in bars.iterrows():
        hi, lo = float(b["High"]), float(b["Low"])
        if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
            if bf["be"]:
                bf_close("be", 0.0, "⚪ صفقة البتكوين السريعة طلعت عالتعادل.")
            else:
                bf_close("sl", -1.0, f"🛑 صفقة البتكوين السريعة ضربت الوقف عند {btc_fmt(s['sl'])}.")
            return
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            bf_close("tp", BF_TP, f"🎯 صفقة البتكوين السريعة حققت الهدف {btc_fmt(s['tp'])}! ربح {BF_TP}R ✅")
            return
        if not bf["be"] and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            bf["be"], s["sl"] = True, s["entry"]
            bf_persist()
            send(f"⚡₿ 🔔 البتكوين السريع وصل الهدف 1 ({btc_fmt(s['tp1'])}). انقل الوقف للدخول {btc_fmt(s['entry'])}.")
    if pd.Timestamp.now(tz="UTC") - bf["t_open"] > pd.Timedelta(minutes=15 * BF_MAXBARS):
        rv = round((p - s["entry"]) * d / s["risk"], 2)
        bf_close("exp", rv, f"⌛ انتهت مدة صفقة البتكوين السريعة (6 ساعات). السعر {btc_fmt(p)} ({rv:+.1f}R). سكّرها إذا لسا فاتحها.")
        return
    if not bars.empty:
        bf["t0"] = bars.index[-1]


def bf_step():
    if not bf["loaded"]:
        bf_restore()
    if not bf["on"]:
        return
    m15 = btc_get(900, 900, ttl=100)
    bf_track(m15)
    if bf["sig"] or time.time() - bf["last_exit"] < BF_COOL:
        return
    if m15.empty or m15.index[-1] == bf["last_bar"]:
        return
    bf["last_bar"] = m15.index[-1]
    X = bf_prep(m15)
    s = bf_eval(X, len(X["c"]) - 1)
    if not s:
        return
    now = pd.Timestamp.now(tz="UTC")
    bf.update(sig=s, be=False, t0=m15.index[-1], t_open=now)
    d = s["dir"]
    send(f"⚡₿ توصية بتكوين سريعة — {'شراء 🟢' if d == 1 else 'بيع 🔴'}\n"
         f"الدخول: {btc_fmt(s['entry'])}\n"
         f"الوقف: {btc_fmt(s['sl'])} ({btc_fmt(s['risk'])} $)\n"
         f"الهدف 1: {btc_fmt(s['tp1'])} (بعده انقل الوقف للدخول)\n"
         f"الهدف 2: {btc_fmt(s['tp'])}\n"
         f"السبب: ترند {'صاعد' if d == 1 else 'هابط'} على الساعة + رجوع لـEMA20 على 15 دقيقة + كسر "
         f"{'قمة' if d == 1 else 'قاع'} الشمعة اللي قبلها\n"
         "المدة: لحد 6 ساعات | ⚠️ حجم صغير.\nلإيقافها: /btcf_off")
    bf_persist()


def bf_status():
    L = [f"⚡₿ البتكوين السريع (M15): {'شغال ✅' if bf['on'] else 'متوقف ⏸️'}"]
    s = bf["sig"]
    L.append(f"صفقة مفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {btc_fmt(s['entry'])} | الوقف {btc_fmt(s['sl'])}"
             f" | الهدف {btc_fmt(s['tp'])}" if s else "لا صفقة مفتوحة")
    st = (journal["db"].get("btcf") or {}).get("st")
    if st:
        n = sum(st.get(k, 0) for k in ("tp", "sl", "be", "exp"))
        if n:
            L.append(f"النتائج: {n} صفقة | 🎯{st['tp']} 🛑{st['sl']} ⚪{st['be']} ⌛{st['exp']} | المجموع {st['R']:+.1f}R")
    L.append("/btcf_on تشغيل | /btcf_off إيقاف | /btcfbt اختبار")
    return "\n".join(L)


# ===================== البتكوين على الساعة ⏱₿ (أسرع من العادي) =====================
# الفكرة: نزلة/طلعة سريعة عكس ترند H4 (مثلاً 4-5 ساعات نزول بترند صاعد) ← شمعة ساعة ترجع
# مع الترند وتكسر قمة/قاع اللي قبلها ← دخول. أهداف أقرب (1R ثم 1.5R) ومدة لحد 12 ساعة.
# متوقف افتراضياً لحد ما ينجح /btchbt (≥20 صفقة + ربح بالنصين)، وإذا فشل بيضل متوقف بلا تعديل.
BH_MAXBARS = 12                                     # 12 ساعة
BH_COOL = 2 * 3600                                  # ساعتين راحة بعد كل صفقة
BH_TP = 1.5
bh = {"on": os.getenv("BTCH_ON", "0") == "1", "sig": None, "be": False, "t0": None, "t_open": None,
      "last_bar": None, "last_exit": 0, "loaded": False}
bh_bt = {"running": False}


def bh_eval(X, i):
    """X من btc_prep (شموع ساعة + ترند H4 المسكّر)"""
    if i < 250:
        return None
    o, h, l, c, a = X["o"], X["h"], X["l"], X["c"], X["a"][i]
    r = X["rsi"][i]
    for d in (1, -1):
        if X["t4"][i] != d or (c[i] - X["e200"][i]) * d <= 0:
            continue
        if d == 1:
            ext = l[i - 5:i + 1].min()
            move = h[i - 8:i].max() - ext                  # قديش نزل بآخر كم ساعة
            fresh = l[i - 3:i + 1].min() <= ext            # القاع صار قريب (آخر 4 ساعات)
            trig = c[i] > o[i] and c[i] > h[i - 1] and 35 <= r <= 62
            stop = ext - 0.2 * a
        else:
            ext = h[i - 5:i + 1].max()
            move = ext - l[i - 8:i].min()
            fresh = h[i - 3:i + 1].max() >= ext
            trig = c[i] < o[i] and c[i] < l[i - 1] and 38 <= r <= 65
            stop = ext + 0.2 * a
        if not (move >= 1.5 * a and fresh and trig):
            continue
        entry = c[i]
        risk = max(abs(entry - stop), 0.6 * a)
        if risk > 2.5 * a:
            return None
        return {"dir": d, "entry": entry, "sl": entry - d * risk, "sl0": entry - d * risk,
                "tp1": entry + d * risk, "tp": entry + BH_TP * d * risk, "risk": risk,
                "t": str(X["idx"][i]), "rsi": r}
    return None


def bh_sim(X, i, s):
    d, sl, be = s["dir"], s["sl"], False
    cost = BTC_COST * s["entry"] / s["risk"]
    n = len(X["c"])
    for j in range(i + 1, min(i + 1 + BH_MAXBARS, n)):
        hi, lo = X["h"][j], X["l"][j]
        if (lo <= sl) if d == 1 else (hi >= sl):
            return j, (0.0 if be else -1.0) - cost
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            return j, BH_TP - cost
        if not be and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            be, sl = True, s["entry"]
    j = min(i + BH_MAXBARS, n - 1)
    return j, (X["c"][j] - s["entry"]) * d / s["risk"] - cost


def run_bh_bt(cid):
    try:
        reply(cid, "⏳ اختبار البتكوين على الساعة ⏱ (آخر سنة)... ممكن ياخد دقيقة.")
        h1 = btc_get(3600, 24 * 365)
        X = btc_prep(h1)
        R, i, n, cool = [], 250, len(X["c"]), 0
        while i < n - 1:
            s = bh_eval(X, i) if i >= cool else None
            if s:
                j, r_ = bh_sim(X, i, s)
                R.append((i, r_))
                i, cool = j + 1, j + 1 + 2
                continue
            i += 1
        if not R:
            reply(cid, "⏱₿ ما طلعت ولا صفقة بالاختبار. منخليه متوقف.")
            return
        mid = 250 + (n - 250) // 2
        a_ = [r for k, r in R if k < mid]
        b_ = [r for k, r in R if k >= mid]
        win = sum(1 for _, r in R if r > 0)
        tot = sum(r for _, r in R)
        ok = len(R) >= 20 and sum(a_) > 0 and sum(b_) > 0
        reply(cid, f"⏱₿ نتيجة اختبار البتكوين على الساعة ({h1.index[0]:%Y-%m-%d} ← {h1.index[-1]:%Y-%m-%d}، {btc['src']})\n"
                   f"الصفقات: {len(R)} (≈ {len(R) / max(1, (h1.index[-1] - h1.index[0]).days) * 7:.1f} بالأسبوع)"
                   f" | الرابحة: {win} ({100 * win / len(R):.0f}%)\n"
                   f"المجموع: {tot:+.1f}R | المتوسط: {tot / len(R):+.2f}R (بعد السبريد)\n"
                   f"النص الأول: {len(a_)} صفقة {sum(a_):+.1f}R\n"
                   f"النص التاني: {len(b_)} صفقة {sum(b_):+.1f}R\n\n"
                   + ("✅ ناجح حسب قاعدتك (20 صفقة أو أكتر + ربح بالنصين). شغّله: /btch_on"
                      if ok else "❌ ما نجح حسب قاعدتك. منخليه متوقف بلا تعديل."))
    except Exception as e:
        reply(cid, f"⏱₿ خطأ بالاختبار: {e}")
    finally:
        bh_bt["running"] = False


def bh_persist():
    try:
        journal_load()
        s = bh["sig"]
        b = journal["db"].setdefault("btch", {})
        b["on"] = bh["on"]
        b["open"] = None if not s else {
            "sig": {k: (int(s[k]) if k == "dir" else float(s[k]))
                    for k in ("dir", "entry", "sl", "sl0", "tp1", "tp", "risk")},
            "be": bh["be"], "t0": str(bh["t0"]), "t_open": str(bh["t_open"])}
        journal_save()
    except Exception as e:
        print(f"[btch] persist error: {e}", flush=True)


def bh_restore():
    try:
        journal_load()
        b = journal["db"].get("btch") or {}
        if "on" in b:
            bh["on"] = bool(b["on"])
        o = b.get("open")
        if o:
            t_open = pd.Timestamp(o.get("t_open") or o["t0"])
            if pd.Timestamp.now(tz="UTC") - t_open < pd.Timedelta(hours=BH_MAXBARS):
                bh.update(sig=o["sig"], be=o["be"], t0=pd.Timestamp(o["t0"]), t_open=t_open)
    except Exception as e:
        print(f"[btch] restore error: {e}", flush=True)
    bh["loaded"] = True


def bh_close(res, rv, text):
    send(f"⏱₿ {text}")
    try:
        b = journal["db"].setdefault("btch", {})
        st = b.setdefault("st", {"tp": 0, "sl": 0, "be": 0, "exp": 0, "R": 0.0})
        st[res] = st.get(res, 0) + 1
        st["R"] = round(st.get("R", 0.0) + rv, 2)
    except Exception as e:
        print(f"[btch] record error: {e}", flush=True)
    bh.update(sig=None, be=False, t0=None, t_open=None, last_exit=time.time())
    bh_persist()


def bh_track():
    s = bh["sig"]
    if not s:
        return
    m = btc_get(900, 300, ttl=100)
    bars = m[m.index > bh["t0"]]
    p = float(m["Close"].iloc[-1])
    d = s["dir"]
    for _, b in bars.iterrows():
        hi, lo = float(b["High"]), float(b["Low"])
        if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
            if bh["be"]:
                bh_close("be", 0.0, "⚪ صفقة البتكوين (ساعة) طلعت عالتعادل.")
            else:
                bh_close("sl", -1.0, f"🛑 صفقة البتكوين (ساعة) ضربت الوقف عند {btc_fmt(s['sl'])}.")
            return
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            bh_close("tp", BH_TP, f"🎯 صفقة البتكوين (ساعة) حققت الهدف {btc_fmt(s['tp'])}! ربح {BH_TP}R ✅")
            return
        if not bh["be"] and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            bh["be"], s["sl"] = True, s["entry"]
            bh_persist()
            send(f"⏱₿ 🔔 البتكوين وصل الهدف 1 ({btc_fmt(s['tp1'])}). انقل الوقف للدخول {btc_fmt(s['entry'])}.")
    if pd.Timestamp.now(tz="UTC") - bh["t_open"] > pd.Timedelta(hours=BH_MAXBARS):
        rv = round((p - s["entry"]) * d / s["risk"], 2)
        bh_close("exp", rv, f"⌛ انتهت مدة صفقة البتكوين (ساعة، 12 ساعة). السعر {btc_fmt(p)} ({rv:+.1f}R). سكّرها إذا لسا فاتحها.")
        return
    if not bars.empty:
        bh["t0"] = bars.index[-1]


def bh_step():
    if not bh["loaded"]:
        bh_restore()
    if not bh["on"]:
        return
    bh_track()
    if bh["sig"] or time.time() - bh["last_exit"] < BH_COOL:
        return
    h1 = btc_get(3600, 1200, ttl=240)
    if h1.empty or h1.index[-1] == bh["last_bar"]:
        return
    bh["last_bar"] = h1.index[-1]
    X = btc_prep(h1)
    s = bh_eval(X, len(X["c"]) - 1)
    if not s:
        return
    now = pd.Timestamp.now(tz="UTC")
    bh.update(sig=s, be=False, t0=now, t_open=now)
    d = s["dir"]
    send(f"⏱₿ توصية بتكوين (ساعة) — {'شراء 🟢' if d == 1 else 'بيع 🔴'}\n"
         f"الدخول: {btc_fmt(s['entry'])}\n"
         f"الوقف: {btc_fmt(s['sl'])} ({btc_fmt(s['risk'])} $)\n"
         f"الهدف 1: {btc_fmt(s['tp1'])} (بعده انقل الوقف للدخول)\n"
         f"الهدف 2: {btc_fmt(s['tp'])}\n"
         f"السبب: ترند H4 {'صاعد' if d == 1 else 'هابط'} + {'نزلة' if d == 1 else 'طلعة'} سريعة عكسه + شمعة ساعة رجعت مع الترند\n"
         "المدة: لحد 12 ساعة | ⚠️ حجم صغير.\nلإيقافها: /btch_off")
    bh_persist()


def bh_status():
    L = [f"⏱₿ البتكوين على الساعة: {'شغال ✅' if bh['on'] else 'متوقف ⏸️'}"]
    s = bh["sig"]
    L.append(f"صفقة مفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {btc_fmt(s['entry'])} | الوقف {btc_fmt(s['sl'])}"
             f" | الهدف {btc_fmt(s['tp'])}" if s else "لا صفقة مفتوحة")
    st = (journal["db"].get("btch") or {}).get("st")
    if st:
        n = sum(st.get(k, 0) for k in ("tp", "sl", "be", "exp"))
        if n:
            L.append(f"النتائج: {n} صفقة | 🎯{st['tp']} 🛑{st['sl']} ⚪{st['be']} ⌛{st['exp']} | المجموع {st['R']:+.1f}R")
    L.append("/btch_on تشغيل | /btch_off إيقاف | /btchbt اختبار على سنة")
    return "\n".join(L)


# ===================== اختبار صفقات الذهب القصيرة (15 دقيقة) ⏱🥇 =====================
# اختبار بس، ما بيبعت توصيات. كل صفقة مدتها شمعة M15 وحدة (15 دقيقة) بالأكتر.
# 6 أفكار سكالب × طريقتين خروج، على آخر ~60 يوم، بعد السبريد. صفقة وحدة بنفس الوقت.
g15_bt = {"running": False}


def g15_sims(o, h, l, c, a, sig, mode):
    """mode: 'time' = خروج بإغلاق الشمعة الجاية | 'sltp' = وقف 0.5 ATR وهدف 1 ATR جوا الشمعة الجاية"""
    out, last, n = [], -1, len(c)
    for i in np.nonzero(sig)[0]:
        if i < 200 or i <= last or i + 1 >= n:
            continue
        s, e, j = int(sig[i]), c[i], i + 1
        ex = c[j]
        if mode == "sltp":
            sl, tp = e - s * 0.5 * a[i], e + s * 1.0 * a[i]
            if (l[j] <= sl) if s == 1 else (h[j] >= sl):
                ex = sl                                 # إذا الوقف والهدف بنفس الشمعة: منحسبها خسارة
            elif (h[j] >= tp) if s == 1 else (l[j] <= tp):
                ex = tp
        out.append((i, s * (ex - e) - SPREAD))
        last = j
    return out


def run_g15_bt(cid):
    try:
        reply(cid, "⏳ اختبار صفقات الذهب القصيرة (15 دقيقة) على آخر ~60 يوم... ممكن ياخد دقيقة.")
        raw = get_raw("15m", "60d")
        raw = raw[["Open", "High", "Low", "Close"]].dropna()
        o, h, l, c = (raw[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
        cs = raw["Close"].astype(float)
        pc = np.r_[c[0], c[:-1]]
        a = pd.Series(np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))).rolling(14).mean().values
        e20, e50, e200 = (ema(cs, k).values for k in (20, 50, 200))
        r7 = rsi(cs, 7).values
        hi4 = pd.Series(h).rolling(4).max().shift(1).values
        lo4 = pd.Series(l).rolling(4).min().shift(1).values
        rng, body = h - l, c - o
        z = np.zeros(len(c), int)
        big = rng > 2.0 * a
        s1 = z.copy(); s1[big & (body > 0) & (c > h - 0.2 * rng)] = 1; s1[big & (body < 0) & (c < l + 0.2 * rng)] = -1
        s2 = z.copy(); s2[c > hi4] = 1; s2[c < lo4] = -1
        s3 = z.copy(); s3[r7 < 20] = 1; s3[r7 > 80] = -1
        up, dn = (e20 > e50) & (e50 > e200), (e20 < e50) & (e50 < e200)
        s4 = z.copy(); s4[up & (l <= e20) & (c > e20) & (body > 0)] = 1; s4[dn & (h >= e20) & (c < e20) & (body < 0)] = -1
        ideas = [("شمعة كبيرة — مع الحركة", s1), ("شمعة كبيرة — عكس الحركة", -s1),
                 ("كسر قمة/قاع آخر ساعة", s2), ("عكس كسر آخر ساعة", -s2),
                 ("RSI7 متطرف — عكس", s3), ("رجوع لـ EMA20 مع الترند", s4)]
        days = max((raw.index[-1] - raw.index[0]).days, 1)
        L = [f"⏱🥇 صفقات ذهب قصيرة (15 دقيقة بالأكتر)",
             f"البيانات: {raw.index[0]:%Y-%m-%d} ← {raw.index[-1]:%Y-%m-%d} ({used.get('sym')}) | السبريد {SPREAD}$ بالصفقة",
             "الأرقام بالدولار لكل أونصة (يعني لكل لوت 0.01)"]
        best = None
        for title, sg in ideas:
            for mode, mt in (("time", "خروج بعد 15د"), ("sltp", "وقف½/هدف1 ATR")):
                R = g15_sims(o, h, l, c, a, sg, mode)
                if not R:
                    continue
                r = [x for _, x in R]
                hlf = len(r) // 2
                gross = np.mean(r) + SPREAD
                ok = len(r) >= 20 and sum(r[:hlf]) > 0 and sum(r[hlf:]) > 0
                if best is None or np.mean(r) > best[0]:
                    best = (np.mean(r), f"{title} ({mt})")
                L.append(f"{'✅' if ok else '❌'} {title} | {mt}\n"
                         f"   {len(r)} صفقة (~{len(r) / days * 7:.0f}/أسبوع) | رابحة {100 * sum(x > 0 for x in r) / len(r):.0f}%"
                         f" | قبل السبريد {gross:+.2f}$ | بعده {np.mean(r):+.2f}$ بالصفقة"
                         f"\n   نص1 {sum(r[:hlf]):+.1f}$ | نص2 {sum(r[hlf:]):+.1f}$")
        L += ["", f"الأحسن: {best[1]} ({best[0]:+.2f}$ بالصفقة بعد السبريد)" if best else "ما طلعت صفقات.",
              "✅ = ربح بالنصّين بعد السبريد (قاعدتك). هاد اختبار بس، ما بيبعت توصيات."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"⏱🥇 خطأ بالاختبار: {e}")
    finally:
        g15_bt["running"] = False


# ===================== عكس الشمعة الكبيرة ⏱ (إشارة حية للذهب، 15 دقيقة) =====================
# الفكرة الوحيدة اللي نجحت بـ /g15bt: شمعة M15 أكبر من 2×ATR وسكّرت قرب طرفها ← دخول عكسها،
# والخروج بعد 15 دقيقة بالضبط (مع إغلاق الشمعة الجاية). وقف طوارئ بعيد 2×ATR (مو جزء من الاختبار).
# بدها بيانات فورية (Twelve Data). متوقفة افتراضياً: /g15_on. للديمو لحد 30 صفقة.
GK_BIG = 2.0
GK_EMERG = 2.0
gk = {"on": os.getenv("G15_ON", "0") == "1", "sig": None, "done": None, "loaded": False}


def gk_persist():
    try:
        journal_load()
        b = journal["db"].setdefault("g15", {})
        b["on"] = gk["on"]
        s = gk["sig"]
        b["open"] = None if not s else {k: (str(s[k]) if k == "exit_t" else
                                            (int(s[k]) if k == "dir" else round(float(s[k]), 2)))
                                        for k in ("dir", "entry", "sl", "exit_t")}
        journal_save()
    except Exception as e:
        print(f"[g15] persist error: {e}", flush=True)


def gk_restore():
    try:
        journal_load()
        b = journal["db"].get("g15") or {}
        if "on" in b:
            gk["on"] = bool(b["on"])
        o = b.get("open")
        if o and pd.Timestamp.now(tz="UTC") < pd.Timestamp(o["exit_t"]) + pd.Timedelta(minutes=30):
            gk["sig"] = dict(o)
    except Exception as e:
        print(f"[g15] restore error: {e}", flush=True)
    gk["loaded"] = True


def gk_record(usd, text):
    send(f"⏱ {text}")
    try:
        b = journal["db"].setdefault("g15", {})
        st = b.setdefault("st", {"n": 0, "w": 0, "usd": 0.0})
        st["n"] += 1
        st["w"] += 1 if usd > 0 else 0
        st["usd"] = round(st["usd"] + usd, 2)
    except Exception as e:
        print(f"[g15] record error: {e}", flush=True)
    gk["sig"] = None
    gk_persist()


def gk_fresh15():
    """شموع M15 فورية: منجبر تحديث نسخة Twelve Data مرة بعد ما تسكر كل شمعة"""
    old = None
    with _td_lock:
        if "15m" in _td:
            old = _td["15m"]
            _td["15m"] = (0, old[1])
    df = get("15m", "5d")
    with _td_lock:
        if old and _td.get("15m", (1,))[0] == 0:
            _td["15m"] = old                         # فشل التحديث: رجّع النسخة القديمة متل ما كانت
    return df, used.get("sym") == "XAU/USD (فوري)"


def gk_step():
    if not gk["loaded"]:
        gk_restore()
    if not gk["on"]:
        return
    now = pd.Timestamp.now(tz="UTC")
    q = now.floor("15min")
    if now - q < pd.Timedelta(seconds=20) or gk["done"] == q:
        return                                       # منستنى 20 ثانية بعد إغلاق كل ربع ساعة، ومرة وحدة بس
    gk["done"] = q
    df, live = gk_fresh15()
    price = float(df["Close"].iloc[-1])
    s = gk["sig"]
    if s:                                            # صفقة مفتوحة: وقف طوارئ أو انتهاء الـ15 دقيقة
        d = s["dir"]
        t_in = pd.Timestamp(s["exit_t"]) - pd.Timedelta(minutes=15)
        part = df[df.index >= t_in]
        hit = any(((r["Low"] <= s["sl"]) if d == 1 else (r["High"] >= s["sl"])) for _, r in part.iterrows())
        if hit:
            usd = (s["sl"] - s["entry"]) * d - SPREAD
            gk_record(usd, f"🛑 عكس الشمعة الكبيرة: ضرب وقف الطوارئ {s['sl']:.2f} ({usd:+.2f}$ للأونصة).")
        elif now >= pd.Timestamp(s["exit_t"]):
            usd = (price - s["entry"]) * d - SPREAD
            gk_record(usd, f"{'✅' if usd > 0 else '❌'} عكس الشمعة الكبيرة: سكّر الصفقة هلأ عند {price:.2f}"
                           f" ({usd:+.2f}$ للأونصة بعد السبريد = {usd:+.2f}$ على لوت 0.01).")
        return
    if not live or not live_ok():
        return                                       # بلا بيانات فورية الإشارة ما إلها معنى
    closed = df[df.index + pd.Timedelta(minutes=15) <= now]
    if len(closed) < 30:
        return
    o, h, l, c = (closed[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    pc = np.r_[c[0], c[:-1]]
    a = float(pd.Series(np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))).rolling(14).mean().iloc[-1])
    rng, body = h[-1] - l[-1], c[-1] - o[-1]
    if closed.index[-1] != q - pd.Timedelta(minutes=15) or rng <= GK_BIG * a:
        return
    if body > 0 and c[-1] > h[-1] - 0.2 * rng:
        d = -1
    elif body < 0 and c[-1] < l[-1] + 0.2 * rng:
        d = 1
    else:
        return
    exit_t = q + pd.Timedelta(minutes=15)
    sl = price - d * GK_EMERG * a
    gk["sig"] = {"dir": d, "entry": price, "sl": sl, "exit_t": str(exit_t)}
    send(f"⏱ عكس الشمعة الكبيرة (ذهب) — {'شراء 🟢' if d == 1 else 'بيع 🔴'}\n"
         f"الدخول: هلأ {price:.2f}\n"
         f"الخروج: بعد 15 دقيقة ({to_local(exit_t):%H:%M}) — البوت بيبعتلك رسالة الإغلاق\n"
         f"وقف طوارئ: {sl:.2f}\n"
         f"السبب: شمعة 15د كبيرة ({rng:.1f}$ = {rng / a:.1f}× المعدل) سكّرت قرب {'قمتها' if body > 0 else 'قاعها'}\n"
         "⚠️ ديمو بس لحد 30 صفقة. لإيقافها: /g15_off")
    gk_persist()


def gk_loop():
    time.sleep(45)
    while True:
        try:
            gk_step()
        except Exception as e:
            print(f"[g15] error: {e}", flush=True)
        time.sleep(10)


def gk_status():
    L = [f"⏱ عكس الشمعة الكبيرة (ذهب 15د): {'شغال ✅' if gk['on'] else 'متوقف ⏸️'}"]
    s = gk["sig"]
    L.append(f"صفقة مفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {s['entry']:.2f} | الخروج {to_local(pd.Timestamp(s['exit_t'])):%H:%M}"
             if s else "لا صفقة مفتوحة")
    st = (journal["db"].get("g15") or {}).get("st")
    if st and st.get("n"):
        L.append(f"النتائج: {st['n']} صفقة | رابحة {st['w']} ({100 * st['w'] / st['n']:.0f}%) | "
                 f"المجموع {st['usd']:+.2f}$ للأونصة (لوت 0.01) | المتوسط {st['usd'] / st['n']:+.2f}$")
        if st["n"] >= 30:
            L.append("✔️ وصلنا 30 صفقة: " + ("رابحة بعد السبريد 👍" if st["usd"] > 0 else "خسرانة، الأحسن نطفيها."))
    L.append("/g15_on تشغيل | /g15_off إيقاف | /g15bt اختبار")
    return "\n".join(L)


# ===================== اختبار شمعة النص ساعة (M30) 🕧 (ذهب + بتكوين) =====================
# اختبار بس، ما بيبعت توصيات. 3 أفكار على شموع 30 دقيقة، كلها مع ترند H4 المسكّر:
#  1) رجوع لـ EMA21 + شمعة بتكسر قمة/قاع اللي قبلها   2) شمعة ابتلاعية مع الترند
#  3) كسر قمة/قاع آخر 4 ساعات مع الترند
# الوقف تحت/فوق آخر 4 شموع، الهدف 1 = 1R (بعده الوقف عالدخول)، الهدف 2 = 2R، أقصى مدة 8 ساعات.
# الذهب: آخر ~60 يوم (أقصى شي متاح مجاناً لشموع قصيرة). البتكوين: آخر 180 يوم. بعد السبريد.
# القاعدة: فكرة بتنجح بأصل (≥20 صفقة + ربح بالنصين) ← منبنيلها توصيات حية متوقفة افتراضياً.
M30_MAXBARS = 16                                    # 16 شمعة = 8 ساعات
M30_TP = 2.0
m30_bt = {"running": False}


def m30_prep(m15):
    m30 = m15[["Open", "High", "Low", "Close"]].dropna().resample("30min").agg(OHLC).dropna()
    c = m30["Close"]
    h4 = m30.resample("4h").agg(OHLC).dropna()
    c4 = h4["Close"]
    e21_4, e50_4 = ema(c4, 21), ema(c4, 50)
    t4 = pd.Series(np.where((c4 > e50_4) & (e21_4 > e50_4), 1,
                            np.where((c4 < e50_4) & (e21_4 < e50_4), -1, 0)), index=h4.index)
    t4 = t4.shift(1).reindex(m30.index, method="ffill").fillna(0)   # بس شموع H4 المسكّرة
    return {"o": m30["Open"].values, "h": m30["High"].values, "l": m30["Low"].values, "c": c.values,
            "e21": ema(c, 21).values, "e50": ema(c, 50).values,
            "a": atr(m30).values, "rsi": rsi(c).values, "t4": t4.values, "idx": m30.index}


def m30_eval(X, i, idea):
    if i < 120:
        return None
    o, h, l, c, a = X["o"], X["h"], X["l"], X["c"], X["a"][i]
    if not a or np.isnan(a):
        return None
    e21, r = X["e21"][i], X["rsi"][i]
    for d in (1, -1):
        if X["t4"][i] != d:
            continue
        if idea == 1:
            if (e21 - X["e50"][i]) * d <= 0:
                continue
            if d == 1:
                ok = l[i - 3:i + 1].min() <= e21 + 0.2 * a and c[i] > e21 and c[i] > o[i] \
                    and c[i] > h[i - 1] and 45 <= r <= 70
            else:
                ok = h[i - 3:i + 1].max() >= e21 - 0.2 * a and c[i] < e21 and c[i] < o[i] \
                    and c[i] < l[i - 1] and 30 <= r <= 55
        elif idea == 2:
            if d == 1:
                ok = c[i - 1] < o[i - 1] and c[i] > o[i] and c[i] >= o[i - 1] and o[i] <= c[i - 1] \
                    and (c[i] - o[i]) > 0.5 * a
            else:
                ok = c[i - 1] > o[i - 1] and c[i] < o[i] and c[i] <= o[i - 1] and o[i] >= c[i - 1] \
                    and (o[i] - c[i]) > 0.5 * a
        else:
            if d == 1:
                ok = c[i] > h[i - 8:i].max() and c[i - 1] <= h[i - 9:i - 1].max()
            else:
                ok = c[i] < l[i - 8:i].min() and c[i - 1] >= l[i - 9:i - 1].min()
        if not ok:
            continue
        entry = c[i]
        stop = (l[i - 3:i + 1].min() - 0.2 * a) if d == 1 else (h[i - 3:i + 1].max() + 0.2 * a)
        risk = max(abs(entry - stop), 0.6 * a)
        if risk > 2.5 * a:
            return None
        return {"dir": d, "entry": entry, "sl": entry - d * risk, "tp1": entry + d * risk,
                "tp": entry + M30_TP * d * risk, "risk": risk}
    return None


def m30_sim(X, i, s, cost):
    d, sl, be = s["dir"], s["sl"], False
    n = len(X["c"])
    for j in range(i + 1, min(i + 1 + M30_MAXBARS, n)):
        hi, lo = X["h"][j], X["l"][j]
        if (lo <= sl) if d == 1 else (hi >= sl):
            return j, (0.0 if be else -1.0) - cost
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            return j, M30_TP - cost
        if not be and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            be, sl = True, s["entry"]
    j = min(i + M30_MAXBARS, n - 1)
    return j, (X["c"][j] - s["entry"]) * d / s["risk"] - cost


def m30_run(X, idea, cost_fn):
    R, i, n = [], 120, len(X["c"])
    while i < n - 1:
        s = m30_eval(X, i, idea)
        if s:
            j, r_ = m30_sim(X, i, s, cost_fn(s))
            R.append((i, r_))
            i = j + 2                                # صفقة وحدة بنفس الوقت + شمعة راحة
            continue
        i += 1
    return R


M30_IDEAS = {1: "رجوع لـ EMA21 مع الترند", 2: "ابتلاعية مع الترند", 3: "كسر قمة/قاع آخر 4 ساعات"}


def m30_report(name, X, cost_fn):
    n = len(X["c"])
    days = max((X["idx"][-1] - X["idx"][0]).days, 1)
    mid = 120 + (n - 120) // 2
    L, good = [f"{name} ({X['idx'][0]:%Y-%m-%d} ← {X['idx'][-1]:%Y-%m-%d})"], []
    for k, title in M30_IDEAS.items():
        R = m30_run(X, k, cost_fn)
        if not R:
            L.append(f"❌ {title}: ما طلعت صفقات")
            continue
        a_ = sum(r for i, r in R if i < mid)
        b_ = sum(r for i, r in R if i >= mid)
        tot = a_ + b_
        win = sum(1 for _, r in R if r > 0)
        ok = len(R) >= 20 and a_ > 0 and b_ > 0
        if ok:
            good.append(title)
        L.append(f"{'✅' if ok else '❌'} {title}\n"
                 f"   {len(R)} صفقة (~{len(R) / days * 7:.1f}/أسبوع) | رابحة {100 * win / len(R):.0f}%"
                 f" | المجموع {tot:+.1f}R | المتوسط {tot / len(R):+.2f}R\n"
                 f"   نص1 {a_:+.1f}R | نص2 {b_:+.1f}R")
    return L, good


def run_m30_bt(cid):
    try:
        reply(cid, "⏳ اختبار شمعة النص ساعة 🕧 على الذهب (~60 يوم) والبتكوين (180 يوم)... ممكن ياخد 2-3 دقايق.")
        out = ["🕧 نتيجة اختبار شمعة النص ساعة (M30)", "وقف تحت آخر 4 شموع | هدف 1R ثم 2R | أقصى 8 ساعات | بعد السبريد", ""]
        passed = []
        try:
            g = get_raw("15m", "60d")
            Xg = m30_prep(g)
            L, ok = m30_report(f"🥇 الذهب ({used.get('sym')})", Xg, lambda s: SPREAD / s["risk"])
            out += L + [""]
            passed += [f"الذهب: {t}" for t in ok]
        except Exception as e:
            out += [f"🥇 الذهب: خطأ بالبيانات ({e})", ""]
        try:
            b = btc_get(900, 96 * 180)
            Xb = m30_prep(b)
            L, ok = m30_report(f"₿ البتكوين ({btc['src']})", Xb, lambda s: BTC_COST * s["entry"] / s["risk"])
            out += L + [""]
            passed += [f"البتكوين: {t}" for t in ok]
        except Exception as e:
            out += [f"₿ البتكوين: خطأ بالبيانات ({e})", ""]
        if passed:
            out.append("✅ نجح حسب قاعدتك (≥20 صفقة + ربح بالنصين):\n- " + "\n- ".join(passed)
                       + "\nالخطوة الجاية: منبنيلها توصيات حية (متوقفة افتراضياً) وديمو بس بالأول.")
        else:
            out.append("❌ ولا فكرة نجحت حسب قاعدتك. منترك شمعة النص ساعة بلا تعديل.")
        out.append("هاد اختبار بس، ما بيبعت توصيات.")
        reply(cid, "\n".join(out))
    except Exception as e:
        reply(cid, f"🕧 خطأ بالاختبار: {e}")
    finally:
        m30_bt["running"] = False


# ===================== البتكوين على النص ساعة 🕧₿ (ابتلاعية مع الترند) =====================
# الفكرة الوحيدة اللي نجحت بـ /m30bt على البتكوين (245 صفقة، ربح بالنصين):
# ترند H4 المسكّر صاعد + شمعة 30د حمرا بعدها شمعة خضرا بتبتلعها (جسمها > نص ATR) ← شراء. والعكس للبيع.
# الوقف ورا آخر 4 شموع، الهدف 1 = 1R (بعده الوقف عالدخول)، الهدف 2 = 2R، أقصى مدة 8 ساعات.
# متوقف افتراضياً: /btc30_on. ديمو بس لحد 30 صفقة.
B30_N = 3600                                        # شموع M15 للتحليل (~37 يوم، كفاية لترند H4)
b30 = {"on": os.getenv("BTC30_ON", "0") == "1", "sig": None, "be": False, "t0": None, "t_open": None,
       "done": None, "loaded": False}


def b30_persist():
    try:
        journal_load()
        s = b30["sig"]
        b = journal["db"].setdefault("btc30", {})
        b["on"] = b30["on"]
        b["open"] = None if not s else {
            "sig": {k: (int(s[k]) if k == "dir" else float(s[k]))
                    for k in ("dir", "entry", "sl", "tp1", "tp", "risk")},
            "be": b30["be"], "t0": str(b30["t0"]), "t_open": str(b30["t_open"])}
        journal_save()
    except Exception as e:
        print(f"[btc30] persist error: {e}", flush=True)


def b30_restore():
    try:
        journal_load()
        b = journal["db"].get("btc30") or {}
        if "on" in b:
            b30["on"] = bool(b["on"])
        o = b.get("open")
        if o:
            t_open = pd.Timestamp(o["t_open"])
            if pd.Timestamp.now(tz="UTC") - t_open < pd.Timedelta(minutes=30 * M30_MAXBARS):
                b30.update(sig=o["sig"], be=o["be"], t0=pd.Timestamp(o["t0"]), t_open=t_open)
    except Exception as e:
        print(f"[btc30] restore error: {e}", flush=True)
    b30["loaded"] = True


def b30_close(res, rv, text):
    st = {}
    try:
        b = journal["db"].setdefault("btc30", {})
        st = b.setdefault("st", {"tp": 0, "sl": 0, "be": 0, "exp": 0, "R": 0.0})
        st[res] = st.get(res, 0) + 1
        st["R"] = round(st.get("R", 0.0) + rv, 2)
    except Exception as e:
        print(f"[btc30] record error: {e}", flush=True)
    n = sum(st.get(k, 0) for k in ("tp", "sl", "be", "exp"))
    tail = f"\n📊 الديمو: {n}/30 صفقة | المجموع {st.get('R', 0.0):+.1f}R" if n else ""
    send(f"🕧₿ {text}{tail}")
    b30.update(sig=None, be=False, t0=None, t_open=None)
    b30_persist()


def b30_track():
    s = b30["sig"]
    if not s:
        return
    m = btc_get(900, 300, ttl=100)
    bars = m[m.index > b30["t0"]]
    p = float(m["Close"].iloc[-1])
    d = s["dir"]
    for _, b in bars.iterrows():
        hi, lo = float(b["High"]), float(b["Low"])
        if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
            if b30["be"]:
                b30_close("be", 0.0, "⚪ صفقة البتكوين (نص ساعة) طلعت عالتعادل.")
            else:
                b30_close("sl", -1.0, f"🛑 صفقة البتكوين (نص ساعة) ضربت الوقف عند {btc_fmt(s['sl'])}.")
            return
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            b30_close("tp", M30_TP, f"🎯 صفقة البتكوين (نص ساعة) حققت الهدف {btc_fmt(s['tp'])}! ربح {M30_TP:g}R ✅")
            return
        if not b30["be"] and ((hi >= s["tp1"]) if d == 1 else (lo <= s["tp1"])):
            b30["be"], s["sl"] = True, s["entry"]
            b30_persist()
            send(f"🕧₿ 🔔 البتكوين وصل الهدف 1 ({btc_fmt(s['tp1'])}). انقل الوقف للدخول {btc_fmt(s['entry'])}.")
    if pd.Timestamp.now(tz="UTC") - b30["t_open"] > pd.Timedelta(minutes=30 * M30_MAXBARS):
        rv = round((p - s["entry"]) * d / s["risk"], 2)
        b30_close("exp", rv, f"⌛ انتهت مدة صفقة البتكوين (نص ساعة، 8 ساعات). السعر {btc_fmt(p)} ({rv:+.1f}R)."
                             " سكّرها إذا لسا فاتحها.")
        return
    if not bars.empty:
        b30["t0"] = bars.index[-1]


def b30_step():
    if not b30["loaded"]:
        b30_restore()
    if not b30["on"]:
        return
    b30_track()
    if b30["sig"]:
        return
    now = pd.Timestamp.now(tz="UTC")
    q = now.floor("30min")
    if now - q < pd.Timedelta(seconds=30) or b30["done"] == q:
        return                                       # مرة وحدة بعد إغلاق كل شمعة نص ساعة
    m15 = btc_get(900, B30_N, ttl=240)
    m15 = m15[m15.index < q]                         # بس شموع النص ساعة المسكّرة بالكامل
    if m15.empty or m15.index[-1] != q - pd.Timedelta(minutes=15):
        return                                       # آخر ربع ساعة لسا ما وصل من المصدر، منرجع نجرب
    b30["done"] = q
    X = m30_prep(m15)
    i = len(X["c"]) - 1
    if X["idx"][i] != q - pd.Timedelta(minutes=30):
        return
    s = m30_eval(X, i, 2)
    if not s:
        return
    b30.update(sig=s, be=False, t0=m15.index[-1], t_open=now)
    d = s["dir"]
    send(f"🕧₿ توصية بتكوين (نص ساعة) — {'شراء 🟢' if d == 1 else 'بيع 🔴'}\n"
         f"الدخول: {btc_fmt(s['entry'])}\n"
         f"الوقف: {btc_fmt(s['sl'])} ({btc_fmt(s['risk'])} $)\n"
         f"الهدف 1: {btc_fmt(s['tp1'])} (بعده انقل الوقف للدخول)\n"
         f"الهدف 2: {btc_fmt(s['tp'])}\n"
         f"السبب: ترند H4 {'صاعد' if d == 1 else 'هابط'} + شمعة 30د ابتلاعية {'شرائية' if d == 1 else 'بيعية'}\n"
         "المدة: لحد 8 ساعات | ⚠️ ديمو بس لحد 30 صفقة.\nلإيقافها: /btc30_off")
    b30_persist()


def b30_status():
    L = [f"🕧₿ البتكوين على النص ساعة: {'شغال ✅' if b30['on'] else 'متوقف ⏸️'}"]
    s = b30["sig"]
    L.append(f"صفقة مفتوحة: {'شراء' if s['dir'] == 1 else 'بيع'} من {btc_fmt(s['entry'])} | الوقف {btc_fmt(s['sl'])}"
             f" | الهدف {btc_fmt(s['tp'])}" if s else "لا صفقة مفتوحة")
    st = (journal["db"].get("btc30") or {}).get("st")
    if st:
        n = sum(st.get(k, 0) for k in ("tp", "sl", "be", "exp"))
        if n:
            L.append(f"الديمو: {n}/30 صفقة | 🎯{st['tp']} 🛑{st['sl']} ⚪{st['be']} ⌛{st['exp']} | المجموع {st['R']:+.1f}R")
    L.append("/btc30_on تشغيل | /btc30_off إيقاف | /m30bt الاختبار")
    return "\n".join(L)


# ===================== كسر يومي 📈 (ذهب + بتكوين) =====================
# القاعدة (طلعت رابحة باختبار سنين على الذهب والبتكوين، عكس فكرة CRT):
# شمعة يوم مسكّرة فوق قمة امبارح + السعر فوق متوسط 50 يوم ← شراء. (والعكس للبيع)
# الوقف: الطرف التاني لشمعة اليوم. الهدف: 2R. أقصى مدة: 10 أيام. صفقة وحدة مفتوحة لكل أصل.
# متوقف افتراضياً لحد ما ينجح /d1bt (≥20 صفقة + ربح بالنصين لكل أصل).
D1_TP = 2.0
D1_MAXDAYS = 10
D1_MINRISK = 0.002                                  # وقف أقل من 0.2% من السعر = ما منعتبرها إشارة
D1_NAMES = {"gold": "الذهب 🥇", "btc": "البتكوين ₿"}
d1 = {"on": os.getenv("D1_ON", "0") == "1", "sig": {}, "last": {}, "loaded": False}
d1_bt = {"running": False}


def d1_fmt(a, p):
    return btc_fmt(p) if a == "btc" else f"{p:.2f}"


def d1_daily(a, n=1000):
    """شموع يومية مسكّرة بس، بتوقيت UTC"""
    if a == "btc":
        df = btc_get(86400, n, ttl=900)
    else:
        df = get("1d", f"{min(n, 1000)}d", ttl=900)
        df = df.copy()
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        today = pd.Timestamp.now(tz="UTC").normalize()
        df = df[df.index.normalize() < today]
    return df[["Open", "High", "Low", "Close"]].dropna()


def d1_eval(o, h, l, c, sma, i):
    """إشارة على الشمعة اليومية i أو None"""
    if i < 1 or np.isnan(sma[i]):
        return None
    if c[i] > h[i - 1] and c[i] > sma[i]:
        d, stop = 1, l[i]
    elif c[i] < l[i - 1] and c[i] < sma[i]:
        d, stop = -1, h[i]
    else:
        return None
    risk = abs(c[i] - stop)
    if risk / c[i] < D1_MINRISK:
        return None
    return {"dir": d, "close": float(c[i]), "stop": float(stop), "risk": float(risk)}


def d1_cost(a, entry, risk):
    return (BTC_COST * entry if a == "btc" else SPREAD) / risk


def d1_backtest(a, df):
    o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
    sma = df["Close"].rolling(50).mean().values
    R, i, n = [], 51, len(c)
    while i < n - 1:
        s = d1_eval(o, h, l, c, sma, i)
        if not s:
            i += 1
            continue
        d, e, st, rk = s["dir"], s["close"], s["stop"], s["risk"]
        tp = e + d * D1_TP * rk
        res, j = None, i
        for j in range(i + 1, min(i + 1 + D1_MAXDAYS, n)):
            if (l[j] <= st) if d == 1 else (h[j] >= st):
                res = -1.0
                break
            if (h[j] >= tp) if d == 1 else (l[j] <= tp):
                res = D1_TP
                break
        if res is None:
            res = (c[j] - e) * d / rk
        R.append((i, res - d1_cost(a, e, rk)))
        i = j + 1                                   # متل الحي: صفقة وحدة بنفس الوقت
    return R, n


def run_d1_bt(cid):
    try:
        reply(cid, "⏳ اختبار الكسر اليومي 📈 على الذهب والبتكوين... ممكن ياخد دقيقة.")
        out, allok = [], True
        for a in ("gold", "btc"):
            try:
                df = d1_daily(a, 1000 if a == "gold" else 1500)
                R, n = d1_backtest(a, df)
            except Exception as e:
                out.append(f"{D1_NAMES[a]}: خطأ بالبيانات ({e})")
                allok = False
                continue
            if not R:
                out.append(f"{D1_NAMES[a]}: ولا صفقة.")
                allok = False
                continue
            mid = 51 + (n - 51) // 2
            a_ = [r for k, r in R if k < mid]
            b_ = [r for k, r in R if k >= mid]
            win = sum(1 for _, r in R if r > 0)
            tot = sum(r for _, r in R)
            ok = len(R) >= 20 and sum(a_) > 0 and sum(b_) > 0
            allok = allok and ok
            out.append(f"{D1_NAMES[a]} ({df.index[0]:%Y-%m-%d} ← {df.index[-1]:%Y-%m-%d})\n"
                       f"الصفقات: {len(R)} | الرابحة: {win} ({100 * win / len(R):.0f}%)\n"
                       f"المجموع: {tot:+.1f}R | المتوسط: {tot / len(R):+.2f}R (بعد السبريد)\n"
                       f"النص الأول: {len(a_)} صفقة {sum(a_):+.1f}R | النص التاني: {len(b_)} صفقة {sum(b_):+.1f}R\n"
                       + ("✅ ناجح" if ok else "❌ ما نجح"))
        reply(cid, "📈 نتيجة اختبار الكسر اليومي\n\n" + "\n\n".join(out) + "\n\n"
              + ("✅ ناجح حسب قاعدتك على الأصلين. شغّله: /d1_on" if allok else
                 "❌ ما نجح حسب قاعدتك على الأصلين. منخليه متوقف بلا تعديل."))
    except Exception as e:
        reply(cid, f"📈 خطأ بالاختبار: {e}")
    finally:
        d1_bt["running"] = False


def d1_persist():
    try:
        journal_load()
        b = journal["db"].setdefault("d1", {})
        b["on"] = d1["on"]
        b["last"] = d1["last"]
        b["open"] = {a: {k: (int(s[k]) if k == "dir" else (str(s[k]) if k == "t" else round(float(s[k]), 2)))
                         for k in ("dir", "entry", "sl", "tp", "risk", "t")}
                     for a, s in d1["sig"].items() if s}
        journal_save()
    except Exception as e:
        print(f"[d1] persist error: {e}", flush=True)


def d1_restore():
    try:
        journal_load()
        b = journal["db"].get("d1") or {}
        if "on" in b:
            d1["on"] = bool(b["on"])
        d1["last"] = dict(b.get("last") or {})
        for a, s in (b.get("open") or {}).items():
            d1["sig"][a] = dict(s)
    except Exception as e:
        print(f"[d1] restore error: {e}", flush=True)
    d1["loaded"] = True


def d1_close(a, res, rv, text):
    send(f"📈 {text}")
    try:
        b = journal["db"].setdefault("d1", {})
        st = b.setdefault("st", {})
        sa = st.setdefault(a, {"tp": 0, "sl": 0, "exp": 0, "R": 0.0})
        sa[res] = sa.get(res, 0) + 1
        sa["R"] = round(sa.get("R", 0.0) + rv, 2)
    except Exception as e:
        print(f"[d1] record error: {e}", flush=True)
    d1["sig"][a] = None
    d1_persist()


def d1_h1(a):
    return btc_get(3600, 300, ttl=240) if a == "btc" else get("1h", "15d", ttl=300)


def d1_track(a):
    s = d1["sig"].get(a)
    if not s:
        return
    h1 = d1_h1(a)
    if h1.index.tz is None:
        h1 = h1.copy()
        h1.index = h1.index.tz_localize("UTC")
    t0 = pd.Timestamp(s["t"])
    bars = h1[h1.index >= t0.floor("h")]
    d, nm_ = s["dir"], D1_NAMES[a]
    for _, b in bars.iterrows():
        hi, lo = float(b["High"]), float(b["Low"])
        if (lo <= s["sl"]) if d == 1 else (hi >= s["sl"]):
            d1_close(a, "sl", -1.0, f"🛑 صفقة الكسر اليومي على {nm_} ضربت الوقف عند {d1_fmt(a, s['sl'])}.")
            return
        if (hi >= s["tp"]) if d == 1 else (lo <= s["tp"]):
            d1_close(a, "tp", D1_TP, f"🎯 صفقة الكسر اليومي على {nm_} حققت الهدف {d1_fmt(a, s['tp'])}! ربح {D1_TP:g}R ✅")
            return
    if pd.Timestamp.now(tz="UTC") - t0 > pd.Timedelta(days=D1_MAXDAYS):
        p = float(h1["Close"].iloc[-1])
        rv = round((p - s["entry"]) * d / s["risk"], 2)
        d1_close(a, "exp", rv, f"⌛ انتهت مدة صفقة الكسر اليومي على {nm_} ({D1_MAXDAYS} أيام). "
                              f"السعر {d1_fmt(a, p)} ({rv:+.1f}R). سكّرها إذا لسا فاتحها.")


def d1_check(a):
    if d1["sig"].get(a):
        return
    if a == "gold" and not live_ok():
        return                                      # الذهب: منستنى السوق يفتح
    df = d1_daily(a, 120)
    if len(df) < 52:
        return
    day = f"{df.index[-1]:%Y-%m-%d}"
    if d1["last"].get(a) == day:
        return
    d1["last"][a] = day
    o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
    sma = df["Close"].rolling(50).mean().values
    s = d1_eval(o, h, l, c, sma, len(c) - 1)
    if not s:
        d1_persist()
        return
    d = s["dir"]
    price = float(d1_h1(a)["Close"].iloc[-1])
    risk = (price - s["stop"]) * d
    if risk <= 0 or abs(price - s["close"]) > 0.5 * s["risk"]:
        print(f"[d1] {a} skip: السعر بعد عن الإغلاق ({price} vs {s['close']})", flush=True)
        d1_persist()
        return
    tp = price + d * D1_TP * risk
    now = pd.Timestamp.now(tz="UTC")
    d1["sig"][a] = {"dir": d, "entry": price, "sl": s["stop"], "tp": tp, "risk": risk, "t": str(now)}
    send(f"📈 كسر يومي — {D1_NAMES[a]} — {'شراء 🟢' if d == 1 else 'بيع 🔴'}\n"
         f"الدخول: {d1_fmt(a, price)}\n"
         f"الوقف: {d1_fmt(a, s['stop'])} ({d1_fmt(a, risk)} $)\n"
         f"الهدف: {d1_fmt(a, tp)} (2R)\n"
         f"السبب: شمعة امبارح سكّرت {'فوق قمة' if d == 1 else 'تحت قاع'} اللي قبلها، "
         f"والسعر {'فوق' if d == 1 else 'تحت'} متوسط 50 يوم\n"
         f"المدة: لحد {D1_MAXDAYS} أيام | ⚠️ ديمو أو حجم صغير.\nلإيقافها: /d1_off")
    d1_persist()


def d1_step():
    if not d1["loaded"]:
        d1_restore()
    if not d1["on"]:
        return
    for a in ("gold", "btc"):
        try:
            d1_track(a)
            d1_check(a)
        except Exception as e:
            print(f"[d1] {a} error: {e}", flush=True)


def d1_status():
    L = [f"📈 الكسر اليومي (ذهب + بتكوين): {'شغال ✅' if d1['on'] else 'متوقف ⏸️'}"]
    st = (journal["db"].get("d1") or {}).get("st") or {}
    for a in ("gold", "btc"):
        s = d1["sig"].get(a)
        L.append(f"{D1_NAMES[a]}: " + (f"{'شراء' if s['dir'] == 1 else 'بيع'} من {d1_fmt(a, s['entry'])}"
                                     f" | الوقف {d1_fmt(a, s['sl'])} | الهدف {d1_fmt(a, s['tp'])}"
                                     if s else "لا صفقة مفتوحة"))
        x = st.get(a)
        if x and sum(x.get(k, 0) for k in ("tp", "sl", "exp")):
            n = sum(x.get(k, 0) for k in ("tp", "sl", "exp"))
            L.append(f"   النتائج: {n} صفقة | 🎯{x['tp']} 🛑{x['sl']} ⌛{x['exp']} | المجموع {x['R']:+.1f}R")
    L.append("/d1_on تشغيل | /d1_off إيقاف | /d1bt اختبار")
    return "\n".join(L)


# ===================== تنبيهات مستويات البتكوين 🔔₿ (معلومة مو توصية) =====================
# البوت بيحسب دعوم ومقاومات البتكوين (قمم/قيعان H1 وH4 + قمة/قاع امبارح والأسبوع الماضي)
# وبيبعت تنبيه لما السعر يقرب من مستوى. كل مستوى مرة وحدة كل 12 ساعة، وبين أي تنبيهين 20 دقيقة.
BA_GAP = 20 * 60
BA_REPEAT = 12 * 3600
ba = {"on": os.getenv("BTCA_ON", "1") == "1", "lv": [], "lv_t": 0, "sent": {}, "last": 0, "loaded": False}


def btc_levels(h1):
    """[(السعر، الاسم، القوة)] لمستويات البتكوين"""
    h1 = h1.tail(24 * 25)
    h4 = h1.resample("4h").agg(OHLC).dropna()
    a = float(atr(h1).iloc[-1])
    tol = 0.6 * a
    pts = []
    for df, w in ((h1.tail(24 * 7), 1.0), (h4, 2.0)):
        hi, lo = _swings(df, 3)
        pts += [(p, w) for _, p in hi + lo]
    out = [(x["p"], f"مستوى انلمس {x['n']} مرة", x["w"]) for x in _cluster(pts, tol) if x["w"] >= 2]
    day = h1.index.floor("D")
    prev = h1[day == day[-1] - pd.Timedelta(days=1)]
    if len(prev) >= 12:
        out += [(float(prev["High"].max()), "قمة امبارح", 3.0), (float(prev["Low"].min()), "قاع امبارح", 3.0)]
    wk = h1.index.tz_convert(None).to_period("W")
    pw = h1[wk == wk[-1] - 1]
    if len(pw) >= 48:
        out += [(float(pw["High"].max()), "قمة الأسبوع الماضي", 4.0), (float(pw["Low"].min()), "قاع الأسبوع الماضي", 4.0)]
    lv = []
    for p, nm_, w in sorted(out, key=lambda x: -x[2]):          # الأقوى أول، ومنشيل المكرر
        if all(abs(p - q) > 0.5 * tol for q, _, _ in lv):
            lv.append((p, nm_, w))
    return lv, a


def ba_load():
    try:
        journal_load()
        b = journal["db"].get("btca") or {}
        if "on" in b:
            ba["on"] = bool(b["on"])
    except Exception as e:
        print(f"[btca] restore error: {e}", flush=True)
    ba["loaded"] = True


def ba_persist():
    try:
        journal_load()
        journal["db"].setdefault("btca", {})["on"] = ba["on"]
        journal_save()
    except Exception as e:
        print(f"[btca] persist error: {e}", flush=True)


def ba_step():
    if not ba["loaded"]:
        ba_load()
    if not ba["on"]:
        return
    now = time.time()
    if now - ba["lv_t"] > 3600 or not ba["lv"]:
        h1 = btc_get(3600, 1200, ttl=240)
        ba["lv"], ba["a"] = btc_levels(h1)
        ba["lv_t"] = now
    if now - ba["last"] < BA_GAP:
        return
    m = btc_get(900, 300, ttl=100)
    if m.empty:
        return
    p, hi, lo = float(m["Close"].iloc[-1]), float(m["High"].iloc[-1]), float(m["Low"].iloc[-1])
    near = 0.25 * ba["a"]
    hits = [x for x in ba["lv"] if lo - near <= x[0] <= hi + near
            and now - ba["sent"].get(round(x[0]), 0) > BA_REPEAT]
    if not hits:
        return
    lvp, nm_, w = min(hits, key=lambda x: abs(x[0] - p))
    ba["sent"][round(lvp)] = now
    ba["last"] = now
    above = lvp >= p
    send(f"🔔₿ البتكوين وصل لعند {'مقاومة' if above else 'دعم'}: {btc_fmt(lvp)} ({nm_}) {'⭐' * min(3, int(w // 2) + 1)}\n"
         f"السعر الآن: {btc_fmt(p)}\n"
         + ("👀 راقب: يا بيرتد لتحت، يا بيخترق ويكمل لفوق."
            if above else "👀 راقب: يا بيرتد لفوق، يا بيكسر ويكمل لتحت.")
         + "\n(تنبيه للمتابعة، مو توصية) | لإيقاف التنبيهات: /btca_off")


def btc_sr_text():
    h1 = btc_get(3600, 1200, ttl=240)
    p = float(btc_get(900, 300, ttl=100)["Close"].iloc[-1])
    lv, _ = btc_levels(h1)
    st = lambda w: "⭐" * min(3, int(w // 2) + 1)
    res = sorted([x for x in lv if x[0] > p], key=lambda x: x[0])[:4]
    sup = sorted([x for x in lv if x[0] < p], key=lambda x: -x[0])[:4]
    L = [f"🧱₿ مستويات البتكوين | السعر الآن {btc_fmt(p)}", "", "🔴 المقاومات:"]
    L += [f"   {btc_fmt(x[0])}  {st(x[2])} {x[1]}" for x in res] or ["   ما في مقاومة واضحة قريبة"]
    L += ["", "🟢 الدعوم:"]
    L += [f"   {btc_fmt(x[0])}  {st(x[2])} {x[1]}" for x in sup] or ["   ما في دعم واضح قريب"]
    L += ["", f"🔔 التنبيهات: {'شغالة ✅' if ba['on'] else 'متوقفة ⏸️'} (/btca_on /btca_off)",
          "(معلومات للمتابعة، مو توصية)"]
    return "\n".join(L)


def revg_note_block(r):
    """True إذا الحماية مانعة التوصية. منبعت تنبيه مرة وحدة لكل خسارة."""
    why = revg_why(r["dir"])
    if not why:
        return False
    key = (r["dir"], revg_st[r["dir"]]["t"])
    if revg_note["key"] != key:
        revg_note["key"] = key
        send(f"🛡️ انمنعت توصية قوية {'شراء' if r['dir'] == 1 else 'بيع'} عند {r['price']:.2f}: {why}")
    return True


def loop():
    while True:
        try:
            track()
            try:
                news_warn()
            except Exception as e:
                print(f"[news] warn error: {e}", flush=True)
            try:
                news_after()
            except Exception as e:
                print(f"[news] after error: {e}", flush=True)
            try:
                weekly_check()
            except Exception as e:
                print(f"[week] error: {e}", flush=True)
            if market_closed():
                hn_ = holiday_closed()
                status["msg"] = (f"💤 السوق مغلق (عطلة {hn_}) — يرجع البوت مع الافتتاح" if hn_ else
                                 "💤 السوق مغلق (عطلة نهاية الأسبوع) — يرجع البوت مع افتتاح الأحد")
                status["t"] = time.time()
                gc.collect()
                time.sleep(CHECK_EVERY)
                continue
            r = analyze()
            try:
                cam_check(r["price"], snap.get("h1"), r.get("t_d1", 0), snap.get("m15"))
            except Exception as e:
                print(f"[cam] error: {e}", flush=True)
            try:
                amd_check(r.get("t_d1", 0))
            except Exception as e:
                print(f"[amd] error: {e}", flush=True)
            try:
                orb_check(snap.get("m15"), r.get("t_d1", 0))
                orb_track(snap.get("m15"))
            except Exception as e:
                print(f"[orb] error: {e}", flush=True)
            try:
                swp_check(snap.get("m15"), r.get("t_d1", 0))
            except Exception as e:
                print(f"[swp] error: {e}", flush=True)
            try:
                kz_alerts()
            except Exception as e:
                print(f"[kz] error: {e}", flush=True)
            try:
                cycle_alerts()
            except Exception as e:
                print(f"[cyc] error: {e}", flush=True)
            try:
                scalp_step()
            except Exception as e:
                print(f"[scalp] error: {e}", flush=True)
            try:
                sra_step()
            except Exception as e:
                print(f"[sra] error: {e}", flush=True)
            try:
                sms_step("smg")
            except Exception as e:
                print(f"[sms] gold: {e}", flush=True)
            nb = news_block()
            side = {1: "شراء", -1: "بيع"}.get(r["dir"], "لا اتجاه مشترك D1/H4")
            status["msg"] = (f"سعر {r['price']:.2f} | {side} | قوة {r['score']}"
                             f"{' ✅ قوية' if r.get('elite') else (' ⚡ سريعة' if r.get('fast') else '')}"
                             f"{(' | ⏸️ خبر: ' + nb['title']) if nb else ''}")
            status["t"] = time.time()
            if r.get("elite"):
                sdiag_seen(r["dir"], "التلقائي مطفي" if not auto["on"] else
                           "وقت توقف السوق" if not live_ok() else
                           "خبر قوي" if nb else
                           "في توصية مفتوحة" if active["sig"] is not None else
                           "حماية بعد خسارة" if revg_why(r["dir"]) else
                           "صفقة سريعة مفتوحة" if (scalp["sig"] and scalp["sig"]["dir"] == r["dir"]) else
                           "انتظار ساعة بعد آخر توصية" if (r["dir"] == last["dir"] and time.time() - last["t"] <= COOLDOWN)
                           else None)
            elif r.get("dir") and " + " in r.get("elite_txt", ""):
                # الشروط الأساسية (2 من 3) متوفرة بس الإشارة انمنعت جوا التحليل نفسه
                fl_ = r.get("flags", {})
                sdiag_seen(r["dir"], "القوية مطفية" if r.get("strong_off") else "زخم قوي معاكس" if fl_.get("زخم معاكس") else
                           "لاصق بمستوى امبارح المعاكس" if fl_.get("عكس مستوى يومي") else
                           "فلتر الوقت/الهيكل")
            else:
                sdiag_end()
            if (auto["on"] and (r["elite"] or r.get("fast") or r.get("range")) and live_ok()
                    and not nb
                    and active["sig"] is None
                    and not (r.get("elite") and revg_note_block(r))              # حماية بعد خسارة (/revg_on)
                    and not (scalp["sig"] and scalp["sig"]["dir"] == r["dir"])   # صفقة سريعة مفتوحة بنفس الاتجاه
                    and (r["dir"] != last["dir"] or time.time() - last["t"] > COOLDOWN)):
                go = True
                if ANTHROPIC_KEY:
                    dt = time.time() - ai_state["t"]
                    same_px = (ai_state["price"] is not None
                               and abs(r["price"] - ai_state["price"]) < 3.0)
                    if (ai_state["rejected"] and ai_state["dir"] == r["dir"]
                            and (dt < 1800 or (same_px and dt < 6 * 3600))):
                        go = False                      # نفس الإشارة رُفضت قبل، لا تكرر المراجعة
                        if r.get("elite"):
                            sdiag_seen(r["dir"], "المراجعة الذكية رفضت")
                    else:
                        rev = ai_review(r)
                        rej = bool(rev and rev["verdict"] == "reject")
                        ai_state.update(dir=r["dir"], t=time.time(), rejected=rej, price=r["price"])
                        if rej:
                            go = False
                            if r.get("elite"):
                                sdiag_seen(r["dir"], "المراجعة الذكية رفضت")
                            side = "شراء" if r["dir"] == 1 else "بيع"
                            send(f"🧠 المراجعة الذكية رفضت إشارة {side} عند {r['price']:.2f}: {rev['reason']}")
                        r["ai"] = rev
                if go:
                    send(fmt(r, "توصية جديدة" if r["elite"] else
                             (("توصية نطاق خفيفة 🟡" if r.get("light") else "توصية نطاق 🔄") if r.get("range")
                              else "توصية سريعة ⚡")))
                    now = pd.Timestamp.now(tz="UTC")
                    active.update(sig=r, t0=now, t0_orig=now, be=False, best=None,
                                  kind="strong" if r["elite"] else ("light" if r.get("light") else
                                                    ("range" if r.get("range") else "fast")))
                    active_persist()
                    if r["elite"] and sdiag["cur"]:
                        sdiag["cur"]["sent"] = True
                    last.update(dir=r["dir"], t=time.time())
        except Exception as e:
            status["msg"] = f"error: {e}"
            print(f"[loop] error: {e}", flush=True)
        gc.collect()
        time.sleep(CHECK_EVERY)


# ===================== قمتين / قاعين مع الترند (اختبار فقط، بلا إشارات) =====================
# شموع ساعتين: قمتين متقاربتين (≤0.3%) وعمق ≥0.5% ← بيع عند إغلاق تحت خط العنق إذا السعر تحت متوسط 20 يوم.
# القاعين بالعكس. وقف ورا القمة/القاع، والهدف قد ارتفاع النموذج، وأقصى مدة 60 شمعة. الإعدادات ثابتة بلا تعديل.
DT_W, DT_TOL, DT_DEPTH, DT_MA, DT_MAX = 3, 0.003, 0.005, 230, 60    # 230 شمعة ساعتين ≈ 20 يوم تداول
dt_bt = {"running": False}


def dt_data():
    """شموع ساعتين: Twelve Data (لحد 5000 شمعة)، وإذا ما مشي Yahoo ساعة مجمّعة"""
    df, src = None, ""
    if TD_KEY:
        try:
            with _td_lock:
                df = td_fetch("2h", size=5000)
            src = "XAU/USD (Twelve Data)"
        except Exception as e:
            print(f"[dtbt] twelvedata: {e}", flush=True)
    if df is None or len(df) < 1000:
        h1 = get_raw("1h", "720d")
        src = used.get("sym")
        idx = pd.DatetimeIndex(h1.index)
        h1.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        df = h1[["Open", "High", "Low", "Close"]].resample("2h").agg(OHLC).dropna()
    df = drop_holiday(df)
    if len(df) and df.index[-1] + pd.Timedelta(hours=2) > pd.Timestamp.now(tz="UTC"):
        df = df[:-1]                                   # الشمعة اللي لسا ما سكّرت
    return df, src


def dt_scan(df, d):
    """d=-1 قمتين (بيع)، d=1 قاعين (شراء). بيرجع [(شمعة الدخول، النتيجة $ للأونصة، مع الترند؟، شمعة الخروج، خلصت؟)]"""
    o, h, l, c = (df[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    ma = pd.Series(c).rolling(DT_MA).mean().values
    # القاعين = قمتين على السعر المقلوب
    O, H, L, C = (o, h, l, c) if d < 0 else (-o, -l, -h, -c)
    n = len(c)
    pv = [i for i in range(DT_W, n - DT_W) if H[i] == H[i - DT_W:i + DT_W + 1].max()]
    cand = []
    for k, z in enumerate(pv):
        found = None
        for y in pv[max(0, k - 4):k]:
            top = max(H[y], H[z])
            if not 5 <= z - y <= 40 or abs(H[z] - H[y]) > DT_TOL * abs(H[y]) or H[y + 1:z].max() > top:
                continue
            neck = L[y:z + 1].min()
            if top - neck >= DT_DEPTH * abs(neck):
                found = (top, neck)
                break
        if not found:
            continue
        top, neck = found
        tgt = neck - (top - neck)
        for i in range(z + DT_W, min(z + 25, n - 1)):  # القمة التانية ما بتتأكد إلا بعد DT_W شموع
            if C[i] > top:
                break
            if C[i] >= neck:
                continue
            if i >= DT_MA and C[i] > tgt:
                cand.append((i, float(top), float(tgt)))
            break
    out, busy = [], -1
    for i, top, tgt in sorted(cand):                   # حسب وقت الدخول الفعلي: صفقة وحدة بنفس الاتجاه
        if i <= busy:
            continue
        end = min(i + DT_MAX, n - 1)
        ex, done = C[end], end == i + DT_MAX
        for j in range(i + 1, end + 1):
            if H[j] >= top:                            # الوقف أولاً (الأسوأ)، ومع الفجوة على سعر الافتتاح
                ex, end, done = max(top, O[j]), j, True
                break
            if L[j] <= tgt:
                ex, end, done = tgt, j, True
                break
        out.append((i, float(C[i] - ex - SPREAD), bool((c[i] - ma[i]) * d > 0), end, done))
        busy = end
    return out


def dt_line(title, R, mid):
    if not R:
        return f"❌ {title}: ما طلعت صفقات", False
    r = [x[1] for x in R]
    a_, b_ = sum(x[1] for x in R if x[0] < mid), sum(x[1] for x in R if x[0] >= mid)
    ok = len(r) >= 20 and a_ > 0 and b_ > 0
    return (f"{'✅' if ok else '❌'} {title}\n"
            f"   {len(r)} صفقة | رابحة {100 * sum(x > 0 for x in r) / len(r):.0f}% | المتوسط {sum(r) / len(r):+.2f}$\n"
            f"   نص1 {a_:+.1f}$ | نص2 {b_:+.1f}$"), ok


def run_dt_bt(cid):
    try:
        reply(cid, "⏳ اختبار القمتين والقاعين على الذهب (شموع ساعتين)... ممكن ياخد دقيقة.")
        df, src = dt_data()
        if len(df) < DT_MA + 200:
            raise RuntimeError("البيانات قليلة")
        mid = DT_MA + (len(df) - DT_MA) // 2
        S_, B_ = dt_scan(df, -1), dt_scan(df, 1)
        w = sorted([x for x in S_ + B_ if x[2]])
        main_, ok = dt_line("قمتين + قاعين مع الترند (الفكرة الأساسية)", w, mid)
        info = [dt_line("قمتين مع الترند (بيع)", [x for x in S_ if x[2]], mid)[0],
                dt_line("قاعين مع الترند (شراء)", [x for x in B_ if x[2]], mid)[0],
                dt_line("الاثنين عكس الترند", sorted([x for x in S_ + B_ if not x[2]]), mid)[0]]
        reply(cid, "\n".join([
            "⛰️ نتيجة اختبار القمتين والقاعين 🥇",
            f"البيانات: {df.index[0]:%Y-%m-%d} ← {df.index[-1]:%Y-%m-%d} ({src}) | السبريد {SPREAD}$",
            "الأرقام بالدولار لكل أونصة (يعني لكل لوت 0.01)", "",
            main_, "", "للمعلومة بس:", *info, "",
            ("✅ نجحت حسب قاعدتك (≥20 صفقة + ربح بالنصين). الخطوة الجاية: ديمو بس لحد 30 صفقة."
             if ok else "❌ ما نجحت حسب قاعدتك. منتركها بلا تعديل."),
            "هاد اختبار بس، ما بيبعت توصيات. الرسوم الليلية مو محسوبة."]))
    except Exception as e:
        reply(cid, f"⛰️ خطأ بالاختبار: {e}")
    finally:
        dt_bt["running"] = False


# ---- السجل الصامت: نفس الفكرة على السوق الحي، بلا أي تنبيه وقت الدخول ----
# كل شي بينحسب من جديد من الشموع (ما في حفظ صفقات مفتوحة، ولا بينعرض إنه في صفقة مفتوحة).
# بيوصل خبر لصاحب البوت بس، وبعد ما تخلص الصفقة. الامتحان: أول 30 صفقة، بلا تعديل على الإعدادات.
DTL_START = pd.Timestamp("2026-12-27", tz="UTC")
DTL_GOAL = 30
DTL_ON = os.getenv("DTL_ON", "0") == "1"             # موقّف 31-12-2026: الفكرة فشلت على 2020-2025 (/dtold: 260 صفقة، +0.46$، نص1 -90.9$)
dtl = {"seen": None, "bar": None}


def dtl_closed():
    """الصفقات اللي دخلت بعد بداية السجل وخلصت (مع الترند بس)، مرتبة حسب وقت الخروج"""
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    now = pd.Timestamp.now(tz="UTC")
    size = min(5000, max(700, ((now - DTL_START).days + 60) * 12))
    with _td_lock:
        df = td_fetch("2h", size=size)
    df = drop_holiday(df)
    df = df[df.index >= DTL_START - pd.Timedelta(days=50)]      # بداية ثابتة: نفس النتيجة بكل مرة
    if len(df) and df.index[-1] + pd.Timedelta(hours=2) > now:
        df = df[:-1]
    out = []
    for d in (-1, 1):
        for i, usd, trend_ok, end, done in dt_scan(df, d):
            if done and trend_ok and df.index[i] >= DTL_START:
                out.append({"d": d, "usd": usd, "entry": float(df["Close"].iloc[i]),
                            "t0": df.index[i] + pd.Timedelta(hours=2), "t1": df.index[end] + pd.Timedelta(hours=2)})
    return sorted(out, key=lambda x: (x["t1"], x["t0"]))[:DTL_GOAL]


def dtl_text(R):
    L = ["📓 السجل الصامت — قمتين/قاعين مع الترند 🥇", f"خلص {len(R)} من {DTL_GOAL} صفقة | الأرقام لكل لوت 0.01"]
    for title, r in (("المجموع", [x["usd"] for x in R]), ("بيع", [x["usd"] for x in R if x["d"] < 0]),
                     ("شراء", [x["usd"] for x in R if x["d"] > 0])):
        L.append(f"{title}: {len(r)} صفقة | رابحة {sum(v > 0 for v in r)} | {sum(r):+.1f}$" if r else f"{title}: لسا ما في")
    if len(R) >= DTL_GOAL:
        L.append("✅ الامتحان خلص والنتيجة ربح." if sum(x["usd"] for x in R) > 0 else "❌ الامتحان خلص والنتيجة خسارة. منترك الفكرة.")
    L.append("السجل ما بيقول إذا في صفقة مفتوحة. بعد السبريد، وبلا الرسوم الليلية.")
    return "\n".join(L)


def dtl_step():
    now = pd.Timestamp.now(tz="UTC")
    bar = (now - pd.Timedelta(minutes=3)).floor("2h")
    if now < DTL_START or dtl["bar"] == bar:
        return
    journal_load()
    if not journal["loaded"]:
        return
    if dtl["seen"] is None:
        dtl["seen"] = int((journal["db"].get("dtl") or {}).get("seen") or 0)
    R = dtl_closed()
    dtl["bar"] = bar
    new = [k for k, x in enumerate(R) if x["t1"].timestamp() > dtl["seen"]]
    for k in new:
        x = R[k]
        reply(CHAT, f"📓 خلصت صفقة بالسجل الصامت ({k + 1}/{DTL_GOAL})\n"
                    f"{'بيع' if x['d'] < 0 else 'شراء'} من {x['entry']:.2f} ← {'ربح ✅' if x['usd'] > 0 else 'خسارة ❌'} {x['usd']:+.2f}$ (لكل 0.01)\n"
                    f"من {to_local(x['t0']):%d-%m %H:%M} لـ {to_local(x['t1']):%d-%m %H:%M}\n"
                    "هي صفقة خلصت، مو توصية.")
    if new:
        reply(CHAT, dtl_text(R))
        dtl["seen"] = int(R[-1]["t1"].timestamp())
        journal["db"]["dtl"] = {"seen": dtl["seen"]}
        journal_save()


def dtl_loop():
    time.sleep(90)
    while True:
        wait = 60
        try:
            dtl_step()
        except Exception as e:
            print(f"[dtlog] error: {e}", flush=True)
            wait = 600
        time.sleep(wait)


# ===================== فليب الدعم والمقاومة على H1 وH4 (اختبار فقط، بلا إشارات) =====================
# قمة/قاع واضح (5 شموع كل جهة) ← إغلاق وراه بـ0.2×ATR (خلال 100 شمعة) ← رجعة تلمسه خلال 20 شمعة وتسكّر باتجاه الصفقة.
# إذا سكّر السعر قبلها على الجهة الغلط من المستوى: الفليب فشل. مع الترند بس (متوسط 84 و200 على نفس الفريم).
# الوقف 0.5×ATR ورا المستوى (أقل شي 1×ATR و3$، وأكتر شي 3×ATR)، والهدف 2R، وأقصى مدة 60 شمعة. الإعدادات ثابتة بلا تعديل.
FL_W, FL_AGE, FL_RET, FL_MAX, FL_MA = 5, 100, 20, 60, 200
flip_bt = {"running": False}


def flip_data(tf):
    """شموع مسكّرة لفريم 1h أو 4h: Twelve Data (لحد 5000 شمعة)، وإذا ما مشي Yahoo ساعة"""
    hrs, df, src = int(tf[0]), None, ""
    if TD_KEY:
        try:
            with _td_lock:
                df = td_fetch(tf, size=5000)
            src = "Twelve Data"
        except Exception as e:
            print(f"[flipbt] twelvedata: {e}", flush=True)
    if df is None or len(df) < 1000:
        h1 = get_raw("1h", "720d")
        src = used.get("sym")
        idx = pd.DatetimeIndex(h1.index)
        h1.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        df = h1[["Open", "High", "Low", "Close"]]
        if hrs > 1:
            df = df.resample(tf).agg(OHLC).dropna()
    return flip_clean(df, hrs), src


def flip_clean(df, hrs):
    df = drop_holiday(df)
    # شموع الويكند الوهمية: بلشت بعد إغلاق الجمعة 17:00 وخلصت قبل افتتاح الأحد 18:00 (نيويورك)
    a = df.index.tz_convert("America/New_York").tz_localize(None)
    b = a + pd.Timedelta(hours=hrs)
    shut = ((a.weekday == 4) & (a.hour >= 17)) | (a.weekday == 5) | ((a.weekday == 6) & (b <= a.normalize() + pd.Timedelta(hours=18)))
    df = df[~np.asarray(shut) & (df["High"] > df["Low"]).values]
    if len(df) and df.index[-1] + pd.Timedelta(hours=hrs) > pd.Timestamp.now(tz="UTC"):
        df = df[:-1]                                   # الشمعة اللي لسا ما سكّرت
    return df


def flip_scan(df, d):
    """d=1 مقاومة صارت دعم (شراء)، d=-1 دعم صار مقاومة (بيع).
    بيرجع [(شمعة الدخول، النتيجة R بعد السبريد، المدة بالأيام)] للصفقات اللي خلصت بس."""
    o, h, l, c = (df[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    A = atr(df).values
    # البيع = شراء على السعر المقلوب
    O, H, L, C = (o, h, l, c) if d > 0 else (-o, -l, -h, -c)
    cs = pd.Series(C)
    m84, m200 = ema(cs, 84).values, ema(cs, 200).values
    n, cand = len(C), []
    for z in range(FL_W, n - FL_W):
        if H[z] != H[z - FL_W:z + FL_W + 1].max():
            continue
        lv = H[z]
        b = next((i for i in range(z + FL_W, min(z + FL_AGE + 1, n)) if C[i] > lv + 0.2 * A[i]), None)
        if b is None:
            continue
        for i in range(b + 1, min(b + FL_RET + 1, n)):
            if C[i] <= lv:                             # سكّر على الجهة الغلط: الفليب فشل
                break
            if not (L[i] <= lv + 0.3 * A[i] and C[i] > O[i]):
                continue
            sd = max(C[i] - (lv - 0.5 * A[i]), A[i], 3.0)
            if i >= FL_MA and C[i] > m200[i] and m84[i] > m200[i] and sd <= 3 * A[i]:
                cand.append((i, float(sd)))
            break                                      # أول رجعة بس لكل مستوى
    out, busy = [], -1
    for i, sd in sorted(cand):                         # صفقة وحدة بنفس الاتجاه
        if i <= busy:
            continue
        sl, tp, last_ = C[i] - sd, C[i] + 2 * sd, i + FL_MAX
        end = min(last_, n - 1)
        ex, done = C[end], end == last_
        for j in range(i + 1, end + 1):
            if L[j] <= sl:                             # الوقف أولاً (الأسوأ)، ومع الفجوة على سعر الافتتاح
                ex, end, done = min(sl, O[j]), j, True
                break
            if H[j] >= tp:
                ex, end, done = tp, j, True
                break
        busy = end
        if done:
            out.append((i, float((ex - C[i] - SPREAD) / sd), (df.index[end] - df.index[i]).total_seconds() / 86400))
    return out


def flip_line(title, R, mid):
    if not R:
        return f"❌ {title}: ما طلعت صفقات", False
    r = [x[1] for x in R]
    a_, b_ = sum(x[1] for x in R if x[0] < mid), sum(x[1] for x in R if x[0] >= mid)
    ok = len(r) >= 20 and a_ > 0 and b_ > 0
    return (f"{'✅' if ok else '❌'} {title}\n"
            f"   {len(r)} صفقة | رابحة {100 * sum(x > 0 for x in r) / len(r):.0f}% | المتوسط {sum(r) / len(r):+.2f}R | المجموع {sum(r):+.1f}R\n"
            f"   نص1 {a_:+.1f}R | نص2 {b_:+.1f}R"), ok


def run_flip_bt(cid):
    try:
        reply(cid, "⏳ اختبار الفليب (دعم ↔ مقاومة) على الذهب، فريم الساعة و4 ساعات... ممكن ياخد دقيقة.")
        L, good = ["🔃 نتيجة اختبار الفليب 🥇", f"بعد السبريد {SPREAD}$ | الهدف 2R | مع الترند بس"], []
        for tf, name in (("1h", "الساعة"), ("4h", "4 ساعات")):
            try:
                df, src = flip_data(tf)
                if len(df) < FL_MA + 300:
                    raise RuntimeError("البيانات قليلة")
                mid = FL_MA + (len(df) - FL_MA) // 2
                B_, S_ = flip_scan(df, 1), flip_scan(df, -1)
                txt, ok = flip_line(f"فليب على مستويات {name}", sorted(B_ + S_), mid)
                L += ["", txt]
                for t_, r in (("شراء", [x[1] for x in B_]), ("بيع", [x[1] for x in S_])):
                    L.append(f"   {t_}: {len(r)} صفقة | {sum(r):+.1f}R")
                L.append(f"   البيانات: {df.index[0]:%Y-%m-%d} ← {df.index[-1]:%Y-%m-%d} ({src})")
                if ok:
                    good.append(name)
                del df
            except Exception as e:
                L += ["", f"⚠️ {name}: {str(e)[:120]}"]
        L += ["", (f"✅ نجح حسب قاعدتك على: {' + '.join(good)} (≥20 صفقة + ربح بالنصين). الخطوة الجاية: ديمو بس لحد 30 صفقة."
                   if good else "❌ ما في فريم نجح حسب قاعدتك. منتركها بلا تعديل."),
              "هاد اختبار بس، ما بيبعت توصيات. الرسوم الليلية مو محسوبة."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🔃 خطأ بالاختبار: {e}")
    finally:
        flip_bt["running"] = False


# ---- نفس فليب الـ4 ساعات على سنين أقدم، ما شافها /flipbt (31-12-2026: 50 صفقة، +0.64R، من 5/2024) ----
FL_CUT = pd.Timestamp("2024-05-02", tz="UTC")


def flip_old_data():
    """شموع 4 ساعات قبل FL_CUT: لحد 10000 شمعة على طلبين"""
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], FL_CUT
    for k in range(2):
        try:
            with _td_lock:
                d = td_fetch("4h", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
        except Exception as e:
            if not parts:
                raise
            print(f"[flipold] {e}", flush=True)        # ما في بيانات أقدم: منكمّل باللي عنا
            break
        d = d[d.index < end]
        if d.empty:
            break
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما عنده بيانات قبل 5/2024")
    return flip_clean(pd.concat(parts), 4)


def run_flip_old(cid):
    try:
        reply(cid, "⏳ اختبار فليب الـ4 ساعات على السنين الأقدم (قبل 5/2024)... ممكن ياخد دقيقتين.")
        df = flip_old_data()
        if len(df) < FL_MA + 300:
            raise RuntimeError(f"البيانات القديمة قليلة ({len(df)} شمعة)")
        mid = FL_MA + (len(df) - FL_MA) // 2
        B_, S_ = flip_scan(df, 1), flip_scan(df, -1)
        A_ = sorted(B_ + S_)
        txt, ok = flip_line("فليب على مستويات 4 ساعات", A_, mid)
        L = ["🕰️ نتيجة الفليب على السنين الأقدم 🥇", f"بعد السبريد {SPREAD}$ | الهدف 2R | نفس الإعدادات بلا أي تعديل", "", txt]
        for t_, r in (("شراء", [x[1] for x in B_]), ("بيع", [x[1] for x in S_])):
            L.append(f"   {t_}: {len(r)} صفقة | {sum(r):+.1f}R")
        years = {}
        for x in A_:
            years.setdefault(df.index[x[0]].year, []).append(x[1])
        L += ["", "حسب السنة:"] + [f"   {y}: {len(r)} صفقة | {sum(r):+.1f}R" for y, r in sorted(years.items())]
        if A_:
            L.append(f"مدة الصفقة بالمتوسط: {sum(x[2] for x in A_) / len(A_):.1f} يوم")
        L += [f"البيانات: {df.index[0]:%Y-%m-%d} ← {df.index[-1]:%Y-%m-%d} (Twelve Data)", "",
              ("✅ نجح كمان على السنين الأقدم (≥20 صفقة + ربح بالنصين). الخطوة الجاية: إشارات ديمو بس."
               if ok else "❌ ما نجح على السنين الأقدم حسب قاعدتك. منتركه بلا تعديل."),
              "هاد اختبار بس، ما بيبعت توصيات. الرسوم الليلية مو محسوبة."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🕰️ خطأ بالاختبار: {str(e)[:200]}")
    finally:
        flip_bt["running"] = False


# ===================== قمتين / قاعين على سنين أقدم (اختبار فقط، بلا إشارات) =====================
# نفس dt_scan بلا أي تعديل، على شموع ساعتين قبل 24-10-2025 (ما شافها /dtbt: 61 صفقة، +15.20$).
# الحكم على البيانات بلا شموع الويكند الوهمية، لأنه ما فينا نتداول والسوق مسكّر. /dtbt ما كان يشيلها، فمنعيد كمان فترته منظّفة (معلومة بس).
DTO_CUT = pd.Timestamp("2025-10-24", tz="UTC")
DTO_REQ = 5                                            # 5 × 5000 شمعة ساعتين ≈ 6 سنين


def dt_old_data():
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], DTO_CUT
    for k in range(DTO_REQ):
        if k:
            time.sleep(12)                             # برا القفل: منترك مجال لطلبات البوت الحي
        d = None
        for att in range(2):
            try:
                with _td_lock:
                    d = td_fetch("2h", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
                break
            except Exception as e:
                print(f"[dtold] {e}", flush=True)
                if att:
                    if not parts:
                        raise
                else:
                    time.sleep(65)
        if d is None:
            break
        d = d[d.index < end]
        if d.empty:
            break
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما عنده بيانات أقدم")
    return pd.concat(parts)


def dt_with(df):
    """(كل صفقات مع الترند اللي خلصت مرتبة، البيع، الشراء، نص الفترة)"""
    S_, B_ = ([x for x in dt_scan(df, d) if x[2] and x[4]] for d in (-1, 1))
    return sorted(S_ + B_), S_, B_, DT_MA + (len(df) - DT_MA) // 2


def run_dt_old(cid):
    try:
        reply(cid, "⏳ اختبار القمتين والقاعين على سنين أقدم (قبل 24-10-2025)... ممكن ياخد 2-4 دقايق.")
        raw = dt_old_data()
        df = flip_clean(raw, 2)
        if len(df) < DT_MA + 500:
            raise RuntimeError(f"البيانات القديمة قليلة ({len(df)} شمعة)")
        A_, S_, B_, mid = dt_with(df)
        txt, ok = dt_line("قمتين + قاعين مع الترند", A_, mid)
        px = df["Close"].values
        L = ["🕰️ ⛰️ القمتين والقاعين على سنين أقدم 🥇", f"بعد السبريد {SPREAD}$ | دولار لكل لوت 0.01 | نفس الإعدادات بلا أي تعديل", "", txt]
        for t_, r in (("بيع", S_), ("شراء", B_)):
            L.append(f"   {t_}: {len(r)} صفقة | {sum(x[1] for x in r):+.1f}$")
        if A_:
            L += [f"   أكبر خسارة بصفقة {min(x[1] for x in A_):+.1f}$ | أكبر نزول {stats([x[1] for x in A_])['dd']:.1f}$",
                  f"   المتوسط من سعر الذهب: {100 * sum(x[1] / px[x[0]] for x in A_) / len(A_):+.2f}%"]
        years = {}
        for x in A_:
            years.setdefault(df.index[x[0]].year, []).append(x[1])
        L += ["", "حسب السنة:"] + [f"   {y}: {len(r)} صفقة | {sum(r):+.1f}$" for y, r in sorted(years.items())]
        L += [f"البيانات: {df.index[0]:%Y-%m-%d} ← {df.index[-1]:%Y-%m-%d} (Twelve Data)", "", "للمعلومات بس (ما بتغيّر الحكم):",
              f"شموع ويكند وهمية انشالت: {len(raw) - len(df)} من {len(raw)}"]
        w0 = drop_holiday(raw)
        L.append(dt_line("السنين الأقدم متل /dtbt (بلا تنظيف)", dt_with(w0)[0], dt_with(w0)[3])[0])
        try:
            n0, src = dt_data()
            n1 = flip_clean(n0, 2)
            r1 = dt_with(n1)
            L.append(dt_line(f"فترة /dtbt منظّفة ({n1.index[0]:%Y-%m-%d} ← {n1.index[-1]:%Y-%m-%d})", r1[0], r1[3])[0])
        except Exception as e:
            L.append(f"⚠️ فترة /dtbt: {str(e)[:100]}")
        L += ["", ("✅ نجح كمان على السنين الأقدم (≥20 صفقة + ربح بالنصين). السجل الصامت بيكمّل لـ 30 صفقة."
                   if ok else "❌ ما نجح على السنين الأقدم حسب قاعدتك."),
              "هاد اختبار بس، ما بيبعت توصيات. الرسوم الليلية مو محسوبة."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🕰️ خطأ بالاختبار: {str(e)[:200]}")
    finally:
        dt_bt["running"] = False


# ===================== التوصيات القوية 🚨 على سنين أقدم (اختبار فقط، بلا إشارات) =====================
# نفس evaluate() ونفس القاعدة (2 من 3) بلا أي تعديل، وصفقة وحدة بنفس الوقت متل البوت الحي.
# الحكم على ما قبل 14-10-2024 بس: /optimize و/validate شافوا اللي بعده لما اخترنا القاعدة. وهون منخصم السبريد (قبل ما كان ينخصم).
SO_CUT = pd.Timestamp("2024-10-14", tz="UTC")
SO_REQ = 10                                            # 10 × 5000 شمعة ساعة: من هلأ لحوالي 2020


def so_data():
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], pd.Timestamp.now(tz="UTC").floor("1h")
    for k in range(SO_REQ):
        if k:
            time.sleep(12)                             # برا القفل: منترك مجال لطلبات البوت الحي
        d = None
        for att in range(2):
            try:
                with _td_lock:
                    d = td_fetch("1h", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
                break
            except Exception as e:
                print(f"[strongold] {e}", flush=True)
                if att:
                    if not parts or parts[0].index[0] > SO_CUT - pd.Timedelta(days=365):
                        raise                          # ناقص من النص: ما منحكم على بيانات مقطوعة
                else:
                    time.sleep(65)
        if d is None:
            break
        d = d[d.index < end]
        if d.empty:
            break
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما عنده بيانات أقدم")
    return flip_clean(pd.concat(parts), 1)


def so_prefilter(raw):
    """شموع ممكن يطلع فيها توصية قوية (اتجاه H4 وD1 مو عكسه، و2 من 3). نفس حساب evaluate() بس سريع."""
    o, c = raw["Open"].values.astype(float), raw["Close"].values.astype(float)
    e21, a = ema(raw["Close"], 21).values, atr(raw).values
    h4, d1 = raw.resample("4h").agg(OHLC).dropna(), raw.resample("1D").agg(OHLC).dropna()
    p4 = h4.index.searchsorted(raw.index.floor("4h"))
    p1 = d1.index.searchsorted(raw.index.floor("1D"))
    c1, seen, T4, E4, out = d1[["Close"]], {}, {}, {}, []

    def eng(O, C):
        if C[0] < O[0] and C[1] > O[1] and C[1] >= O[0] and O[1] <= C[0]:
            return 1
        return -1 if C[0] > O[0] and C[1] < O[1] and C[1] <= O[0] and O[1] >= C[0] else 0

    for i in range(300, len(raw) - 2):
        s_ = max(0, i - 1500)
        k4, k1, f1 = p4[i], p1[i], p1[s_]
        if k1 - f1 + 1 < 60 or k4 - p4[s_] + 1 < 60:
            continue
        if k4 not in T4:
            T4[k4] = trend(h4.iloc[max(0, k4 - 376):k4 + 1])
            E4[k4] = eng(h4["Open"].values[k4 - 2:k4], h4["Close"].values[k4 - 2:k4])
        d = T4[k4]
        if d == 0:
            continue
        if (f1, k1) not in seen:
            seen[(f1, k1)] = trend(c1.iloc[f1:k1 + 1])
        td = seen[(f1, k1)]
        if td == -d:
            continue
        got = (td == d) + (E4[k4] == d or eng(o[i - 2:i], c[i - 2:i]) == d) + (d * (o[i] - e21[i - 1]) > 2 * a[i - 1])
        if got >= 2:
            out.append(i)
    return out


def so_eval(raw, i, memo):
    """نفس طريقة /backtest و/revgbt: آخر 1500 شمعة ساعة، والشمعة الحالية على سعر الافتتاح"""
    if i not in memo:
        w = raw.iloc[max(0, i - 1500):i + 1].copy()
        o = float(w["Open"].iloc[-1])
        for k in ("Open", "High", "Low", "Close"):
            w.iloc[-1, w.columns.get_loc(k)] = o
        h4, d1 = w.resample("4h").agg(OHLC).dropna(), w.resample("1D").agg(OHLC).dropna()
        t = raw.index[i]
        r = evaluate(d1, w, h4, None, o, t.hour, today=t.date(), ts=t)
        memo[i] = (r["dir"], r["entry"], r["sl"], r["tp1"], r["tp"]) if r["dir"] and r["elite"] else None
    return memo[i]


def so_run(raw, cand, memo, ok_time, tr, on_step=None):
    """صفقة وحدة مفتوحة، ونفس الاتجاه بعد ساعة على الأقل، وانتهاء بعد 24 ساعة. بيرجع [(الشمعة، الاتجاه، R بعد السبريد)]"""
    out, free, last_d, last_x = [], 0, None, -99
    for n_, i in enumerate(cand):
        if on_step:
            on_step(n_)
        if i < free or not ok_time(raw.index[i]):
            continue
        s_ = so_eval(raw, i, memo)
        if not s_:
            continue
        d, e, sl, t1, tp = s_
        if d == last_d and i - last_x < 2:
            continue
        R, j = sim_trade(raw, i, d, e, sl, t1, tp, 24, tr=tr, gap=True)
        out.append((i, d, float(R - SPREAD / abs(e - sl))))
        free, last_d, last_x = j + 1, d, j
    return out


def run_strong_old(cid):
    try:
        reply(cid, "⏳ اختبار التوصيات القوية 🚨 على سنين أقدم (قبل 14-10-2024). تحميل البيانات 2-4 دقايق، وبعدها الحساب ممكن ياخد 10-40 دقيقة. لا تعيد الأمر.")
        raw = so_data()
        cand, memo = so_prefilter(raw), {}
        if raw.index[0] > SO_CUT - pd.Timedelta(days=365):
            raise RuntimeError(f"البيانات بتبلّش من {raw.index[0]:%Y-%m-%d} بس، ما بتكفي")
        told = {"half": False}

        def step(n_):
            if not told["half"] and n_ > len(cand) // 2:
                told["half"] = True
                reply(cid, "⏳ التوصيات القوية: خلص نص الحساب...")

        T = so_run(raw, cand, memo, live_ok, trail["on"], step)
        old = [x for x in T if raw.index[x[0]] < SO_CUT]
        new_ = [x[2] for x in T if raw.index[x[0]] >= SO_CUT]
        R = [x[2] for x in old]
        m = len(R) // 2
        ok = len(R) >= 20 and sum(R[:m]) > 0 and sum(R[m:]) > 0
        L = ["🕰️ 🚨 التوصيات القوية على سنين أقدم 🥇",
             f"بعد السبريد {SPREAD}$ | {'على مدار الساعة' if allday['on'] else 'لندن+نيويورك'} | {'وقف متحرك' if trail['on'] else 'وقف ثابت'} بعد الهدف 1 | بلا أي تعديل",
             "", f"{'✅' if ok else '❌'} {line(R)}"]
        if m:
            L += [f"   نص1 {stats(R[:m])['avg']:+.2f}R | نص2 {stats(R[m:])['avg']:+.2f}R",
                  f"   المجموع {sum(R):+.1f}R | أكبر نزول {stats(R)['dd']:.1f}R"]
        for t_, d in (("شراء", 1), ("بيع", -1)):
            L.append(f"   {t_}: {line([x[2] for x in old if x[1] == d])}")
        years = {}
        for x in old:
            years.setdefault(raw.index[x[0]].year, []).append(x[2])
        L += ["", "حسب السنة:"] + [f"   {y}: {len(r)} صفقة | {sum(r):+.1f}R" for y, r in sorted(years.items())]
        L += [f"البيانات: {raw.index[0]:%Y-%m-%d} ← {SO_CUT:%Y-%m-%d} (Twelve Data)", "",
              "للمعلومات بس (ما بتغيّر الحكم):",
              f"   من {SO_CUT:%d-%m-%Y} لهلأ: {line(new_)}"]
        for lbl, f_, tr in ((("وقف ثابت" if trail["on"] else "وقف متحرك"), live_ok, not trail["on"]),
                            ("لندن+نيويورك بس", lambda t: SESSION[0] <= t.hour < SESSION[1], trail["on"])):
            X = so_run(raw, [i for i in cand if raw.index[i] < SO_CUT], memo, f_, tr)
            L.append(f"   السنين الأقدم، {lbl}: {line([x[2] for x in X])}")
        L += ["⚠️ تقريبي: بلا بيانات M15، وبلا فلتر الأخبار ولا المراجعة الذكية.", "",
              ("✅ نجحت كمان على السنين الأقدم (≥20 صفقة + ربح بالنصين). بتضل شغالة، ديمو."
               if ok else "❌ ما نجحت على السنين الأقدم حسب قاعدتك. ابعت النتيجة لـ Claude ليطفيها."),
              "هاد اختبار بس، ما غيّر شي بالإشارات."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🕰️ خطأ بالاختبار: {str(e)[:200]}")
    finally:
        bt["running"] = False


# ===================== "مع الترند 📈" على فترات أقدم (اختبار فقط، بلا إشارات) =====================
# نفس شروط trend_eval و/scalpbt بلا أي تعديل، على شموع M15 قبل 19-10-2026 (ما شافها اختبار 31-12: 87 صفقة، +0.29R).
TO_CUT = pd.Timestamp("2026-10-19", tz="UTC")
TO_REQ = 14                                            # 14 × 5000 شمعة M15 ≈ سنتين ونص
trold = {"running": False}


def trold_data(cut=None, req=None):
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], cut if cut is not None else TO_CUT
    for k in range(req or TO_REQ):
        if k:
            time.sleep(12)                             # برا القفل: منترك مجال لطلبات البوت الحي
        d = None
        for att in range(2):
            try:
                with _td_lock:
                    d = td_fetch("15min", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
                break
            except Exception as e:
                print(f"[trendold] {e}", flush=True)
                if att:
                    if not parts:
                        raise
                else:
                    time.sleep(65)
        if d is None:
            break
        d = d[d.index < end]
        if d.empty:
            break
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما عنده بيانات أقدم")
    return flip_clean(pd.concat(parts), 0.25)


def trold_big(raw, fr, n, need):
    """اتجاه آخر شمعة كبيرة مكتملة عند كل شمعة M15 (بدون نظر للمستقبل)، بنفس طول النافذة تبع /scalpbt"""
    big = raw.resample(fr).agg(OHLC).dropna()
    T = np.zeros(len(big) + 1, dtype=int)              # T[k] = الاتجاه لما يكون في k شمعة مكتملة
    for k in range(need - 1, len(big) + 1):
        w = big.iloc[max(0, k - n):k]
        T[k] = trend(pd.concat([w, w.iloc[-1:]]))      # trend() بتقرا الشمعة قبل الأخيرة
    return T[big.index.searchsorted(raw.index.floor(fr), side="left")]


def trold_signals(raw):
    """نفس trend_eval بس محسوب مرة وحدة: {رقم شمعة الدخول: (الاتجاه، مسافة الوقف)}"""
    t1, t4 = trold_big(raw, "1h", 300, 60), trold_big(raw, "4h", 120, 60)
    o, h, l, c = (raw[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    e, a = ema(raw["Close"], 21).values, atr(raw).values
    out = {}
    for i in range(250, len(raw) - 2):
        t, j = int(t1[i]), i - 1
        if t == 0 or t4[i] != t or not a[j] > 0:
            continue
        ext = l[j] <= e[j] + 0.3 * a[j] if t == 1 else h[j] >= e[j] - 0.3 * a[j]
        if ext and 0 < (c[j] - e[j]) * t < a[j] and (c[j] - o[j]) * t > 0:
            out[i] = (t, max(1.2 * a[j], 3.0))
    return out


def trold_pass(raw, sigs, tr, ok_time):
    """صفقة وحدة بنفس الوقت، نفس قواعد _bt_pass. بيرجع [(رقم الشمعة، الاتجاه، R بعد السبريد)]"""
    out, last_i, busy = [], {1: -99, -1: -99}, -1
    for i, (d, sd) in sorted(sigs.items()):
        if not ok_time(raw.index[i]) or i - last_i[d] < 4:
            continue
        last_i[d] = i
        if busy > i:
            continue
        en = float(raw["Open"].iloc[i])
        R, busy = sim_trade(raw, i, d, en, en - d * sd, en + d * sd, en + 2 * d * sd, 16, tr)
        out.append((i, d, float(R - SPREAD / sd)))
    return out


def run_trend_old(cid):
    try:
        reply(cid, "⏳ اختبار 📈 مع الترند على فترات أقدم (قبل 19-10-2026). تحميل البيانات لحاله بياخد 3-6 دقايق...")
        raw = trold_data()
        if len(raw) < 3000:
            raise RuntimeError(f"البيانات القديمة قليلة ({len(raw)} شمعة)")
        sigs = trold_signals(raw)
        sess = lambda t: SESSION[0] <= t.hour < SESSION[1]
        A_ = trold_pass(raw, sigs, trail["on"], sess)
        R = [x[2] for x in A_]
        m = len(R) // 2
        ok = len(R) >= 20 and sum(R[:m]) > 0 and sum(R[m:]) > 0
        L = ["🕰️ 📈 مع الترند على فترات أقدم 🥇",
             f"بعد السبريد {SPREAD}$ | لندن+نيويورك | {'وقف متحرك' if trail['on'] else 'وقف ثابت'} بعد الهدف 1 | بلا أي تعديل",
             "", f"{'✅' if ok else '❌'} {line(R)}"]
        if m:
            L += [f"   نص1 {stats(R[:m])['avg']:+.2f}R | نص2 {stats(R[m:])['avg']:+.2f}R",
                  f"   المجموع {sum(R):+.1f}R | أكبر نزول {stats(R)['dd']:.1f}R"]
        for t_, d in (("شراء", 1), ("بيع", -1)):
            L.append(f"   {t_}: {line([x[2] for x in A_ if x[1] == d])}")
        per = {}
        for x in A_:
            q = raw.index[x[0]]
            per.setdefault((q.year, (q.month - 1) // 3 + 1), []).append(x[2])
        L += ["", "حسب ربع السنة:"] + [f"   {y} ربع {q}: {len(r)} صفقة | {sum(r):+.1f}R" for (y, q), r in sorted(per.items())]
        L += ["", "للمعلومات بس (ما بتغيّر الحكم):",
              f"   {'وقف ثابت' if trail['on'] else 'وقف متحرك'}: " + line([x[2] for x in trold_pass(raw, sigs, not trail["on"], sess)])]
        if allday["on"]:
            L.append("   على مدار الساعة (متل البوت الحي): " + line([x[2] for x in trold_pass(raw, sigs, trail["on"], live_ok)]))
        L += [f"البيانات: {raw.index[0]:%Y-%m-%d} ← {raw.index[-1]:%Y-%m-%d} (Twelve Data)", "",
              ("✅ نجح كمان على الفترات الأقدم (≥20 صفقة + ربح بالنصين). الخطوة الجاية: ديمو بس لحد 30 صفقة."
               if ok else "❌ ما نجح على الفترات الأقدم حسب قاعدتك. منتركه مطفي بلا تعديل."),
              "هاد اختبار بس، ما بيبعت توصيات."]
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🕰️ خطأ بالاختبار: {str(e)[:200]}")
    finally:
        trold["running"] = False


# ===================== البتكوين ₿ وORB الفاشل 🔁 على سنين أقدم: /oldbt =====================
# نفس شروط الإشارات الحية بلا أي تعديل، على فترة ما شافها /btcbt (سنة 12-2025 ← 12-2026) ولا /orbbt (من 10-2026).
# يلي بيفشل بينطفى لحاله (متفق عليه 31-12-2026).
OB_BTC_FROM, OB_BTC_CUT = pd.Timestamp("2019-01-01", tz="UTC"), pd.Timestamp("2025-12-01", tz="UTC")
OB_ORB_CUT = pd.Timestamp("2026-10-01", tz="UTC")
oldbt = {"running": False}


def ob_btc_data():
    """شموع ساعة BTC-USD من Coinbase بين التاريخين (300 شمعة بالطلب)"""
    out, a = [], OB_BTC_FROM
    while a < OB_BTC_CUT:
        b = min(a + pd.Timedelta(hours=299), OB_BTC_CUT - pd.Timedelta(hours=1))
        for att in range(4):
            try:
                j = requests.get(BTC_CB, params={"granularity": 3600, "start": a.isoformat(), "end": b.isoformat()},
                                 headers={"User-Agent": "gold-bot"}, timeout=20).json()
                if not isinstance(j, list):
                    raise RuntimeError(str(j)[:150])
                break
            except Exception as e:
                if att == 3:
                    raise                              # ناقص من النص: ما منحكم على بيانات مقطوعة
                print(f"[oldbt] coinbase: {e}", flush=True)
                time.sleep(3 * (att + 1))
        if j:
            out.append(pd.DataFrame(j, columns=["t", "Low", "High", "Open", "Close", "V"]))
        a = b + pd.Timedelta(hours=1)
        time.sleep(0.25)
    if not out:
        raise RuntimeError("Coinbase ما رجّع بيانات")
    df = pd.concat(out).drop_duplicates("t")
    df.index = pd.to_datetime(df["t"], unit="s", utc=True)
    return df[["Open", "High", "Low", "Close"]].astype(float).sort_index()


def ob_btc_run(X):
    """نفس run_btc_bt، بس الخروج على الافتتاح إذا الشمعة فتحت ورا الوقف. بيرجع [(الشمعة، الاتجاه، R بلا تكلفة، التكلفة بالـR)]"""
    out, i, n, cool = [], 250, len(X["c"]), 0
    while i < n - 1:
        s_ = btc_eval(X, i) if i >= cool else None
        if not s_:
            i += 1
            continue
        d, e, sl, be, risk = s_["dir"], s_["entry"], s_["sl"], False, s_["risk"]
        j, R = min(i + BTC_MAXBARS, n - 1), None
        for k in range(i + 1, min(i + 1 + BTC_MAXBARS, n)):
            hi, lo = X["h"][k], X["l"][k]
            if (lo <= sl) if d == 1 else (hi >= sl):
                j, R = k, ((min(sl, X["o"][k]) if d == 1 else max(sl, X["o"][k])) - e) * d / risk
                break
            if (hi >= s_["tp"]) if d == 1 else (lo <= s_["tp"]):
                j, R = k, 2.0
                break
            if not be and ((hi >= s_["tp1"]) if d == 1 else (lo <= s_["tp1"])):
                be, sl = True, e
        if R is None:
            R = (X["c"][j] - e) * d / risk
        out.append((i, d, float(R), float(BTC_COST * e / risk)))
        i, cool = j + 1, j + 5
    return out


def ob_orb_run(raw, tr):
    """ORB الفاشل بكل الاتجاهات متل البوت الحي. بيرجع [(الشمعة، الاتجاه، R بعد السبريد، الجلسة)]"""
    idx, out, busy = _utc_idx(raw), [], -1
    for day in sorted({t.date() for t in idx}):
        if day.weekday() >= 5:
            continue
        for sess in ORB_SESS:
            op = orb_open(sess, day)
            k0 = int(idx.searchsorted(op))
            if k0 < 60 or k0 >= len(raw) - 20:
                continue
            res = orb_scan(raw.iloc[k0 - 60:min(k0 + ORB_WIN // 15 + 2, len(raw))], op, 0)
            s_ = res.get("fail") if res else None
            if not s_:
                continue
            i = k0 - 60 + s_["i"]
            if i <= busy or i + 2 >= len(raw):
                continue
            R, busy = sim_trade(raw, i + 1, s_["dir"], s_["entry"], s_["sl"], s_["tp1"], s_["tp"], ORB_MAXBARS, tr=tr, gap=True)
            out.append((i, s_["dir"], float(R - SPREAD / abs(s_["entry"] - s_["sl"])), sess))
    return out


def ob_report(title, T, idx):
    """T: [(الشمعة، الاتجاه، R)]. بيرجع (الأسطر، نجح؟)"""
    R = [x[2] for x in T]
    m = len(R) // 2
    ok = len(R) >= 20 and sum(R[:m]) > 0 and sum(R[m:]) > 0
    L = [title, "", f"{'✅' if ok else '❌'} {line(R)}"]
    if m:
        L += [f"   نص1 {stats(R[:m])['avg']:+.2f}R | نص2 {stats(R[m:])['avg']:+.2f}R",
              f"   المجموع {sum(R):+.1f}R | أكبر نزول {stats(R)['dd']:.1f}R"]
    for t_, d in (("شراء", 1), ("بيع", -1)):
        L.append(f"   {t_}: {line([x[2] for x in T if x[1] == d])}")
    years = {}
    for x in T:
        years.setdefault(idx[x[0]].year, []).append(x[2])
    L += ["", "حسب السنة:"] + [f"   {y}: {len(r)} صفقة | {sum(r):+.1f}R" for y, r in sorted(years.items())]
    L.append(f"البيانات: {idx[0]:%Y-%m-%d} ← {idx[-1]:%Y-%m-%d}")
    return L, ok


def run_old_bt(cid, with_btc=True):
    try:
        reply(cid, "⏳ اختبار البتكوين ₿ وORB الفاشل 🔁 على سنين أقدم. بتوصلك رسالتين، ممكن ياخد 10-25 دقيقة. لا تعيد الأمر."
              if with_btc else "⏳ اختبار ORB الفاشل 🔁 على فترات أقدم. ممكن ياخد 5-15 دقيقة. لا تعيد الأمر.")
        try:
            if not with_btc:
                raise StopIteration
            h1 = ob_btc_data()
            X = btc_prep(h1)
            T = ob_btc_run(X)
            L, ok = ob_report(f"🕰️ ₿ البتكوين على سنين أقدم (بعد تكلفة {BTC_COST * 100:.2f}%، بلا أي تعديل)",
                              [(i, d, r - c_) for i, d, r, c_ in T], h1.index)
            L += [f"للمعلومات: لو التكلفة ضعفين: {line([r - 2 * c_ for _, _, r, c_ in T])}", ""]
            if ok:
                L.append("✅ نجح كمان على السنين الأقدم. بيضل متل ما هو، ديمو بس.")
            else:
                had = btc["sig"] is not None
                btc.update(on=False, sig=None, be=False, t0=None, t_open=None)
                btc_persist()
                L.append("❌ ما نجح حسب قاعدتك ← طفّيت إشارات البتكوين (بتضل مطفية بعد إعادة التشغيل)."
                         + ("\n⚠️ كان في صفقة بتكوين مفتوحة ووقفت متابعتها، تابعها بنفسك." if had else ""))
            reply(cid, "\n".join(L))
            del h1, X
            gc.collect()
        except StopIteration:
            pass
        except Exception as e:
            reply(cid, f"₿ خطأ باختبار البتكوين: {str(e)[:200]}")
        raw = trold_data(OB_ORB_CUT)
        if len(raw) < 20000:
            raise RuntimeError(f"بيانات الذهب القديمة قليلة ({len(raw)} شمعة)")
        T = ob_orb_run(raw, False)
        L, ok = ob_report(f"🕰️ 🔁 ORB الفاشل على فترات أقدم (بعد السبريد {SPREAD}$، الوقف على الدخول بعد الهدف 1، بلا أي تعديل)", T, raw.index)
        for k, v in ORB_SESS.items():
            L.append(f"   {v[0]}: {line([x[2] for x in T if x[3] == k])}")
        L += [f"للمعلومات: مع وقف متحرك: {line([x[2] for x in ob_orb_run(raw, True)])}", ""]
        if ok:
            L.append("✅ نجح كمان على الفترات الأقدم. بيضل متل ما هو، ديمو بس.")
        else:
            orb["fail"] = False
            L.append("❌ ما نجح حسب قاعدتك ← طفّيت ORB الفاشل لحد إعادة التشغيل. ابعت النتيجة لـ Claude ليثبّت الإطفاء.")
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"🔁 خطأ باختبار ORB: {str(e)[:200]}")
    finally:
        oldbt["running"] = False


# ===================== عكس الشمعة الكبيرة ⏱ على فترات أقدم: /g15old =====================
# نفس شروط /g15bt و/g15 بلا أي تعديل، على شموع M15 قبل 1-10-2026 (/g15bt شاف من 9-10-2026: 101 صفقة، +1.72$).
g15o = {"running": False}


def g15o_scan(raw, stop=False):
    """بيرجع [(الشمعة، الاتجاه، الربح $ للأونصة قبل السبريد)]. stop: مع وقف الطوارئ تبع الإشارة الحية"""
    o, h, l, c = (raw[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    pc = np.r_[c[0], c[:-1]]
    a = pd.Series(np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))).rolling(14).mean().values
    rng, body, step = h - l, c - o, pd.Timedelta(minutes=15)
    big = rng > GK_BIG * a
    sig = np.where(big & (body > 0) & (c > h - 0.2 * rng), -1, np.where(big & (body < 0) & (c < l + 0.2 * rng), 1, 0))
    out, last_ = [], -1
    for i in np.nonzero(sig)[0]:
        j = i + 1
        if i < 200 or i <= last_ or j >= len(c) or raw.index[j] - raw.index[i] != step:
            continue                                   # السوق سكّر بعد الإشارة: ما في 15 دقيقة نتداولها
        d, ex = int(sig[i]), c[j]
        if stop:
            sl = c[i] - d * GK_EMERG * a[i]
            if (l[j] <= sl) if d == 1 else (h[j] >= sl):
                ex = min(sl, o[j]) if d == 1 else max(sl, o[j])
        out.append((int(i), d, float(d * (ex - c[i]))))
        last_ = j
    return out


def run_g15_old(cid):
    try:
        reply(cid, "⏳ اختبار عكس الشمعة الكبيرة ⏱ على فترات أقدم (قبل 1-10-2026). بياخد 3-6 دقايق...")
        raw = trold_data(OB_ORB_CUT)
        if len(raw) < 20000:
            raise RuntimeError(f"البيانات القديمة قليلة ({len(raw)} شمعة)")
        T = g15o_scan(raw)
        R = [x[2] - SPREAD for x in T]
        m = len(R) // 2
        ok = len(R) >= 20 and sum(R[:m]) > 0 and sum(R[m:]) > 0

        def ln(r):
            return (f"{len(r)} صفقة | رابحة {100 * sum(x > 0 for x in r) / len(r):.0f}% | المتوسط {sum(r) / len(r):+.2f}$ | المجموع {sum(r):+.0f}$"
                    if r else "لا صفقات")
        days = max((raw.index[-1] - raw.index[0]).days, 1)
        L = ["🕰️ ⏱ عكس الشمعة الكبيرة على فترات أقدم 🥇",
             f"دخول وخروج بعد 15 دقيقة | بعد السبريد {SPREAD}$ | دولار لكل لوت 0.01 | بلا أي تعديل",
             "", f"{'✅' if ok else '❌'} {ln(R)}", f"   نص1 {sum(R[:m]):+.1f}$ | نص2 {sum(R[m:]):+.1f}$ | ~{len(R) / days * 7:.0f}/أسبوع"]
        if R:
            L.append(f"   أكبر خسارة بصفقة {min(R):+.1f}$ | أكبر نزول {stats(R)['dd']:.0f}$")
        for t_, d in (("شراء", 1), ("بيع", -1)):
            L.append(f"   {t_}: {ln([x[2] - SPREAD for x in T if x[1] == d])}")
        per = {}
        for x in T:
            q = raw.index[x[0]]
            per.setdefault((q.year, (q.month - 1) // 3 + 1), []).append(x[2] - SPREAD)
        L += ["", "حسب ربع السنة:"] + [f"   {y} ربع {q}: {len(r)} صفقة | {sum(r):+.1f}$" for (y, q), r in sorted(per.items())]
        L += ["", "للمعلومات بس (ما بتغيّر الحكم):",
              f"   مع وقف الطوارئ (متل الإشارة الحية): {ln([x[2] - SPREAD for x in g15o_scan(raw, True)])}",
              f"   لو السبريد ضعفين وقت الشمعة الكبيرة: {ln([x[2] - 2 * SPREAD for x in T])}",
              f"البيانات: {raw.index[0]:%Y-%m-%d} ← {raw.index[-1]:%Y-%m-%d} (Twelve Data)", ""]
        if ok:
            L.append("✅ نجح كمان على الفترات الأقدم. الخطوة الجاية: ديمو بس لحد 30 صفقة.")
        else:
            if not gk["loaded"]:
                gk_restore()
            if gk["on"]:
                gk.update(on=False, sig=None)
                gk_persist()
            L.append("❌ ما نجح على الفترات الأقدم حسب قاعدتك. الإشارة مطفية.")
        reply(cid, "\n".join(L))
    except Exception as e:
        reply(cid, f"⏱ خطأ بالاختبار: {str(e)[:200]}")
    finally:
        g15o["running"] = False


# ===================== أول شمعة بنيويورك + EMA12 🗽: /nyema (من فيديو، اختبار بس) =====================
# القواعد تثبتت قبل ما نشوف أي نتيجة (2-1-2027). الفيديو ما حدد الوقف، فأخدناه متل رسمته:
# أول شمعة M5 بعد 09:30 نيويورك: سكّرت فوق EMA12 = شراء، تحته = بيع. الدخول على افتتاح الشمعة الجاية.
# الوقف ورا الشمعة الأولى، وبعد كل شمعة مسكّرة بيلحق EMA12 (ما بيرجع لورا). الخروج بالآخر 16:00 نيويورك.
NE_GOLD_REQ, NE_BTC_FROM = 45, pd.Timestamp("2019-01-01", tz="UTC")
nyema = {"running": False}


def ne_day(df, op, cost, tr=True):
    """صفقة يوم واحد. df: شموع M5 بتبدأ قبل الافتتاح بـ 40 شمعة عالأقل. بيرجع (الاتجاه، R بلا تكلفة، التكلفة بالـR) أو None"""
    step = pd.Timedelta(minutes=5)
    k, end = int(df.index.searchsorted(op)), op + pd.Timedelta(hours=6.5)
    if k < 40 or k + 1 >= len(df) or df.index[k] != op or df.index[k + 1] != op + step:
        return None                                    # فجوة بيانات حول الافتتاح
    o, h, l, c = (df[x].values.astype(float) for x in ("Open", "High", "Low", "Close"))
    ema = pd.Series(c).ewm(span=12, adjust=False).mean().values
    d = 1 if c[k] > ema[k] else -1 if c[k] < ema[k] else 0
    e, sl = o[k + 1], (l[k] if d == 1 else h[k])
    risk, cst = (e - sl) * d, cost(e)
    if not d or risk < 2 * cst:                        # وقف أضيق من ضعف التكلفة: ما بتنعمل بالواقع
        return None
    last = k
    for j in range(k + 1, len(df)):
        if df.index[j] >= end:
            break
        last = j
        if (l[j] <= sl) if d == 1 else (h[j] >= sl):
            ex = min(sl, o[j]) if d == 1 else max(sl, o[j])
            return d, float((ex - e) * d / risk), float(cst / risk)
        if tr:
            sl = max(sl, ema[j]) if d == 1 else min(sl, ema[j])
    return d, float((c[last] - e) * d / risk), float(cst / risk)


def ne_gold_data():
    """شموع M5 للذهب من Twelve Data، لأبعد تاريخ بيوصله العدد المسموح"""
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], pd.Timestamp.now(tz="UTC").floor("5min")
    for n in range(NE_GOLD_REQ):
        if n:
            time.sleep(12)                             # برا القفل: منترك مجال لطلبات البوت الحي
        d = None
        for att in range(3):
            try:
                with _td_lock:
                    d = td_fetch("5min", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
                break
            except Exception as e:
                print(f"[nyema] {e}", flush=True)
                if att < 2:
                    time.sleep(65)
        d = d[d.index < end] if d is not None else None
        if d is None or d.empty:
            break                                      # وصلنا لأول البيانات، أو المصدر وقف: التواريخ بتنكتب بالنتيجة
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما رجّع بيانات")
    df = pd.concat(parts)
    return flip_clean(df[~df.index.duplicated()].sort_index(), 5 / 60)


def ne_btc_day(op):
    """شموع M5 للبتكوين من Coinbase: من 8 ساعات قبل الافتتاح لآخر الجلسة (طلب واحد لكل يوم)"""
    a, b = op - pd.Timedelta(hours=8), op + pd.Timedelta(hours=6, minutes=25)
    for att in range(4):
        try:
            j = requests.get(BTC_CB, params={"granularity": 300, "start": a.isoformat(), "end": b.isoformat()},
                             headers={"User-Agent": "gold-bot"}, timeout=20).json()
            if not isinstance(j, list):
                raise RuntimeError(str(j)[:150])
            break
        except Exception as e:
            if att == 3:
                raise                                  # ما منحكم على بيانات مقطوعة
            print(f"[nyema] coinbase: {e}", flush=True)
            time.sleep(3 * (att + 1))
    if not j:
        return None
    df = pd.DataFrame(j, columns=["t", "Low", "High", "Open", "Close", "V"]).drop_duplicates("t")
    df.index = pd.to_datetime(df["t"], unit="s", utc=True)
    return df[["Open", "High", "Low", "Close"]].astype(float).sort_index()


def ne_run(days, get, cost):
    """بيرجع (صفقات الفيديو، صفقات بلا تحريك وقف، أوقات الافتتاح)"""
    T, F, ops = [], [], []
    for day in days:
        op = orb_open("ny", day)
        df = get(op)
        if df is None or df.empty:
            continue
        a = ne_day(df, op, cost)
        if a:
            f = ne_day(df, op, cost, False)
            T.append((len(ops), a[0], a[1], a[2]))
            F.append((len(ops), f[0], f[1], f[2]))
            ops.append(op)
    return T, F, pd.DatetimeIndex(ops)


def ne_text(name, cost_txt, T, F, ops):
    if not T:
        return f"{name}: ما طلع ولا صفقة."
    L, ok = ob_report(f"🗽 أول شمعة نيويورك + EMA12 — {name}\n{cost_txt} | وقف متحرك مع EMA12 | 1R = قد ما بتخاطر بالصفقة",
                      [(i, d, r - c_) for i, d, r, c_ in T], ops)
    L += ["", "للمعلومات بس (ما بتغيّر الحكم):",
          f"   قبل التكلفة: {line([r for _, _, r, _ in T])}",
          f"   لو التكلفة ضعفين: {line([r - 2 * c_ for _, _, r, c_ in T])}",
          f"   وقف ثابت لآخر الجلسة: {line([r - c_ for _, _, r, c_ in F])}", "",
          "✅ نجح حسب قاعدتك. ابعت النتيجة لـ Claude قبل أي خطوة، ولسا ديمو بس." if ok
          else "❌ ما نجح حسب قاعدتك (لازم ربح بالنصّين بعد التكلفة). منتركها."]
    return "\n".join(L)


def run_nyema(cid):
    try:
        reply(cid, "⏳ اختبار أول شمعة نيويورك + EMA12 🗽 على الذهب والبتكوين. بتوصلك رسالتين، ممكن ياخد 25-45 دقيقة. لا تعيد الأمر.")
        try:
            g = ne_gold_data()
            days = [x for x in sorted({t.date() for t in g.index}) if x.weekday() < 5 and x < pd.Timestamp.now(tz="UTC").date()]   # يوم اليوم لسا ما خلص

            def cut(op):
                k = int(g.index.searchsorted(op))
                return g.iloc[max(0, k - 96):k + 79]
            reply(cid, ne_text("الذهب 🥇", f"بعد السبريد {SPREAD}$", *ne_run(days, cut, lambda e: SPREAD)))
            del g
            gc.collect()
        except Exception as e:
            reply(cid, f"🥇 خطأ باختبار الذهب: {str(e)[:200]}")
        today = pd.Timestamp.now(tz="UTC").normalize()
        days = [t.date() for t in pd.date_range(NE_BTC_FROM, today - pd.Timedelta(days=1), freq="B")]

        def day_get(op):
            time.sleep(0.2)
            return ne_btc_day(op)
        reply(cid, ne_text("البتكوين ₿", f"بعد تكلفة {BTC_COST * 100:.2f}%", *ne_run(days, day_get, lambda e: BTC_COST * e)))
    except Exception as e:
        reply(cid, f"₿ خطأ باختبار البتكوين: {str(e)[:200]}")
    finally:
        nyema["running"] = False


# ===================== أوردر بلوك بثلاث تأكيدات 🧱: /obbt (فكرة من فيديو، اختبار بس) =====================
# القواعد تثبتت قبل ما نشوف أي نتيجة (2-1-2027)، على M15، والبيع نفس الشي بالمقلوب:
# ترند هابط (قمة وقاع أقل) ← سحب سيولة تحت آخر قاع ورجعة فوقه خلال 3 شموع ← اندفاع (شمعة جسمها > ATR) ترك FVG
# ← إغلاق فوق آخر قمة (CHoCH) خلال 20 شمعة ← رجعة للأوردر بلوك خلال يوم + شمعة خضرا ← شراء على الافتتاح الجاي.
# الوقف تحت سحب السيولة، الهدف 3R، أقصى مدة يوم (96 شمعة)، صفقة وحدة بنفس الوقت.
OBK_DAY, OBK_CH, OBK_RR, OBK_REQ = 96, 20, 3.0, 30
obk = {"running": False}


def obk_signals(df, d):
    """بيرجع [(رقم شمعة الدخول، الوقف)]. الإشارة بتستخدم شموع مسكّرة قبل الدخول بس"""
    o, h, l, c = (df[x].values.astype(float) for x in ("Open", "High", "Low", "Close"))
    if d == -1:
        o, h, l, c = -o, -l, -h, -c                    # البيع = نفس المنطق على السعر المقلوب
    pc = np.r_[c[0], c[:-1]]
    a = pd.Series(np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))).rolling(14).mean().values
    out, ph, pl, st = [], [], [], None
    for i in range(20, len(c) - 1):
        q = i - 2                                      # قمة/قاع بيتأكد بعد شمعتين
        if h[q] > max(h[q - 2], h[q - 1]) and h[q] >= max(h[q + 1], h[i]):
            ph = ph[-1:] + [h[q]]
        if l[q] < min(l[q - 2], l[q - 1]) and l[q] <= min(l[q + 1], l[i]):
            pl = pl[-1:] + [l[q]]
        if st is None:
            if len(ph) == 2 and len(pl) == 2 and ph[1] < ph[0] and pl[1] < pl[0] and l[i] < pl[1]:
                st = {"lev": pl[1], "top": ph[1], "s": i, "low": l[i], "li": i, "ok": c[i] > pl[1], "z": None}
            continue
        if st["z"] is None:                            # بعد السحب، ناطرين الكسر
            if l[i] < st["low"]:
                st.update(low=l[i], li=i)
            st["ok"] = st["ok"] or c[i] > st["lev"]
            if (not st["ok"] and i - st["s"] >= 2) or (st["ok"] and c[i] < st["lev"]) or i - st["s"] > OBK_CH:
                st = None
                continue
            if not st["ok"] or ("br" not in st and c[i] <= st["top"]):
                continue
            st.setdefault("br", i)                     # شمعة الكسر
            mid = next((k - 1 for k in range(st["li"] + 2, i + 1)
                        if l[k] > h[k - 2] and c[k - 1] - o[k - 1] > a[k - 1]), None)
            ob = next((k for k in range(mid - 1, st["li"] - 4, -1) if c[k] < o[k]), None) if mid is not None else None
            if mid is None and i == st["br"]:
                continue                               # شمعة الكسر نفسها هي الاندفاع: الـ FVG بيبين بعد شمعة
            if ob is None or h[ob] >= c[i]:
                st = None
            else:
                st.update(z=h[ob], t=i)
            continue
        if l[i] < st["low"] or i - st["t"] > OBK_DAY:  # انكسرت المنطقة أو طوّلت
            st = None
        elif l[i] <= st["z"] and c[i] > o[i]:
            out.append((i + 1, float((st["low"] - 0.1 * a[i]) * d)))
            st = None
    return out


def obk_run(df, cost):
    """بيرجع [(شمعة الدخول، الاتجاه، R بلا تكلفة، التكلفة بالـR)]"""
    o, h, l, c = (df[x].values.astype(float) for x in ("Open", "High", "Low", "Close"))
    S = sorted([(i, 1, x) for i, x in obk_signals(df, 1)] + [(i, -1, x) for i, x in obk_signals(df, -1)])
    out, busy, n = [], -1, len(c)
    for i, d, sl in S:
        e = o[i]
        risk, cst = (e - sl) * d, cost(e)
        if i <= busy or risk < 2 * cst or i + OBK_DAY > n:
            continue
        tp, R, j = e + d * OBK_RR * risk, None, i
        for j in range(i, i + OBK_DAY):
            if (l[j] <= sl) if d == 1 else (h[j] >= sl):   # الوقف أولاً إذا انضربوا الاتنين بنفس الشمعة
                R = ((min(sl, o[j]) if d == 1 else max(sl, o[j])) - e) * d / risk
                break
            if (h[j] >= tp) if d == 1 else (l[j] <= tp):
                R = OBK_RR
                break
        out.append((i, d, float((c[j] - e) * d / risk if R is None else R), float(cst / risk)))
        busy = j
    return out


# ---- FVG جوا الأوردر بلوك 🧲 (فيديو تاني): بيشتغل مع /obbt على نفس البيانات. القواعد تثبتت قبل أي نتيجة (2-1-2027) ----
# شمعتين حمر أو أكتر ورا بعض (الأوردر بلوك) ← شمعة اندفاع جسمها > ATR تركت FVG، وأعلى الـ FVG جوا الأوردر بلوك
# ← أمر معلق على أعلى الـ FVG صالح يوم. الوقف تحت الأوردر بلوك، الهدف أعلى قمة بآخر 50 شمعة (لازم 1R عالأقل)، أقصى مدة يوم.
FVO_LOOK, FVO_MINRR = 50, 1.0


def fvo_run(df, cost):
    """بيرجع [(شمعة التنفيذ، الاتجاه، R بلا تكلفة، التكلفة بالـR)]"""
    P, n, out = [df[x].values.astype(float) for x in ("Open", "High", "Low", "Close")], len(df), []
    for d in (1, -1):
        o, h, l, c = P if d == 1 else (-P[0], -P[2], -P[1], -P[3])
        pc = np.r_[c[0], c[:-1]]
        a = pd.Series(np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))).rolling(14).mean().values
        for k in range(FVO_LOOK, n - 2 * OBK_DAY - 1):
            m = k - 1                                  # شمعة الاندفاع
            if not (l[k] > h[k - 2] and c[m] - o[m] > a[m] and c[m - 1] < o[m - 1] and c[m - 2] < o[m - 2]):
                continue
            b = m - 2
            while b > m - 10 and c[b - 1] < o[b - 1]:
                b -= 1                                 # أول شمعة حمرا بالمجموعة
            lim, sl, tp = l[k], l[b:k + 1].min() - 0.1 * a[k], h[k - FVO_LOOK:k + 1].max()
            if lim > h[b:m].max() or tp - lim < FVO_MINRR * (lim - sl):
                continue
            f = next((j for j in range(k + 1, k + 1 + OBK_DAY) if l[j] <= lim or h[j] >= tp), None)
            if f is None or l[f] > lim:                # ما رجع السعر، أو وصل للهدف قبل ما يرجع: منلغي الأمر
                continue
            e = min(lim, o[f])
            risk, cst = e - sl, cost(abs(e))
            if risk < 2 * cst:
                continue
            R, j = None, f
            for j in range(f, f + OBK_DAY):
                if l[j] <= sl:                         # الوقف أولاً إذا انضربوا الاتنين بنفس الشمعة
                    R = ((sl if j == f else min(sl, o[j])) - e) / risk
                    break
                if j > f and h[j] >= tp:               # بشمعة التنفيذ ما منعرف مين صار أول، فما منحسب الهدف
                    R = (tp - e) / risk
                    break
            out.append((f, d, float((c[j] - e) / risk if R is None else R), float(cst / risk), j))
    res, busy = [], -1
    for x in sorted(out):
        if x[0] > busy:
            res.append(x[:4])
            busy = x[4]
    return res


def obk_btc_data():
    """شموع M15 للبتكوين من Coinbase من 2019 (300 شمعة بالطلب)"""
    out, step = [], pd.Timedelta(minutes=15)
    a, cut = OB_BTC_FROM, pd.Timestamp.now(tz="UTC").floor("15min")
    while a < cut:
        b = min(a + 299 * step, cut - step)
        for att in range(4):
            try:
                j = requests.get(BTC_CB, params={"granularity": 900, "start": a.isoformat(), "end": b.isoformat()},
                                 headers={"User-Agent": "gold-bot"}, timeout=20).json()
                if not isinstance(j, list):
                    raise RuntimeError(str(j)[:150])
                break
            except Exception as e:
                if att == 3:
                    raise                              # ما منحكم على بيانات مقطوعة
                print(f"[obbt] coinbase: {e}", flush=True)
                time.sleep(3 * (att + 1))
        if j:
            out.append(np.array([x[:5] for x in j], dtype=float))
        a = b + step
        time.sleep(0.2)
    if not out:
        raise RuntimeError("Coinbase ما رجّع بيانات")
    df = pd.DataFrame(np.vstack(out), columns=["t", "Low", "High", "Open", "Close"]).drop_duplicates("t")
    df.index = pd.to_datetime(df["t"].astype("int64"), unit="s", utc=True)
    return df[["Open", "High", "Low", "Close"]].sort_index()


def obk_text(name, cost_txt, T, idx, head="🧱 أوردر بلوك بثلاث تأكيدات", tgt="الهدف 3R"):
    L, ok = ob_report(f"{head} — {name}\n{cost_txt} | M15 | {tgt} | 1R = قد ما بتخاطر بالصفقة",
                      [(i, d, r - c_) for i, d, r, c_ in T], idx)
    L += ["", "للمعلومات بس (ما بتغيّر الحكم):",
          f"   قبل التكلفة: {line([x[2] for x in T])}",
          f"   لو التكلفة ضعفين: {line([r - 2 * c_ for _, _, r, c_ in T])}", "",
          "✅ نجح حسب قاعدتك. ابعت النتيجة لـ Claude، والخطوة الجاية ديمو بس." if ok
          else "❌ ما نجح حسب قاعدتك (20 صفقة وأكتر، وربح بالنصّين بعد التكلفة). منتركها."]
    return "\n".join(L)


def run_obbt(cid):
    try:
        reply(cid, "⏳ اختبار فكرتين: أوردر بلوك بثلاث تأكيدات 🧱 وFVG جوا الأوردر بلوك 🧲، على الذهب والبتكوين. بتوصلك 4 رسايل، ممكن ياخد 15-30 دقيقة. لا تعيد الأمر.")
        for name, get, cost, ct in (
                ("الذهب 🥇", lambda: trold_data(pd.Timestamp.now(tz="UTC").floor("15min"), OBK_REQ), lambda e: SPREAD, f"بعد السبريد {SPREAD}$"),
                ("البتكوين ₿", obk_btc_data, lambda e: BTC_COST * e, f"بعد تكلفة {BTC_COST * 100:.2f}%")):
            try:
                df = get()
                reply(cid, obk_text(name, ct, obk_run(df, cost), df.index))
                reply(cid, obk_text(name, ct, fvo_run(df, cost), df.index, "🧲 FVG جوا الأوردر بلوك", "الهدف القمة السابقة"))
                del df
                gc.collect()
            except Exception as e:
                reply(cid, f"🧱 خطأ باختبار {name}: {str(e)[:200]}")
    finally:
        obk["running"] = False


# ===================== الذهب بالليل 🌏: /ngbt (فكرة من دراسات، اختبار بس) =====================
# القواعد تثبتت قبل ما نشوف أي نتيجة (2-1-2027): شراء 19:00 نيويورك (ساعة بعد افتتاح السوق، لأن السبريد بيكون واسع بالافتتاح)
# وبيع 02:00 نيويورك (قبل لندن). بألمانيا 01:00 ← 08:00 عادةً. وقف طوارئ 1%. شراء بس، بلا هدف. ما في تبييت (سواب 17:00 نيويورك).
NG_IN, NG_HOURS, NG_STOP, NG_REQ = 19, 7, 0.01, 20
ngbt = {"running": False}


def ng_data():
    """شموع ساعة للذهب من Twelve Data، لأبعد تاريخ بيوصله العدد المسموح"""
    if not TD_KEY:
        raise RuntimeError("بده TWELVEDATA_KEY")
    parts, end = [], pd.Timestamp.now(tz="UTC").floor("1h")
    for n in range(NG_REQ):
        if n:
            time.sleep(12)                             # برا القفل: منترك مجال لطلبات البوت الحي
        d = None
        for att in range(3):
            try:
                with _td_lock:
                    d = td_fetch("1h", size=5000, end=f"{end:%Y-%m-%d %H:%M:%S}")
                break
            except Exception as e:
                print(f"[ngbt] {e}", flush=True)
                if att < 2:
                    time.sleep(65)
        d = d[d.index < end] if d is not None else None
        if d is None or d.empty:
            break
        parts.insert(0, d)
        end = d.index[0]
    if not parts:
        raise RuntimeError("المصدر ما رجّع بيانات")
    df = pd.concat(parts)
    return flip_clean(df[~df.index.duplicated()].sort_index(), 1)


def ng_run(df, h_in, hours, stop=NG_STOP):
    """شراء على افتتاح شمعة h_in بنيويورك وبيع بعد hours ساعة. بيرجع [(الشمعة، 1، R بلا تكلفة، التكلفة بالـR)]، 1R = الوقف"""
    o, l, c = (df[x].values.astype(float) for x in ("Open", "Low", "Close"))
    ny, H, out = df.index.tz_convert("America/New_York"), pd.Timedelta(hours=1), []
    for i in np.nonzero(ny.hour == h_in)[0]:
        end, e = df.index[i] + hours * H, o[i]
        k = int(df.index.searchsorted(end))            # أول شمعة بعد وقت البيع
        if k >= len(df) or df.index[k - 1] != end - H or k - i < hours - 1:
            continue                                   # شموع ناقصة (عطلة أو فجوة): منتخطى الليلة
        sl, ex = e * (1 - stop), c[k - 1]
        for j in range(i, k):
            if l[j] <= sl:
                ex = min(sl, o[j])
                break
        out.append((int(i), 1, float((ex / e - 1) / stop), float(SPREAD / e / stop)))
    return out


def ng_text(df):
    T = ng_run(df, NG_IN, NG_HOURS)
    if len(T) < 20:
        return f"🌏 ما طلع غير {len(T)} ليلة. البيانات ما بتكفي للحكم."
    net = [r_ - c_ for _, _, r_, c_ in T]
    L, ok = ob_report(f"🌏 الذهب بالليل 🥇 شراء 01:00 ← بيع 08:00 (ألمانيا)\nبعد السبريد {SPREAD}$ | 1R = وقف الطوارئ 1% من السعر",
                      [(i, d, x) for (i, d, _, _), x in zip(T, net)], df.index)
    L = [x for x in L if not x.startswith("   بيع:") and not x.startswith("   شراء:")]
    day = ng_run(df, (NG_IN + NG_HOURS) % 24, 14)      # باقي اليوم: 02:00 ← 16:00 نيويورك
    px, sd = float(df["Close"].iloc[-1]), float(np.std(net))
    t_ = np.mean(net) / (sd / len(net) ** 0.5) if sd else 0.0
    L += ["", "للمعلومات بس (ما بتغيّر الحكم):",
          f"   المتوسط بالليلة على سعر اليوم: {np.mean(net) * NG_STOP * px:+.2f}$ لكل لوت 0.01 بعد السبريد",
          f"   قبل التكلفة: {line([x[2] for x in T])}",
          f"   لو السبريد ضعفين: {line([x[2] - 2 * x[3] for x in T])}",
          f"   شراء باقي اليوم بدل الليل (قبل التكلفة): {line([x[2] for x in day])}",
          f"   قوة الإشارة t = {t_:.1f} (تحت 2 ممكن يكون حظ)", "",
          "✅ نجح حسب قاعدتك. ابعت النتيجة لـ Claude، والخطوة الجاية ديمو بس." if ok
          else "❌ ما نجح حسب قاعدتك (لازم ربح بالنصّين بعد التكلفة). منتركها."]
    return "\n".join(L)


def run_ngbt(cid):
    try:
        reply(cid, "⏳ اختبار الذهب بالليل 🌏. ممكن ياخد 5-10 دقايق. لا تعيد الأمر.")
        reply(cid, ng_text(ng_data()))
    except Exception as e:
        reply(cid, f"🌏 خطأ بالاختبار: {str(e)[:200]}")
    finally:
        ngbt["running"] = False


# ===================== سجل صفقاتك إنت (ديمو) 📝: /buy /sell /close /my =====================
# صاحب البوت بيضارب بإيده، والبوت بيسجّل وبيحسب بعد التكلفة. ما في حذف ولا تعديل، حتى تكون النتيجة صادقة.
# الحكم بعد 100 صفقة: ربح بالنصّين بعد السبريد. بينحفظ مختصر بالسجل المثبت (رسالة تلغرام حدها 4096 حرف).
MY_GOAL = 100
MY_HRS = ("00-04", "04-08", "08-12", "12-16", "16-20", "20-24")
_my_lock = threading.RLock()


def my_new():
    return {"n": 0, "w": 0, "gw": 0.0, "gl": 0.0, "ml": 0.0, "eq": 0.0, "pk": 0.0, "dd": 0.0, "ls": 0, "b": [], "h": {}, "open": None}


def my_db(key="my"):
    journal_load()
    if not journal["loaded"]:
        raise RuntimeError("ما قدرت اقرا السجل المحفوظ هلأ، جرب بعد دقيقة")
    return journal["db"].setdefault(key, my_new())


def my_add(m, usd, hour):
    """بيضيف نتيجة صفقة (دولار لكل لوت 0.01 بعد السبريد)"""
    m["n"] += 1
    m["w"] += usd > 0
    m["gw" if usd > 0 else "gl"] = round(m["gw" if usd > 0 else "gl"] + abs(usd), 2)
    m["ml"] = round(min(m["ml"], usd), 2)
    m["eq"] = round(m["eq"] + usd, 2)
    m["pk"] = max(m["pk"], m["eq"])
    m["dd"] = round(max(m["dd"], m["pk"] - m["eq"]), 2)
    m["ls"] = 0 if usd > 0 else m["ls"] + 1
    if (m["n"] - 1) % 10 == 0:
        m["b"].append(0.0)                             # مجموع كل 10 صفقات (للنصّين)
    m["b"][-1] = round(m["b"][-1] + usd, 2)
    h_ = m["h"].setdefault(str(hour // 4), [0, 0.0])
    h_[0] += 1
    h_[1] = round(h_[1] + usd, 2)


def my_text(m, title="📝 سجل صفقاتك (ديمو)", goal=MY_GOAL, cost=f"بعد سبريد {SPREAD}$"):
    n = m["n"]
    L = [f"{title} — {n} من {goal}", f"الأرقام لكل لوت 0.01، {cost}"]
    if n:
        lo = n - m["w"]
        aw, al = m["gw"] / m["w"] if m["w"] else 0, m["gl"] / lo if lo else 0
        L += ["", f"المجموع: {m['eq']:+.1f}$ | المتوسط {m['eq'] / n:+.2f}$ بالصفقة",
              f"رابحة: {m['w']} ({100 * m['w'] / n:.0f}%)",
              f"متوسط الربح {aw:.2f}$ | متوسط الخسارة {al:.2f}$"]
        if aw and al:
            L.append(f"بهالأرقام بدك {100 * al / (aw + al):.0f}% رابحة لتطلع راس براس")
        L += [f"أكبر خسارة {m['ml']:.1f}$ | أكبر نزول {m['dd']:.1f}$", "", "حسب الساعة (ألمانيا):"]
        L += [f"   {MY_HRS[int(k)]}: {v[0]} صفقة | {v[1]:+.1f}$" for k, v in sorted(m["h"].items())]
    if n >= goal:
        k = len(m["b"]) // 2
        a_, b_ = sum(m["b"][:k]), sum(m["b"][k:])
        L += ["", f"نص1 {a_:+.1f}$ | نص2 {b_:+.1f}$",
              "✅ ربحان بالنصّين. ابعت النتيجة لـ Claude." if a_ > 0 and b_ > 0 else "❌ ما نجح بالقاعدة (لازم ربح بالنصّين)."]
    elif n:
        L += ["", f"لسا بكير نحكم. باقي {goal - n} صفقة."]
    o = m["open"]
    if o:
        L += ["", f"مفتوحة: {'شراء' if o['d'] == 1 else 'بيع'} من {o['e']:.2f} | الوقف {o['sl']:.2f}" + (f" | الهدف {o['tp']:.2f}" if o["tp"] else "")]
    return "\n".join(L)


def my_open(d, text):
    """/buy 3522 أو /buy 3522 3530 ← الوقف، والهدف إذا بدك"""
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text.replace("٫", ".").replace(",", "."))]
    cmd = "/buy" if d == 1 else "/sell"
    with _my_lock:
        m = my_db()
        if m["open"]:
            return "عندك صفقة مفتوحة. سكّرها أول: /close"
        if market_closed():
            return "💤 السوق مسكّر هلأ."
        px = spot_price()
        if not px:
            return "⚠️ ما وصلني سعر الذهب هلأ. جرب بعد شوي."
        if not nums:
            return f"لازم وقف. السعر هلأ {px:.2f}، فاكتب مثلاً:\n{cmd} {px - d * 5:.0f}\nأو مع هدف:\n{cmd} {px - d * 5:.0f} {px + d * 5:.0f}"
        sl, tp = nums[0], (nums[1] if len(nums) > 1 else None)
        if not 0.5 <= (px - sl) * d <= 60:
            return f"الوقف لازم يكون {'تحت' if d == 1 else 'فوق'} السعر ({px:.2f})، بين 0.5$ و60$."
        if tp is not None and (tp - px) * d <= 0:
            return f"الهدف لازم يكون {'فوق' if d == 1 else 'تحت'} السعر ({px:.2f})."
        m["open"] = {"d": d, "e": round(px, 2), "sl": sl, "tp": tp, "t": int(time.time())}
        journal_save()
        return (f"📝 انسجلت (ديمو): {'شراء 🟢' if d == 1 else 'بيع 🔴'} من {px:.2f}\n🛑 الوقف {sl:.2f} (خسارة {abs(px - sl) + SPREAD:.1f}$ على 0.01)"
                + (f"\n🎯 الهدف {tp:.2f}" if tp else "") + "\nلما تطلع: /close")


def my_close(px, why):
    """بيسكّر الصفقة المفتوحة على px وبيرجع الرسالة"""
    with _my_lock:
        m = my_db()
        o = m["open"]
        if not o:
            return "ما في صفقة مفتوحة."
        usd = round((px - o["e"]) * o["d"] - SPREAD, 2)
        my_add(m, usd, local_now().hour)
        m["open"] = None
        journal_save()
        mins = max(0, int(time.time()) - o["t"]) // 60
        return (f"{'✅' if usd > 0 else '❌'} {why} على {px:.2f}: {usd:+.2f}$ (لكل 0.01، بعد السبريد) | {mins} دقيقة\n"
                f"صفقة {m['n']} من {MY_GOAL} | المجموع {m['eq']:+.1f}$ | /my"
                + (f"\n✋ {m['ls']} خسارات ورا بعض. خود استراحة، ولا تكبّر اللوت." if m["ls"] >= 3 else "")
                + ("\n\n" + my_text(m) if m["n"] == MY_GOAL else ""))


def my_step():
    with _my_lock:
        if not journal["loaded"]:
            journal_load()
        o = (journal["db"].get("my") or {}).get("open")
        if not o or market_closed():
            return
        px = spot_price()
        if not px:
            return
        d = o["d"]
        if (px - o["sl"]) * d <= 0:
            txt = my_close(px, "انضرب الوقف")            # على السعر الفعلي (ممكن يكون أسوأ من الوقف)
        elif o["tp"] and (px - o["tp"]) * d >= 0:
            txt = my_close(o["tp"], "تحقق الهدف")
        else:
            return
    reply(CHAT, txt)


def my_loop():
    time.sleep(60)
    while True:
        try:
            my_step()
        except Exception as e:
            print(f"[my] error: {e}", flush=True)
        time.sleep(20)


# ===================== توصيات تجريبية تلقائية 🧪 (دعم/مقاومة مع الانحياز) — ديمو =====================
# السعر لمس أقرب دعم بآخر ساعة والانحياز صاعد ← شراء بعد شمعة M15 خضرا فوقه. والعكس عند المقاومة. وقف ورا المستوى، هدف 1.5R، لحد 8 ساعات.
# ما انفحصت على التاريخ. البوت بيسجّل وبيتابع لحاله. بعد 50 صفقة: إذا المجموع خسران بتنطفى لحالها.
# بتنبعت لصاحب البوت وللمشتركين (31-12-2026: كلهن على حساب تجريبي، حسب صاحب البوت).
SRA_GOAL, SRA_RR, SRA_HOURS = 50, 1.5, 8
sra = {"on": os.getenv("SRA_ON", "1") == "1", "bias": None, "bias_t": 0}


ACC_OWNER = 1000.0                                     # حساب صاحب البوت التجريبي (قالها 31-12-2026)، وبيتغير بـ /acc
ACC_RISK = 0.01                                        # أقصى مخاطرة بالصفقة: 1% من الحساب


def acc_get(cid):
    v = (journal["db"].get("acc") or {}).get(str(cid))
    return float(v) if v else (ACC_OWNER if str(cid) == str(CHAT) else None)


def acc_line(cid, risk):
    """سطر اللوت المناسب لحساب هالشخص. risk: الخسارة بالدولار لكل 0.01 (مع السبريد)"""
    a_ = acc_get(cid)
    if not a_:
        return "📏 لحساب اللوت المناسب لحسابك التجريبي ابعت مثلاً: /acc 1000"
    k = int(a_ * ACC_RISK / risk + 1e-9)
    if k < 1:
        return f"📏 حسابك {a_:.0f}$: ⛔ اتركها، الوقف بعيد (خسارة {risk:.1f}$ على 0.01، وحدّك {a_ * ACC_RISK:.1f}$)"
    return f"📏 حسابك {a_:.0f}$: ادخل {k / 100:.2f} (أقصى خسارة حوالي {k * risk:.1f}$)"


def acc_set(cid, text):
    m_ = re.search(r"\d+(?:\.\d+)?", text.replace("٫", ".").replace(",", ""))
    if not m_:
        a_ = acc_get(cid)
        return (f"حسابك المسجّل: {a_:.0f}$. لتغييره: /acc 1500" if a_ else "ابعت رقم حسابك التجريبي، مثلاً: /acc 1000")
    v = float(m_.group())
    if not 10 <= v <= 1000000:
        return "الرقم لازم يكون بين 10 و1000000."
    with _my_lock:
        journal_load()
        if not journal["loaded"]:
            return "ما قدرت احفظ هلأ، جرب بعد دقيقة."
        journal["db"].setdefault("acc", {})[str(cid)] = round(v)
        journal_save()
    return f"✅ حسابك التجريبي {v:.0f}$. أقصى خسارة بالصفقة {v * ACC_RISK:.1f}$ (1%). بكل توصية 🧪 رح يوصلك اللوت المناسب."


def sra_eval(m15, h1, d):
    """m15 وh1 آخر شمعة فيهن لسا مفتوحة. d: الانحياز. بيرجع {"dir","sl0","lv"} أو None"""
    if d == 0 or len(m15) < 80 or len(h1) < 120:
        return None
    a = float(atr(m15).iloc[-2])
    o, h, l, c = (float(m15[k].iloc[-2]) for k in ("Open", "High", "Low", "Close"))
    if not a > 0 or h - l > 3 * a or (c - o) * d < 0.3 * a:
        return None
    sup, res, _ = sr_levels(h1, float(m15["Close"].iloc[-6]))     # المستويات قبل ساعة اللمس (آخر 4 شموع مسكّرة)
    lv = (sup if d == 1 else res)[:1]
    if not lv:
        return None
    lv = lv[0]["p"]
    ext = float(m15["Low"].iloc[-5:-1].min() if d == 1 else m15["High"].iloc[-5:-1].max())
    if (ext - lv) * d > 0.2 * a or (c - lv) * d <= 0:             # لازم يلمس ويسكّر على الجهة الصح
        return None
    return {"dir": d, "lv": lv, "sl0": (min(ext, lv) if d == 1 else max(ext, lv)) - d * 0.5 * a, "a": a}


def sra_track(m, m15, now):
    """بيفحص الصفقة المفتوحة على شموع M15. بيرجع (سعر الخروج، السبب) أو None. الوقف أولاً (الأسوأ)"""
    o_ = m["open"]
    d, t0 = o_["d"], pd.Timestamp(o_["t"], unit="s", tz="UTC")
    for t, b in m15[_utc_idx(m15) >= t0.ceil("15min")].iterrows():
        op, hi, lo = float(b["Open"]), float(b["High"]), float(b["Low"])
        if (lo <= o_["sl"]) if d == 1 else (hi >= o_["sl"]):
            return (min(o_["sl"], op) if d == 1 else max(o_["sl"], op)), "انضرب الوقف"
        if (hi >= o_["tp"]) if d == 1 else (lo <= o_["tp"]):
            return o_["tp"], "تحقق الهدف"
    px = float(m15["Close"].iloc[-1])
    if (px - o_["sl"]) * d <= 0:                                   # بقية الشمعة اللي دخلنا فيها
        return px, "انضرب الوقف"
    if (px - o_["tp"]) * d >= 0:
        return o_["tp"], "تحقق الهدف"
    if now - t0 > pd.Timedelta(hours=SRA_HOURS):
        return px, f"خلص الوقت ({SRA_HOURS} ساعات)"
    return None


def sra_step():
    m15, h1 = snap.get("m15"), snap.get("h1")
    if m15 is None or h1 is None or len(m15) < 80:
        return
    journal_load()
    if not journal["loaded"]:
        return
    now = pd.Timestamp.now(tz="UTC")
    with _my_lock:
        m = my_db("sra")
        on = m.get("on", sra["on"])
        wk = local_now()
        if wk.weekday() == 6 and wk.hour >= WEEK_HOUR and m["n"] and m.get("wk") != wk.strftime("%m-%d"):
            m["wk"] = wk.strftime("%m-%d")
            journal_save()
            send("📅 ملخص الأسبوع\n" + my_text(m, "🧪 التوصيات التجريبية (ديمو)", SRA_GOAL))
        if m["open"]:
            x = sra_track(m, m15, now)
            if not x:
                return
            o_ = m["open"]
            usd = round((x[0] - o_["e"]) * o_["d"] - SPREAD, 2)
            my_add(m, usd, local_now().hour)
            m["open"], m["x"] = None, int(now.timestamp())
            stop = m["n"] == SRA_GOAL and m["eq"] <= 0
            if stop:
                m["on"] = False
            journal_save()
            send(f"🧪 {'✅' if usd > 0 else '❌'} خلصت التوصية التجريبية ({'شراء' if o_['d'] == 1 else 'بيع'}): {x[1]} على {x[0]:.2f}\n"
                        f"النتيجة {usd:+.2f}$ (لكل 0.01، بعد السبريد) | صفقة {m['n']} من {SRA_GOAL} | المجموع {m['eq']:+.1f}$")
            if m["n"] == SRA_GOAL:
                send(my_text(m, "🧪 التوصيات التجريبية (ديمو)", SRA_GOAL) + (
                    "\n\n⏹️ خلصت التجربة خسرانة، فطفّيتها متل ما اتفقنا." if stop else "\n\nابعت النتيجة لـ Claude لنقرر الخطوة الجاية."))
            return
        bar = int(_utc_idx(m15)[-2].timestamp())
        if not on or m.get("bar") == bar or now.timestamp() - bar > 30 * 60 or now.timestamp() - m.get("x", 0) < 3600 or not live_ok(now) or news_block(now):
            return
        m["bar"] = bar
        if time.time() - sra["bias_t"] > 1800:
            sra["bias"], sra["bias_t"] = bias_eval(d1_daily("gold"), closed_h4(sr_clean(h1))), time.time()
        b = sra["bias"]
        s_ = sra_eval(m15, sr_clean(h1), b["dir"] if b else 0)
        if not s_:
            return
        d, px = s_["dir"], float(m15["Close"].iloc[-1])
        risk = max((px - s_["sl0"]) * d, s_["a"], 3.0)
        if risk > 3 * s_["a"] and risk > 3.0:
            return                                                 # الوقف بعيد كتير
        m["open"] = {"d": d, "e": round(px, 2), "sl": round(px - d * risk, 2), "tp": round(px + d * SRA_RR * risk, 2), "t": int(now.timestamp())}
        journal_save()
        o_ = m["open"]
        txt = lambda c_: (f"🧪 توصية تجريبية (ديمو) — {'شراء 🟢' if d == 1 else 'بيع 🔴'} ذهب\n"
                    f"الدخول: {o_['e']:.2f}\n🛑 الوقف: {o_['sl']:.2f}\n🎯 الهدف: {o_['tp']:.2f}\n"
                    f"السبب: الانحياز {'صاعد' if d == 1 else 'هابط'} + ارتداد من {'دعم' if d == 1 else 'مقاومة'} {s_['lv']:.2f}\n"
                    f"الخسارة إذا انضرب الوقف: {risk + SPREAD:.1f}$ على 0.01\n"
                    f"{acc_line(c_, risk + SPREAD)}\n"
                    f"إذا دخلتها على التجريبي، حط الوقف والهدف على المنصة. والبوت بيخبرك بالنتيجة.\n⚠️ فكرة لسا ما ثبتت: حساب تجريبي بس، مو حقيقي. النتائج: /tw")
        for c_ in [CHAT] + [x for x in EXTRA if x != str(CHAT)]:
            reply(c_, txt(c_) + (f"\n{HOLI_NOTE}" if holiday() else ""))


# ---------------- نفس التوصيات التجريبية على البتكوين 🧪₿ (/twb) — ديمو، لصاحب البوت بس ----------------
# نفس القواعد تماماً، بس 24/7 (حتى بالويكند)، والتكلفة نسبة من السعر. ما انفحصت على التاريخ.
# 0.01 لوت = 0.01 بتكوين (إذا حجم العقد بالمنصة 1 بتكوين)، يعني حركة 100$ = 1$.
SRB_LOT, SRB_MINRISK = 0.01, 0.003                     # أقل وقف 0.3% من السعر (حتى ما تاكله التكلفة)
SRB_TITLE = "🧪₿ توصيات البتكوين التجريبية (ديمو)"
SRB_COST = f"بعد تكلفة تقريبية {BTC_COST * 100:.2f}%"
srb = {"on": os.getenv("SRB_ON", "1") == "1", "bias": None, "bias_t": 0}


def btc_live():
    """آخر سعر بتكوين حي من Coinbase، أو None"""
    try:
        return float(requests.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker",
                                  headers={"User-Agent": "gold-bot"}, timeout=10).json()["price"])
    except Exception as e:
        print(f"[srb] ticker: {e}", flush=True)
        return None


def srb_m15(px):
    """شموع M15 مسكّرة + شمعة مفتوحة على السعر الحي (متل شكل بيانات الذهب)"""
    m = btc_get(900, 300, ttl=100)
    t = m.index[-1] + pd.Timedelta(minutes=15)
    return pd.concat([m, pd.DataFrame({k: [px] for k in ("Open", "High", "Low", "Close")}, index=[t])])


def srb_step():
    journal_load()
    if not journal["loaded"]:
        return
    m = my_db("srb")
    if not m["open"] and not m.get("on", srb["on"]):
        return
    px = btc_live()
    if not px:
        return
    m15, now = srb_m15(px), pd.Timestamp.now(tz="UTC")
    with _my_lock:
        m = my_db("srb")
        if m["open"]:
            x = sra_track(m, m15, now)
            if not x:
                return
            o_ = m["open"]
            usd = round(((x[0] - o_["e"]) * o_["d"] - BTC_COST * o_["e"]) * SRB_LOT, 2)
            my_add(m, usd, local_now().hour)
            m["open"], m["x"] = None, int(now.timestamp())
            stop = m["n"] == SRA_GOAL and m["eq"] <= 0
            if stop:
                m["on"] = False
            journal_save()
            reply(CHAT, f"🧪₿ {'✅' if usd > 0 else '❌'} خلصت توصية البتكوين التجريبية ({'شراء' if o_['d'] == 1 else 'بيع'}): {x[1]} على {btc_fmt(x[0])}\n"
                        f"النتيجة {usd:+.2f}$ (لكل 0.01، بعد التكلفة) | صفقة {m['n']} من {SRA_GOAL} | المجموع {m['eq']:+.1f}$")
            if m["n"] == SRA_GOAL:
                reply(CHAT, my_text(m, SRB_TITLE, SRA_GOAL, SRB_COST) + (
                    "\n\n⏹️ خلصت التجربة خسرانة، فطفّيتها متل ما اتفقنا." if stop else "\n\nابعت النتيجة لـ Claude لنقرر الخطوة الجاية."))
            return
        bar = int(m15.index[-2].timestamp())
        if m.get("bar") == bar or now.timestamp() - bar > 30 * 60 or now.timestamp() - m.get("x", 0) < 3600 or news_block(now):
            return
        h1 = btc_get(3600, 1200, ttl=240)
        if time.time() - srb["bias_t"] > 1800:
            srb["bias"], srb["bias_t"] = bias_eval(d1_daily("btc"), closed_h4(h1)), time.time()
        m["bar"] = bar
        b = srb["bias"]
        s_ = sra_eval(m15, h1, b["dir"] if b else 0)
        if not s_:
            return
        d, mn = s_["dir"], SRB_MINRISK * px
        if (px - s_["sl0"]) * d <= 0:
            return                                                 # السعر الحي صار ورا الوقف
        risk = max((px - s_["sl0"]) * d, s_["a"], mn)
        if risk > 3 * s_["a"] and risk > mn:
            return                                                 # الوقف بعيد كتير
        m["open"] = {"d": d, "e": round(px, 2), "sl": round(px - d * risk, 2), "tp": round(px + d * SRA_RR * risk, 2), "t": int(now.timestamp())}
        journal_save()
        o_, usd = m["open"], (risk + BTC_COST * px) * SRB_LOT
        reply(CHAT, f"🧪₿ توصية تجريبية (ديمو) — {'شراء 🟢' if d == 1 else 'بيع 🔴'} بتكوين\n"
                    f"الدخول: {btc_fmt(o_['e'])}\n🛑 الوقف: {btc_fmt(o_['sl'])}\n🎯 الهدف: {btc_fmt(o_['tp'])}\n"
                    f"السبب: الانحياز {'صاعد' if d == 1 else 'هابط'} + ارتداد من {'دعم' if d == 1 else 'مقاومة'} {btc_fmt(s_['lv'])}\n"
                    f"الخسارة إذا انضرب الوقف: {usd:.1f}$ على 0.01\n{acc_line(CHAT, usd)}\n"
                    "(الحساب على أساس 1 لوت = 1 بتكوين، تأكد من حجم العقد بمنصتك)\n"
                    f"السعر من Coinbase، منصتك ممكن تفرق شوي. المدة لحد {SRA_HOURS} ساعات، والبوت بيخبرك بالنتيجة.\n"
                    "⚠️ فكرة لسا ما ثبتت: حساب تجريبي بس، مو حقيقي. النتائج: /twb | إيقاف: /twb_off"
                    + (f"\n{HOLI_NOTE}" if holiday() else ""))


# ---------------- البتكوين الليلية 🌙₿ (/nb) — ديمو، لصاحب البوت بس ----------------
# شراء كل ليلة بعد 17:00 نيويورك (عادة 23:00 ألمانيا، بعد حساب رسوم التبييت)، وإغلاق 23:00 UTC (00:00 شتاءً، 01:00 صيفاً)، وقف 2%.
# انفحصت 1-1-2027 على شموع ساعة Coinbase من 2-2020 لـ 12-2026: 2500 ليلة، بعد تكلفة 0.03% المتوسط +0.025%، نص1 +32.6%، نص2 +28.9%،
# أكبر نزول 29%، و2022 و2026 خسرانين. الحكم بعد 60 ليلة: خسران ← بتنطفى لحالها.
NB_GOAL, NB_STOP = 60, 0.02
NB_TITLE = "🌙₿ البتكوين الليلية (ديمو)"
nb = {"on": os.getenv("NB_ON", "1") == "1"}


def nb_exit(now):
    """وقت الإغلاق: أول 23:00 UTC بعد الدخول"""
    x = now.normalize() + pd.Timedelta(hours=23)
    return x if now < x else x + pd.Timedelta(days=1)


def nb_check(o_, bars, px, now):
    """(سعر الخروج، السبب) أو None. bars: شموع M15 مسكّرة. الوقف أولاً"""
    t0, tx = pd.Timestamp(o_["t"], unit="s", tz="UTC"), pd.Timestamp(o_["x"], unit="s", tz="UTC")
    b = bars[(bars.index >= t0.ceil("15min")) & (bars.index < tx)]
    hit = b[b["Low"] <= o_["sl"]]
    if len(hit):
        return min(o_["sl"], float(hit["Open"].iloc[0])), "انضرب الوقف"
    if now < tx:
        return (px, "انضرب الوقف") if px and px <= o_["sl"] else None
    if px and now - tx <= pd.Timedelta(minutes=15):
        return px, "خلص الوقت"
    if len(b) and b.index[-1] >= tx - pd.Timedelta(minutes=15):           # البوت كان واقف وقت الإغلاق: منحسب على سعر الإغلاق
        return float(b["Close"].iloc[-1]), "خلص الوقت"
    return (px, "خلص الوقت (متأخر)") if px else None


def nb_step():
    journal_load()
    if not journal["loaded"]:
        return
    m, now = my_db("nb"), pd.Timestamp.now(tz="UTC")
    o_ = m["open"]
    if o_:
        px = btc_live()
        x = nb_check(o_, btc_get(900, 300, ttl=100), px, now)
        if not x:
            return
        with _my_lock:
            usd = round((x[0] - o_["e"] - BTC_COST * o_["e"]) * SRB_LOT, 2)
            my_add(m, usd, local_now().hour)
            m["open"] = None
            stop = m["n"] == NB_GOAL and m["eq"] <= 0
            if stop:
                m["on"] = False
            journal_save()
        reply(CHAT, f"🌙₿ {'✅' if usd > 0 else '❌'} {x[1]}: سكّر صفقة البتكوين الليلية هلأ. السعر {btc_fmt(x[0])}\n"
                    f"النتيجة {usd:+.2f}$ على 0.01 (بعد التكلفة) | ليلة {m['n']} من {NB_GOAL} | المجموع {m['eq']:+.1f}$")
        if m["n"] == NB_GOAL:
            reply(CHAT, my_text(m, NB_TITLE, NB_GOAL, SRB_COST) + (
                "\n\n⏹️ خلصت التجربة خسرانة، فطفّيتها متل ما اتفقنا." if stop else "\n\nابعت النتيجة لـ Claude. منكمّل ديمو."))
        return
    ny = now.tz_convert("America/New_York")
    day = ny.strftime("%m-%d")
    if not m.get("on", nb["on"]) or ny.hour != 17 or not 5 <= ny.minute < 20 or m.get("day") == day:
        return
    px = btc_live()
    if not px:
        return
    tx = nb_exit(now)
    with _my_lock:
        m["day"] = day
        m["open"] = {"d": 1, "e": round(px, 2), "sl": round(px * (1 - NB_STOP), 2), "tp": None,
                     "t": int(now.timestamp()), "x": int(tx.timestamp())}
        journal_save()
    o_ = m["open"]
    usd, a_ = (NB_STOP + BTC_COST) * px * SRB_LOT, acc_get(CHAT)
    reply(CHAT, f"🌙₿ توصية البتكوين الليلية (ديمو) — شراء 🟢\n"
                f"الدخول: {btc_fmt(o_['e'])} (هلأ)\n🛑 الوقف: {btc_fmt(o_['sl'])}\n"
                f"⏰ الإغلاق: الساعة {tx.tz_convert('Europe/Berlin'):%H:%M} بتوقيت ألمانيا، ورح ابعتلك وقتها\n"
                f"📏 الحجم: 0.01 لوت (إذا انضرب الوقف الخسارة حوالي {usd:.1f}$"
                + (f"، يعني {100 * usd / a_:.1f}% من حسابك" if a_ else "") + ")\n"
                "حط الوقف على المنصة، ولا تتركها مفتوحة لليوم التاني (رسوم تبييت).\n"
                "⚠️ حساب تجريبي بس، مو حقيقي. النتائج: /nb | إيقاف: /nb_off"
                + (f"\n{HOLI_NOTE}" if holiday() else ""))


# ---------------- الانحياز (/bias): الاتجاه المتوقع للذهب والبتكوين — معلومات بس ----------------
BIAS_WORDS = ("انحياز", "الانحياز", "انحيازات", "الانحيازات")


def bias_eval(d, h4):
    """d و h4 شموع مسكّرة بس. النقاط من -5 لـ +5:
    ترند اليومي (2) + متوسط 200 اليومي (1) + ترند H4 (1) + هيكل H4 (1)"""
    if len(d) < 60 or len(h4) < 60:
        return None

    def tr(c):
        p, a, b = float(c.iloc[-1]), float(ema(c, 21).iloc[-1]), float(ema(c, 50).iloc[-1])
        return 1 if p > b and a > b else (-1 if p < b and a < b else 0)

    dc, c4 = d["Close"], float(h4["Close"].iloc[-1])
    t_d, t_4 = tr(dc), tr(h4["Close"])
    e200 = None
    if len(d) >= 250:
        e200 = 1 if float(dc.iloc[-1]) > float(ema(dc, 200).iloc[-1]) else -1
    hi, lo = _swings(h4, 3)
    st, st_txt = 0, "مو واضح"
    if len(hi) >= 2 and len(lo) >= 2:
        if c4 > hi[-1][1]:
            st, st_txt = 1, "كسر آخر قمة"
        elif c4 < lo[-1][1]:
            st, st_txt = -1, "كسر آخر قاع"
        elif hi[-1][1] > hi[-2][1] and lo[-1][1] > lo[-2][1]:
            st, st_txt = 1, "قمم وقيعان أعلى"
        elif hi[-1][1] < hi[-2][1] and lo[-1][1] < lo[-2][1]:
            st, st_txt = -1, "قمم وقيعان أدنى"
    score = 2 * t_d + (e200 or 0) + t_4 + st
    dr = 1 if score >= 2 else (-1 if score <= -2 else 0)
    # مستوى الإلغاء: آخر قاع H4 تحت الإغلاق (للصاعد) أو آخر قمة فوقه (للهابط)
    inv = None
    if dr == 1:
        inv = next((x for _, x in reversed(lo) if x < c4), None)
    elif dr == -1:
        inv = next((x for _, x in reversed(hi) if x > c4), None)
    return {"dir": dr, "score": score, "clear": abs(score) >= 4, "t_d": t_d, "e200": e200,
            "t_4": t_4, "st": st, "st_txt": st_txt, "inv": inv}


def bias_block(name, b, price, f):
    if not b:
        return f"{name}: ما في بيانات كافية."
    head = {1: "صاعد 🟢", -1: "هابط 🔴", 0: "محايد ⚪"}[b["dir"]]
    if b["dir"]:
        head += " (واضح)" if b["clear"] else " (ضعيف)"
    ic = {1: "🟢", -1: "🔴", 0: "⚪"}
    L = [f"{name} | السعر {f(price)}", f"🧭 الانحياز: {head} | {b['score']:+d} من 5",
         f"{ic[b['t_d']]} ترند اليومي: {nm(b['t_d']).split()[0]}"]
    if b["e200"]:
        L.append(f"{ic[b['e200']]} السعر {'فوق' if b['e200'] == 1 else 'تحت'} متوسط 200 اليومي")
    L += [f"{ic[b['t_4']]} ترند H4: {nm(b['t_4']).split()[0]}", f"{ic[b['st']]} هيكل H4: {b['st_txt']}"]
    if b["inv"] is not None:
        up = b["dir"] == 1
        if (price <= b["inv"]) if up else (price >= b["inv"]):
            L.append(f"⚠️ السعر هلق {'تحت' if up else 'فوق'} مستوى الإلغاء {f(b['inv'])}: انتظر إغلاق شمعة H4")
        else:
            L.append(f"❌ الانحياز بيضعف إذا سكّرت شمعة H4 {'تحت' if up else 'فوق'} {f(b['inv'])}")
    elif not b["dir"]:
        L.append("⏳ ما في اتجاه واضح، الانتظار أحسن")
    return "\n".join(L)


def closed_h4(h1):
    h4 = h1.resample("4h").agg(OHLC).dropna()
    return h4[h4.index + pd.Timedelta(hours=4) <= pd.Timestamp.now(tz="UTC")]


def bias_text():
    out = ["🧭 الانحياز (الاتجاه المتوقع)"]
    try:
        price = analyze()["price"]
        h1 = sr_clean(snap["h1"])
        out.append(bias_block("🥇 الذهب", bias_eval(d1_daily("gold"), closed_h4(h1)), price, lambda x: f"{x:.2f}")
                   + ("\n💤 السوق مسكّر هلق، هاد على آخر سعر" if market_closed() else ""))
    except Exception as e:
        print(f"[bias] gold: {e}", flush=True)
        out.append("🥇 الذهب: ما قدرت جيب البيانات، جرب بعد شوي.")
    try:
        price = float(btc_get(900, 300, ttl=100)["Close"].iloc[-1])
        out.append(bias_block("₿ البتكوين", bias_eval(d1_daily("btc"), closed_h4(btc_get(3600, 1200, ttl=240))),
                              price, btc_fmt))
    except Exception as e:
        print(f"[bias] btc: {e}", flush=True)
        out.append("₿ البتكوين: ما قدرت جيب البيانات، جرب بعد شوي.")
    out.append("(معلومات للمتابعة، مو توصية دخول)")
    return "\n\n".join(out)


# ---------------- خريطة SMC (/smc): كل المفاهيم بأمر واحد للذهب والبتكوين — معلومات بس ----------------
# H4 = الفريم الكبير (HTF)، M15 = الفريم الصغير (LTF). شموع مسكّرة بس. ما بتبعت توصيات وما بتغيّر أي إشارة.
# BOS: إغلاق ورا آخر قمة/قاع مع الاتجاه | CHoCH: أول إغلاق عكس الاتجاه | MSS: CHoCH باندفاع قوي + FVG
# OB: آخر شمعة عكسية قبل الكسر | BB: أوردر بلوك انكسر وكان قبله سحب سيولة | MB: انكسر بدون سحب سيولة
# BAG: فجوة طلعت مع كسر الهيكل والسعر ما رجعلها | CRT: شمعة H4 سحبت طرف اللي قبلها وسكّرت جواتها
SMC_WORDS = ("smc", "سمارت موني")


def smc_scan(df, k=3):
    if df is None or len(df) < 60:
        return None
    O, H, L, C = (df[x].to_numpy(dtype=float) for x in ("Open", "High", "Low", "Close"))
    A, n = atr(df).to_numpy(dtype=float), len(df)
    hi, lo = _swings(df, k)
    hi, lo = dict(hi), dict(lo)
    gaps = []                                        # الفجوات: i = رقم الشمعة التالتة
    for i in range(2, n):
        for d, bot, top in ((1, H[i - 2], L[i]), (-1, H[i], L[i - 2])):
            if top - bot >= 0.25 * A[i]:
                gaps.append({"i": i, "d": d, "bot": bot, "top": top, "bag": False})
    tr, sh, sl, live_h, live_l, ev, obs, fake = 0, None, None, {}, {}, [], [], None
    for i in range(k, n):
        p = i - k                                    # القمة/القاع بينعرف بعد k شموع بس (بلا نظر للمستقبل)
        # الشمعة نفسها أول: سحب سيولة أو كسر لمستويات معروفة من قبلها
        for live, d in ((live_h, -1), (live_l, 1)):
            for j in list(live):
                lv = live[j]
                if (H[i] > lv) if d == -1 else (L[i] < lv):
                    if (C[i] < lv) if d == -1 else (C[i] > lv):
                        fake = {"i": i, "d": d, "lv": lv}
                    del live[j]
        for d in (1, -1):
            s = sh if d == 1 else sl
            if s is None or (C[i] - s[1]) * d <= 0:
                continue
            kind = "CHoCH" if tr == -d else "BOS"
            if kind == "CHoCH":
                g = any(x["d"] == d and i - 2 <= x["i"] <= i + 1 for x in gaps)
                if g and np.abs(C[i - 2:i + 1] - O[i - 2:i + 1]).max() >= 1.2 * A[i]:
                    kind = "MSS"
            ev.append({"i": i, "d": d, "k": kind, "lv": s[1]})
            for x in gaps:                           # فجوة شمعتها الوسطى هي اللي كسرت المستوى
                if x["d"] == d and x["i"] == i + 1:
                    x["bag"] = True
            seg = L[s[0]:i + 1] if d == 1 else -H[s[0]:i + 1]
            m = s[0] + int(seg.argmin())             # طرف الموجة اللي طلع منها الكسر
            ob = next((j for j in range(m, max(m - 6, -1), -1) if (C[j] - O[j]) * d < 0), None)
            if ob is not None and not any(z["j"] == ob and z["d"] == d for z in obs):
                old = [v for q, v in (lo if d == 1 else hi).items() if m - 40 <= q and q + k < m]
                ext = L[m] if d == 1 else H[m]
                swept = bool(old) and (old[-1] - ext) * d > 0
                obs.append({"j": ob, "i": i, "d": d, "bot": L[ob], "top": H[ob], "sw": swept})
            tr = d
            if d == 1:
                sh = None
            else:
                sl = None
        if p in hi:
            sh = (p, hi[p])
            live_h[p] = hi[p]
        if p in lo:
            sl = (p, lo[p])
            live_l[p] = lo[p]
    # حالة الفجوات
    fv, bag = [], []
    for x in gaps:
        ql, qh = L[x["i"] + 1:], H[x["i"] + 1:]
        far, touched = False, False
        if len(ql):
            far = ql.min() <= x["bot"] if x["d"] == 1 else qh.max() >= x["top"]
            touched = ql.min() < x["top"] if x["d"] == 1 else qh.max() > x["bot"]
        if far:
            continue
        (bag if x["bag"] and not touched and len(ql) >= 3 else fv).append(x)
    # حالة البلوكات: سليم (OB) أو انكسر وانقلب دوره (BB / MB)
    ob_, bb, mb = [], [], []
    for z in obs:
        bad = [q for q in range(z["i"] + 1, n) if (C[q] < z["bot"] if z["d"] == 1 else C[q] > z["top"])]
        if not bad:
            ob_.append(z)
            continue
        rest = C[bad[0] + 1:]
        if len(rest) and (rest.max() > z["top"] if z["d"] == 1 else rest.min() < z["bot"]):
            continue                                 # انكسر من الجهتين = انتهى
        (bb if z["sw"] else mb).append({**z, "d": -z["d"]})
    # قمم/قيعان متساوية لسا ما انسحبت
    tol, eqh, eql = 0.15 * A[-1], [], []
    for live, out, f in ((live_h, eqh, max), (live_l, eql, min)):
        q = sorted(live.items())
        for a in range(len(q)):
            for b in range(a + 1, len(q)):
                if abs(q[a][1] - q[b][1]) <= tol:
                    out.append(f(q[a][1], q[b][1]))
    return {"tr": tr, "ev": ev, "idx": df.index, "a": float(A[-1]), "fvg": fv, "bag": bag, "ob": ob_, "bb": bb, "mb": mb,
            "lh": sorted(live_h.values()), "ll": sorted(live_l.values()), "eqh": eqh, "eql": eql, "fake": fake,
            "last": {t: next((e for e in reversed(ev) if e["k"] == t), None) for t in ("BOS", "CHoCH", "MSS")}}


def smc_crt(h4):
    """آخر شمعة H4 مسكّرة: سحبت قمة/قاع اللي قبلها وسكّرت جوا نطاقها؟"""
    if h4 is None or len(h4) < 2:
        return None
    a, b = h4.iloc[-2], h4.iloc[-1]
    up, dn = b["High"] > a["High"], b["Low"] < a["Low"]
    if up == dn or not a["Low"] < b["Close"] < a["High"]:
        return None
    return {"d": 1 if dn else -1, "lo": float(a["Low"]), "hi": float(a["High"])}


def smc_age(t, mins):
    """الوقت الحقيقي من إغلاق الشمعة (بيحسب الويكند كمان)"""
    m = max(0, int((pd.Timestamp.now(tz="UTC") - t).total_seconds() // 60) - mins)
    return "هلق" if m < 15 else (f"قبل {m} دقيقة" if m < 60 else (f"قبل {m / 60:.0f} ساعة" if m < 2880 else f"قبل {m / 1440:.0f} يوم"))


SMC_FAR = 10                                         # ما منعرض مناطق أبعد من 10×ATR عن السعر


def smc_zone(zs, price, f, far):
    """أقرب منطقة شراء (تحت السعر أو حواليه) وأقرب منطقة بيع"""
    out = []
    for d, ic in ((1, "🟢"), (-1, "🔴")):
        c = [z for z in zs if z["d"] == d and (z["bot"] <= price if d == 1 else z["top"] >= price)
             and max(price - z["top"], z["bot"] - price) <= far]
        if c:
            z = min(c, key=lambda x: max(0.0, price - x["top"] if d == 1 else x["bot"] - price))
            out.append(f"{ic} {f(z['bot'])}-{f(z['top'])}" + (" 📍السعر جواتها" if z["bot"] <= price <= z["top"] else ""))
    return " | ".join(out) or "ما في قريب"


def smc_block(name, h4, m15, price, f):
    S = [("H4", 240, smc_scan(h4)), ("M15", 15, smc_scan(m15))]
    if any(s is None for _, _, s in S):
        return f"{name}: ما في بيانات كافية."
    ic = {1: "🟢 صاعد", -1: "🔴 هابط", 0: "⚪ مو واضح"}

    def two(title, fn):
        return [title] + [f"   {t}: {fn(s, mn)}" for t, mn, s in S]

    def event(k):
        def g(s, mn):
            e = s["last"][k]
            return f"{ic[e['d']]} عند {f(e['lv'])} ({smc_age(s['idx'][e['i']], mn)})" if e else "ما في"
        return g

    def liq(s, mn):
        u, d = [x for x in s["lh"] if x > price], [x for x in s["ll"] if x < price]
        return f"فوق {f(u[0]) if u else 'ما في'} | تحت {f(d[-1]) if d else 'ما في'}"

    def eq(s, mn):
        u, d = [x for x in s["eqh"] if 0 < x - price <= SMC_FAR * s["a"]], [x for x in s["eql"] if 0 < price - x <= SMC_FAR * s["a"]]
        t = ([f"قمم {f(min(u))}"] if u else []) + ([f"قيعان {f(max(d))}"] if d else [])
        return " | ".join(t) or "ما في قريب"

    def fk(s, mn):
        x = s["fake"]
        if not x:
            return "ما في"
        return (f"{'🟢 تحت قاع' if x['d'] == 1 else '🔴 فوق قمة'} {f(x['lv'])} ورجع "
                f"({smc_age(s['idx'][x['i']], mn)})")

    L = [f"🧩 خريطة SMC | {name} | السعر {f(price)}", ""]
    for k, t in (("BOS", "1️⃣ BOS كسر الهيكل"), ("CHoCH", "2️⃣ CHoCH تغيّر السلوك"), ("MSS", "3️⃣ MSS تحوّل الهيكل (باندفاع)")):
        L += two(t, event(k))
    for k, t in (("fvg", "4️⃣ FVG فجوة القيمة العادلة"), ("ob", "5️⃣ OB أوردر بلوك"),
                 ("bb", "6️⃣ BB بلوك الكسر"), ("mb", "7️⃣ MB بلوك التخفيف")):
        L += two(t, lambda s, mn, k=k: smc_zone(s[k], price, f, SMC_FAR * s["a"]))
    L += two("8️⃣ السيولة 💧 (لسا ما انسحبت)", liq)
    L += two("9️⃣ EQH/EQL قمم وقيعان متساوية", eq)
    L += two("🔟 BAG فجوة كسر ما رجعلها السعر", lambda s, mn: smc_zone(s["bag"], price, f, SMC_FAR * s["a"]))
    L += two("1️⃣1️⃣ اختراق وهمي (آخر واحد)", fk)
    c = smc_crt(h4)
    L += ["1️⃣2️⃣ CRT نطاق الشمعة (آخر شمعة H4)",
          "   ما في" if not c else f"   {'🟢 سحبت القاع' if c['d'] == 1 else '🔴 سحبت القمة'} ورجعت | النطاق {f(c['lo'])}-{f(c['hi'])}"]
    a, b = S[0][2]["tr"], S[1][2]["tr"]
    L += ["1️⃣3️⃣ الفريم الكبير والصغير", f"   H4: {ic[a]} | M15: {ic[b]}", "1️⃣4️⃣ اختيار الفريم",
          "   H4 للاتجاه، M15 للتفاصيل", ""]
    L.append("✅ الفريمين بنفس الاتجاه" if a and a == b else "⏳ الفريمين مو متفقين، الانتظار أحسن")
    L.append("(معلومات للمتابعة، مو توصية دخول)")
    return "\n".join(L)


def smc_gold():
    price = analyze()["price"]
    m15 = sr_clean(get("15m", "10d", ttl=170))
    m15 = m15[m15.index + pd.Timedelta(minutes=15) <= pd.Timestamp.now(tz="UTC")]
    return (smc_block("🥇 الذهب", closed_h4(sr_clean(snap["h1"])), m15, price, lambda x: f"{x:.2f}")
            + ("\n💤 السوق مسكّر هلق، هاد على آخر سعر" if market_closed() else ""))


def smc_btc():
    m15 = btc_get(900, 300, ttl=100)
    return smc_block("₿ البتكوين", closed_h4(btc_get(3600, 1200, ttl=240)), m15, float(m15["Close"].iloc[-1]), btc_fmt)


def smc_send(cid):
    for name, fn in (("🥇 الذهب", smc_gold), ("₿ البتكوين", smc_btc)):
        try:
            reply(cid, fn())
        except Exception as e:
            print(f"[smc] {name}: {e}", flush=True)
            reply(cid, f"{name}: ما قدرت جيب البيانات، جرب بعد شوي.")


# ===================== توصيات SMC 🧩 (ذهب + بتكوين) — ديمو، لصاحب البوت وللمشتركين: /smcs /smc_on /smc_off /smcbt =====================
# القواعد تثبتت قبل ما نشوف أي نتيجة (2-1-2027)، والبيع نفس الشي بالمقلوب:
# 1) هيكل H4 صاعد (HTF) 2) على M15: سحب سيولة تحت قاع وإغلاق فوقه (اختراق وهمي) 3) خلال 8 ساعات كسر هيكل لفوق (BOS/CHoCH/MSS)
# 4) خلال 8 ساعات كمان رجعة للأوردر بلوك أو الـ FVG تبع هالحركة + شمعة خضرا ← شراء.
# الوقف تحت سحب السيولة، الهدف 2R، أقصى مدة 8 ساعات. /smcbt إذا سقط بسوق بيطفي توصيات هالسوق. والحكم الحي بعد 50 صفقة.
SMS_GOAL, SMS_RR, SMS_WIN, SMS_MAXA = 50, 2.0, 32, 6.0
SMS = {"smg": {"name": "الذهب 🥇", "ic": "🧩🥇", "f": lambda x: f"{x:.2f}", "min": 0.0009, "cost": lambda p: SPREAD, "mul": 1.0,
               "ct": f"بعد سبريد {SPREAD}$"},
       "smb": {"name": "البتكوين ₿", "ic": "🧩₿", "f": lambda x: btc_fmt(x), "min": 0.003, "cost": lambda p: BTC_COST * p, "mul": SRB_LOT,
               "ct": SRB_COST}}
sms = {"on": os.getenv("SMS_ON", "1") == "1", "running": False}


def sms_trend(df, k=3):
    """اتجاه الهيكل بعد إغلاق كل شمعة (1 / -1 / 0)، بنفس منطق خريطة SMC"""
    H, L, C = (df[x].to_numpy(dtype=float) for x in ("High", "Low", "Close"))
    hi, lo = (dict(x) for x in _swings(df, k))
    tr, sh, sl, out = 0, None, None, np.zeros(len(C), dtype=int)
    for i in range(len(C)):
        if sh is not None and C[i] > sh:
            tr, sh = 1, None
        if sl is not None and C[i] < sl:
            tr, sl = -1, None
        sh, sl = hi.get(i - k, sh), lo.get(i - k, sl)
        out[i] = tr
    return out


def sms_signals(df, h4t, d, k=3):
    """df شموع M15 مسكّرة، h4t اتجاه H4 المعروف عند إغلاق كل شمعة. بيرجع [(رقم شمعة الإشارة، طرف سحب السيولة، السبب)]"""
    O, H, L, C = (df[x].to_numpy(dtype=float) for x in ("Open", "High", "Low", "Close"))
    if d == -1:
        O, H, L, C = -O, -L, -H, -C                    # البيع = نفس المنطق على السعر المقلوب
    A = atr(df).to_numpy(dtype=float)
    hi, lo = (dict(x) for x in _swings(pd.DataFrame({"High": H, "Low": L}), k))
    sh, live, st, out = None, [], None, []             # live: قيعان ما انسحبت، آخر وحدة هي الأعلى
    for i in range(k, len(C)):
        swept = None
        while live and L[i] < live[-1]:
            lv = live.pop()
            if C[i] > lv and swept is None:
                swept = lv
        brk = sh is not None and C[i] > sh
        if st and L[i] < st["ext"]:
            st = None                                  # انكسر طرف السحب: الفكرة لغت
        if swept is not None:
            st = {"i": i, "ext": L[i], "lv": swept, "e": None, "z": []}
        elif st and st["e"] is None:
            if i - st["i"] > SMS_WIN:
                st = None
            elif brk:
                st["e"] = i
                for g in range(st["i"] + 1, i + 1):
                    if L[g] - H[g - 2] >= 0.25 * A[g]:
                        st["z"].append((H[g - 2], L[g], "FVG"))
                ob = next((j for j in range(st["i"] + 1, st["i"] - 6, -1) if 0 <= j < i and C[j] < O[j]), None)
                if ob is not None:
                    st["z"].append((L[ob], H[ob], "أوردر بلوك"))
                st["z"] = [z for z in st["z"] if z[1] < C[i]]
        elif st:
            if i - st["e"] > SMS_WIN:
                st = None
            else:
                hit = [z for z in st["z"] if L[i] <= z[1] and C[i] > z[0]]
                if hit and C[i] > O[i] and h4t[i] == d:
                    out.append((i, st["ext"] * d, max(hit, key=lambda z: z[1])[2], st["lv"] * d))
                    st = None
                elif i == st["e"] + 1 and L[i] - H[i - 2] >= 0.25 * A[i]:
                    st["z"].append((H[i - 2], L[i], "FVG"))   # الفجوة اللي تركتها شمعة الكسر نفسها
        if brk:
            sh = None
        sh = hi.get(i - k, sh)
        if i - k in lo:
            live.append(lo[i - k])
    return out


def sms_h4(m15, h4):
    """اتجاه H4 عند إغلاق كل شمعة M15، من شموع H4 المسكّرة بس"""
    t = np.r_[0, sms_trend(h4)]
    return t[(h4.index + pd.Timedelta(hours=4)).searchsorted(m15.index + pd.Timedelta(minutes=15), side="right")]


def sms_risk(e, ext, d, a, cf):
    """مسافة الوقف أو None إذا الصفقة ما بتنفع"""
    r = (e - (ext - d * 0.1 * a)) * d
    if r <= 0:
        return None
    mn = cf["min"] * e
    return None if r > SMS_MAXA * a and r > mn else max(r, mn)


def sms_run(df, cf):
    """الاختبار: [(شمعة الدخول، الاتجاه، R بلا تكلفة، التكلفة بالـR)]، الدخول على افتتاح الشمعة الجاية"""
    o, h, l, c = (df[x].to_numpy(dtype=float) for x in ("Open", "High", "Low", "Close"))
    A, n = atr(df).to_numpy(dtype=float), len(df)
    ht = sms_h4(df, df.resample("4h").agg(OHLC).dropna())
    S = sorted((i, d, x) for d in (1, -1) for i, x, _, _ in sms_signals(df, ht, d))
    out, free = [], df.index[0]
    for q, d, ext in S:
        i = q + 1
        if i >= n or df.index[i] < free:
            continue
        e = o[i]
        risk = sms_risk(e, ext, d, A[q], cf)
        end = df.index[i] + pd.Timedelta(hours=SRA_HOURS)
        k = int(df.index.searchsorted(end))
        if risk is None or k >= n:
            continue
        sl, tp, R, j = e - d * risk, e + d * SMS_RR * risk, None, i
        for j in range(i, k):
            if (l[j] <= sl) if d == 1 else (h[j] >= sl):   # الوقف أولاً إذا انضربوا الاتنين بنفس الشمعة
                R = ((min(sl, o[j]) if d == 1 else max(sl, o[j])) - e) * d / risk
                break
            if (h[j] >= tp) if d == 1 else (l[j] <= tp):
                R = SMS_RR
                break
        out.append((i, d, float((c[j] - e) * d / risk if R is None else R), float(cf["cost"](e) / risk)))
        free = df.index[j] + pd.Timedelta(minutes=75)      # ساعة راحة بعد كل صفقة، متل الحي
    return out


def sms_title(key):
    return f"{SMS[key]['ic']} توصيات SMC على {SMS[key]['name']} (ديمو)"


def sms_all(fn):
    """لصاحب البوت وللمشتركين (2-1-2027: طلبها صاحب البوت، وكلهن على حساب تجريبي). fn(cid) = النص"""
    for c_ in [CHAT] + [x for x in EXTRA if x != str(CHAT)]:
        reply(c_, fn(c_))


def sms_step(key):
    cf = SMS[key]
    journal_load()
    if not journal["loaded"]:
        return
    now, gold = pd.Timestamp.now(tz="UTC"), key == "smg"
    m = my_db(key)
    if not m["open"] and not m.get("on", sms["on"]):
        return
    if gold:
        if market_closed(now) or snap.get("m15") is None or snap.get("h1") is None:
            return
        raw = snap["m15"]
        px = float(raw["Close"].iloc[-1])
    else:
        px = btc_live()
        if not px:
            return
        raw = srb_m15(px)
    f, mul = cf["f"], cf["mul"]
    with _my_lock:
        m = my_db(key)
        if m["open"]:
            x = sra_track(m, raw, now)
            if not x:
                return
            o_ = m["open"]
            usd = round(((x[0] - o_["e"]) * o_["d"] - cf["cost"](o_["e"])) * mul, 2)
            my_add(m, usd, local_now().hour)
            m["open"], m["x"] = None, int(now.timestamp())
            stop = m["n"] == SMS_GOAL and m["eq"] <= 0
            if stop:
                m["on"] = False
            journal_save()
            sms_all(lambda _: f"{cf['ic']} {'✅' if usd > 0 else '❌'} خلصت توصية SMC ({'شراء' if o_['d'] == 1 else 'بيع'}): {x[1]} على {f(x[0])}\n"
                        f"النتيجة {usd:+.2f}$ (لكل 0.01، {cf['ct']}) | صفقة {m['n']} من {SMS_GOAL} | المجموع {m['eq']:+.1f}$")
            if m["n"] == SMS_GOAL:
                sms_all(lambda _: my_text(m, sms_title(key), SMS_GOAL, cf["ct"]) + (
                    "\n\n⏹️ خلصت التجربة خسرانة، فطفّيتها." if stop else "\n\nابعت النتيجة لـ Claude لنقرر الخطوة الجاية."))
            return
        bar = int(now.floor("15min").timestamp()) - 900        # آخر شمعة مسكّرة
        if m.get("bar") == bar or now.timestamp() - m.get("x", 0) < 3600 or news_block(now) or (gold and not live_ok(now)):
            return
        if gold:
            m15 = sr_clean(get("15m", "10d", ttl=170))
            m15 = m15[m15.index + pd.Timedelta(minutes=15) <= now]
            h1 = sr_clean(snap["h1"])
        else:
            m15, h1 = btc_get(900, 900, ttl=100), btc_get(3600, 1200, ttl=240)
        if len(m15) < 200 or int(m15.index[-1].timestamp()) != bar:
            return                                             # الشمعة لسا ما وصلت من المصدر، منعيد بالفحص الجاي
        m["bar"] = bar
        h4t, a = sms_h4(m15, closed_h4(h1)), float(atr(m15).iloc[-1])
        s_ = next(((d, *x[1:]) for d in (1, -1) for x in sms_signals(m15, h4t, d)[-1:] if x[0] == len(m15) - 1), None)
        if not s_:
            return
        d, ext, why, lv = s_
        risk = sms_risk(px, ext, d, a, cf)
        if risk is None:
            return
        m["open"] = {"d": d, "e": round(px, 2), "sl": round(px - d * risk, 2), "tp": round(px + d * SMS_RR * risk, 2), "t": int(now.timestamp())}
        journal_save()
        o_, usd = m["open"], (risk + cf["cost"](px)) * mul
        sms_all(lambda c_: f"{cf['ic']} توصية SMC (ديمو) — {'شراء 🟢' if d == 1 else 'بيع 🔴'} {cf['name']}\n"
                    f"الدخول: {f(o_['e'])}\n🛑 الوقف: {f(o_['sl'])}\n🎯 الهدف: {f(o_['tp'])}\n"
                    f"السبب: H4 {'صاعد' if d == 1 else 'هابط'} + سحب سيولة {'تحت' if d == 1 else 'فوق'} {f(lv)} + كسر هيكل + رجعة لـ {why}\n"
                    f"الخسارة إذا انضرب الوقف: {usd:.1f}$ على 0.01\n{acc_line(c_, usd)}\n"
                    f"المدة لحد {SRA_HOURS} ساعات، والبوت بيخبرك بالنتيجة.\n"
                    "⚠️ فكرة لسا ما ثبتت: حساب تجريبي بس، مو حقيقي. النتائج: /smcs"
                    + (f"\n{HOLI_NOTE}" if holiday() else ""))


def sms_cmd(text, own=True):
    if own and text.startswith(("/smc_on", "/smc_off")):
        for k in SMS:
            my_db(k)["on"] = text.startswith("/smc_on")
        journal_save()
    return "\n\n━━━━━━━━━━\n\n".join(
        my_text(my_db(k), sms_title(k), SMS_GOAL, SMS[k]["ct"])
        + f"\nالحالة: {'شغالة ✅' if my_db(k).get('on', sms['on']) else 'متوقفة ⏸️'}" for k in SMS) + ("\n\n/smc_on /smc_off | الاختبار: /smcbt" if own else "")


def run_smcbt(cid):
    try:
        reply(cid, "⏳ اختبار توصيات SMC 🧩 على السنين القديمة، ذهب وبتكوين. بتوصلك رسالتين، ممكن ياخد 15-30 دقيقة. لا تعيد الأمر.")
        for key, get_ in (("smg", lambda: trold_data(pd.Timestamp.now(tz="UTC").floor("15min"), OBK_REQ)), ("smb", obk_btc_data)):
            cf = SMS[key]
            try:
                df = get_()
                T = sms_run(df, cf)
                L, ok = ob_report(f"🧩 توصيات SMC — {cf['name']}\n{cf['ct']} | M15 مع H4 | الهدف {SMS_RR:.0f}R",
                                  [(i, d, r - c_) for i, d, r, c_ in T], df.index)
                L += ["", "للمعلومات بس (ما بتغيّر الحكم):", f"   قبل التكلفة: {line([x[2] for x in T])}",
                      f"   لو التكلفة ضعفين: {line([r - 2 * c_ for _, _, r, c_ in T])}", ""]
                if ok:
                    L.append("✅ نجح حسب قاعدتك. التوصيات بتكمّل ديمو. ابعت النتيجة لـ Claude.")
                else:
                    with _my_lock:
                        my_db(key)["on"] = False
                        journal_save()
                    L.append(f"❌ ما نجح حسب قاعدتك ← طفّيت توصيات SMC على {cf['name']}.")
                reply(cid, "\n".join(L))
                del df
                gc.collect()
            except Exception as e:
                reply(cid, f"🧩 خطأ باختبار {cf['name']}: {str(e)[:200]}")
    finally:
        sms["running"] = False


def num_arg(text, default):
    """الرقم من الأمر: يقبل /backtest 600 و /backtest_600 و /backtest600 والأرقام العربية ٦٠٠"""
    m = re.search(r"\d+", re.sub(r"@\S+", " ", text))   # تجاهل اسم البوت إذا فيه أرقام
    try:
        return int(m.group()) if m else default
    except Exception:
        return default


def commands():
    if not TOKEN:
        print("[commands] NO TOKEN FOUND - add TELEGRAM_TOKEN in Render Environment", flush=True)
        return
    try:
        me = requests.get(f"https://api.telegram.org/bot{TOKEN}/getMe", timeout=15).json()
        print(f"[commands] getMe: {me.get('ok')} {me.get('description', '')}", flush=True)
        requests.get(f"https://api.telegram.org/bot{TOKEN}/deleteWebhook", timeout=15)
    except Exception as e:
        print(f"[commands] startup error: {e}", flush=True)
    offset = 0
    while True:
        try:
            r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                             params={"offset": offset, "timeout": 30}, timeout=40).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                text = (msg.get("text") or "").strip().lower()
                cid = msg.get("chat", {}).get("id")
                if not cid:
                    continue
                print(f"[commands] got: {text}", flush=True)
                global CHAT
                if not CHAT:
                    CHAT = str(cid)
                    print(f"[commands] CHAT_ID auto-set to {CHAT}", flush=True)
                if str(cid) != str(CHAT):
                    who = msg.get("from", {})
                    name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x) or "؟"
                    if str(cid) not in EXTRA:
                        reply(cid, f"👋 أهلاً {name}! رقمك: {cid}\nابعت هالرقم لصاحب البوت ليضيفك.")
                        if cid not in asked:
                            asked.add(cid)
                            send_owner = f"👤 شخص جديد بعت للبوت: {name}" + (
                                f" (@{who['username']})" if who.get("username") else "") + (
                                f"\nرقمه: {cid}\nلتضيفه: على Render ← Environment حط EXTRA_CHATS = {cid}"
                                "\n(إذا في أكتر من شخص افصل بينهن بفاصلة: 111,222)")
                            reply(CHAT, send_owner)
                        continue
                    if not (text.startswith(VIEW_CMDS) or text in BIAS_WORDS) or text.startswith(("/stats_reset", "/smcbt", "/smc_on", "/smc_off")):
                        reply(cid, "🔒 هالأمر لصاحب البوت بس. المتاح إلك:\n" + " ".join(VIEW_CMDS))
                        continue
                if text.startswith("/id"):
                    reply(cid, f"رقمك: {cid}")
                    continue
                if text.startswith("/tawsiya"):
                    reply(cid, "⏳ جاري التحليل...")
                    rr = analyze()
                    if (rr["elite"] or rr.get("fast") or rr.get("range")) and ANTHROPIC_KEY:
                        rr["ai"] = ai_review(rr)
                    nb = news_block()
                    reply(cid, ("💤 السوق مسكّر هلق: هاد تحليل على آخر سعر، مو توصية دخول.\n\n" if market_closed() else "")
                          + fmt(rr, full=True) + (
                        f"\n\n📰⚠️ انتبه: خبر قوي قريب ({nb['title']} {news_local(nb['t']):%H:%M}). "
                        "الأفضل عدم الدخول الآن." if nb else ""))
                elif text.split()[:1] in (["/buy"], ["شراء"], ["/sell"], ["بيع"], ["/close"], ["سكر"], ["سكّر"], ["/my"], ["سجلي"]):
                    try:                               # لصاحب البوت بس (المشتركين بينوقفوا فوق)
                        w_ = text.split()[0]
                        if w_ in ("/buy", "شراء", "/sell", "بيع"):
                            reply(cid, my_open(1 if w_ in ("/buy", "شراء") else -1, text))
                        elif w_ in ("/my", "سجلي"):
                            reply(cid, my_text(my_db()))
                        else:
                            px_ = None if market_closed() else spot_price()
                            reply(cid, my_close(px_, "سكّرت") if px_ else "⚠️ السوق مسكّر أو ما وصلني سعر. جرب بعد شوي.")
                    except Exception as e:
                        reply(cid, f"📝 خطأ بالسجل: {str(e)[:150]}")
                elif text.split()[:1] in (["/acc"], ["حسابي"]):
                    reply(cid, acc_set(cid, text))
                elif text.split()[:1] in (["/nb"], ["/nb_on"], ["/nb_off"]):
                    try:
                        m_ = my_db("nb")
                        if text.startswith(("/nb_on", "/nb_off")):
                            m_["on"] = text.startswith("/nb_on")
                            journal_save()
                        reply(cid, my_text(m_, NB_TITLE, NB_GOAL, SRB_COST)
                              + f"\n\nالحالة: {'شغالة ✅' if m_.get('on', nb['on']) else 'متوقفة ⏸️'} (/nb_on /nb_off)")
                    except Exception as e:
                        reply(cid, f"🌙₿ خطأ: {str(e)[:150]}")
                elif text.split()[:1] in (["/twb"], ["/twb_on"], ["/twb_off"]):
                    try:
                        m_ = my_db("srb")
                        own = str(cid) == str(CHAT)
                        if own and text.startswith(("/twb_on", "/twb_off")):
                            m_["on"] = text.startswith("/twb_on")
                            journal_save()
                        reply(cid, my_text(m_, SRB_TITLE, SRA_GOAL, SRB_COST)
                              + f"\n\nالحالة: {'شغالة ✅' if m_.get('on', srb['on']) else 'متوقفة ⏸️'}" + (" (/twb_on /twb_off)" if own else ""))
                    except Exception as e:
                        reply(cid, f"🧪₿ خطأ: {str(e)[:150]}")
                elif text.split()[:1] in (["/tw"], ["/tw_on"], ["/tw_off"], ["توصياتي"]):
                    try:
                        m_ = my_db("sra")
                        own = str(cid) == str(CHAT)
                        if own and text.startswith(("/tw_on", "/tw_off")):
                            m_["on"] = text.startswith("/tw_on")
                            journal_save()
                        reply(cid, my_text(m_, "🧪 التوصيات التجريبية (ديمو)", SRA_GOAL)
                              + f"\n\nالحالة: {'شغالة ✅' if m_.get('on', sra['on']) else 'متوقفة ⏸️'}" + (" (/tw_on /tw_off)" if own else ""))
                    except Exception as e:
                        reply(cid, f"🧪 خطأ: {str(e)[:150]}")
                elif text.startswith("/g15_on"):
                    if not gk["loaded"]:
                        gk_restore()
                    gk["on"] = True
                    gk_persist()
                    reply(cid, "⏱ عكس الشمعة الكبيرة شغال ✅. بيفحص بعد كل شمعة 15 دقيقة (بس مع بيانات فورية)."
                               + ("" if TD_KEY else "\n⚠️ ما في مفتاح Twelve Data، فما رح تطلع إشارات.")
                               + "\nلإيقافه: /g15_off")
                elif text.startswith("/g15_off"):
                    if not gk["loaded"]:
                        gk_restore()
                    had = gk["sig"] is not None
                    gk.update(on=False, sig=None)
                    gk_persist()
                    reply(cid, "⏱ عكس الشمعة الكبيرة متوقف ⏸️." + ("\n(في صفقة مفتوحة، سكّرها بنفسك.)" if had else ""))
                elif text.startswith("/dtlog") and not DTL_ON:
                    reply(cid, "📓 السجل الصامت موقّف: فكرة القمتين/القاعين ما نجحت على السنين الأقدم (/dtold).")
                elif text.startswith("/dtlog"):
                    try:
                        reply(cid, dtl_text(dtl_closed()))
                    except Exception as e:
                        reply(cid, f"📓 خطأ بالسجل: {e}")
                elif text.startswith("/trendold"):
                    if trold["running"]:
                        reply(cid, "اختبار مع الترند القديم شغال، انتظر النتيجة.")
                    else:
                        trold["running"] = True
                        threading.Thread(target=run_trend_old, args=(cid,), daemon=True).start()
                elif text.startswith("/flipold"):
                    if flip_bt["running"]:
                        reply(cid, "اختبار الفليب شغال، انتظر النتيجة.")
                    else:
                        flip_bt["running"] = True
                        threading.Thread(target=run_flip_old, args=(cid,), daemon=True).start()
                elif text.startswith("/flipbt"):
                    if flip_bt["running"]:
                        reply(cid, "اختبار الفليب شغال، انتظر النتيجة.")
                    else:
                        flip_bt["running"] = True
                        threading.Thread(target=run_flip_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/dtold"):
                    if dt_bt["running"]:
                        reply(cid, "اختبار القمتين والقاعين شغال، انتظر النتيجة.")
                    else:
                        dt_bt["running"] = True
                        threading.Thread(target=run_dt_old, args=(cid,), daemon=True).start()
                elif text.startswith("/dtbt"):
                    if dt_bt["running"]:
                        reply(cid, "اختبار القمتين والقاعين شغال، انتظر النتيجة.")
                    else:
                        dt_bt["running"] = True
                        threading.Thread(target=run_dt_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/m30bt"):
                    if m30_bt["running"]:
                        reply(cid, "اختبار شمعة النص ساعة شغال، انتظر النتيجة.")
                    else:
                        m30_bt["running"] = True
                        threading.Thread(target=run_m30_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/g15old"):
                    if g15o["running"] or oldbt["running"] or trold["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /g15old.")
                    else:
                        g15o["running"] = True
                        threading.Thread(target=run_g15_old, args=(cid,), daemon=True).start()
                elif text.startswith("/g15bt"):
                    if g15_bt["running"]:
                        reply(cid, "اختبار صفقات الذهب القصيرة شغال، انتظر النتيجة.")
                    else:
                        g15_bt["running"] = True
                        threading.Thread(target=run_g15_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/g15"):
                    if not gk["loaded"]:
                        gk_restore()
                    reply(cid, gk_status())
                elif text.startswith("/d1_on"):
                    if not d1["loaded"]:
                        d1_restore()
                    d1["on"] = True
                    d1_persist()
                    reply(cid, "📈 الكسر اليومي (ذهب + بتكوين) شغال ✅. بيفحص بعد ما تسكر كل شمعة يومية.\nلإيقافه: /d1_off")
                elif text.startswith("/d1_off"):
                    if not d1["loaded"]:
                        d1_restore()
                    had = any(d1["sig"].values())
                    d1.update(on=False, sig={})
                    d1_persist()
                    reply(cid, "📈 الكسر اليومي متوقف ⏸️."
                               + ("\n(وقفت متابعة الصفقات المفتوحة، تابعها بنفسك.)" if had else ""))
                elif text.startswith("/d1bt"):
                    if d1_bt["running"]:
                        reply(cid, "اختبار الكسر اليومي شغال، انتظر النتيجة.")
                    else:
                        d1_bt["running"] = True
                        threading.Thread(target=run_d1_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/d1"):
                    if not d1["loaded"]:
                        d1_restore()
                    reply(cid, d1_status())
                elif text.startswith("/btc30_on"):
                    if not b30["loaded"]:
                        b30_restore()
                    b30["on"], b30["done"] = True, None
                    b30_persist()
                    reply(cid, "🕧₿ البتكوين على النص ساعة شغال ✅. بيفحص كل ما تسكر شمعة 30 دقيقة.\n"
                               "⚠️ ديمو بس لحد 30 صفقة.\nلإيقافه: /btc30_off")
                elif text.startswith("/btc30_off"):
                    had = b30["sig"] is not None
                    b30.update(on=False, sig=None, be=False, t0=None, t_open=None)
                    b30_persist()
                    reply(cid, "🕧₿ البتكوين على النص ساعة متوقف ⏸️."
                               + ("\n(وقفت متابعة الصفقة المفتوحة، تابعها بنفسك.)" if had else ""))
                elif text.startswith("/btc30"):
                    if not b30["loaded"]:
                        b30_restore()
                    reply(cid, b30_status())
                elif text.startswith("/btch_on"):
                    if not bh["loaded"]:
                        bh_restore()
                    bh["on"], bh["last_bar"] = True, None
                    bh_persist()
                    reply(cid, "⏱₿ البتكوين على الساعة شغال ✅. بيفحص كل ما تسكر شمعة ساعة.\nلإيقافه: /btch_off")
                elif text.startswith("/btch_off"):
                    had = bh["sig"] is not None
                    bh.update(on=False, sig=None, be=False, t0=None, t_open=None)
                    bh_persist()
                    reply(cid, "⏱₿ البتكوين على الساعة متوقف ⏸️."
                               + ("\n(وقفت متابعة الصفقة المفتوحة، تابعها بنفسك.)" if had else ""))
                elif text.startswith("/btchbt"):
                    if bh_bt["running"]:
                        reply(cid, "اختبار البتكوين على الساعة شغال، انتظر النتيجة.")
                    else:
                        bh_bt["running"] = True
                        threading.Thread(target=run_bh_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/btch"):
                    if not bh["loaded"]:
                        bh_restore()
                    reply(cid, bh_status())
                elif text.startswith("/btca_on"):
                    if not ba["loaded"]:
                        ba_load()
                    ba["on"] = True
                    ba_persist()
                    reply(cid, "🔔₿ تنبيهات مستويات البتكوين شغالة ✅. بيوصلك تنبيه لما السعر يقرب من دعم أو مقاومة.\n"
                               "شوف المستويات: /btcsr | لإيقافها: /btca_off")
                elif text.startswith("/btca_off"):
                    if not ba["loaded"]:
                        ba_load()
                    ba["on"] = False
                    ba_persist()
                    reply(cid, "🔔₿ تنبيهات مستويات البتكوين متوقفة ⏸️.\nلترجعها: /btca_on")
                elif text.startswith("/btcsr"):
                    if not ba["loaded"]:
                        ba_load()
                    try:
                        reply(cid, btc_sr_text())
                    except Exception as e:
                        reply(cid, f"🧱₿ خطأ: {e}")
                elif text.startswith("/btcf_on"):
                    if not bf["loaded"]:
                        bf_restore()
                    bf["on"], bf["last_bar"] = True, None
                    bf_persist()
                    reply(cid, "⚡₿ البتكوين السريع (M15) شغال ✅. بيفحص كل ما تسكر شمعة 15 دقيقة.\nلإيقافه: /btcf_off")
                elif text.startswith("/btcf_off"):
                    had = bf["sig"] is not None
                    bf.update(on=False, sig=None, be=False, t0=None, t_open=None)
                    bf_persist()
                    reply(cid, "⚡₿ البتكوين السريع متوقف ⏸️."
                               + ("\n(وقفت متابعة الصفقة المفتوحة، تابعها بنفسك.)" if had else ""))
                elif text.startswith("/btcfbt"):
                    if bf_bt["running"]:
                        reply(cid, "اختبار البتكوين السريع شغال، انتظر النتيجة.")
                    else:
                        bf_bt["running"] = True
                        threading.Thread(target=run_bf_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/btcf"):
                    if not bf["loaded"]:
                        bf_restore()
                    reply(cid, bf_status())
                elif text.startswith("/btcsmcbt"):
                    if btc_bt["running"]:
                        reply(cid, "في اختبار بتكوين شغال، انتظر النتيجة.")
                    else:
                        btc_bt["running"] = True
                        threading.Thread(target=run_btcsmc_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/btcsmce_on") or text.startswith("/btcsmce_off"):
                    if not btc["loaded"]:
                        btc_restore()
                    btc["smce"] = text.startswith("/btcsmce_on")
                    btc_persist()
                    reply(cid, "🧩₿ دخول SMC للبتكوين " + ("شغال ✅ (صفقات إضافية عند OB/FVG بعد سحب سيولة أو كسر قوي)."
                                                       if btc["smce"] else "متوقف ⏸️."))
                elif text.startswith("/btcsmc_on") or text.startswith("/btcsmc_off"):
                    if not btc["loaded"]:
                        btc_restore()
                    btc["smc"] = text.startswith("/btcsmc_on")
                    btc_persist()
                    reply(cid, "🧩₿ فلتر SMC للبتكوين " + ("شغال ✅ (التوصية لازم يكون معها OB/FVG/سيولة/كسر قوي، وبلا كسر ضعيف)."
                                                      if btc["smc"] else "متوقف ⏸️ (تحليل SMC بيضل ينكتب بالتوصية كمعلومة)."))
                elif text.startswith("/btc_on"):
                    btc["on"] = True
                    btc["last_bar"] = None
                    btc_persist()
                    reply(cid, "₿ توصيات البتكوين شغالة ✅ (24/7 حتى بالويكند). البوت بيفحص كل ما تسكر شمعة ساعة.\n"
                               "لإيقافها: /btc_off | للاختبار على سنة: /btcbt")
                elif text.startswith("/btc_off"):
                    had = btc["sig"] is not None
                    btc.update(on=False, sig=None, be=False, t0=None, t_open=None)
                    btc_persist()
                    reply(cid, "₿ توصيات البتكوين متوقفة ⏸️. توصيات الذهب ما تأثرت."
                               + ("\n(وقفت كمان متابعة صفقة البتكوين المفتوحة، تابعها بنفسك.)" if had else "")
                               + "\nلترجعها: /btc_on")
                elif text.startswith("/btcbt"):
                    if btc_bt["running"]:
                        reply(cid, "اختبار البتكوين شغال، انتظر النتيجة.")
                    else:
                        btc_bt["running"] = True
                        threading.Thread(target=run_btc_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/btc"):
                    reply(cid, btc_status())
                elif text.startswith("/allday_on"):
                    allday["on"] = True
                    reply(cid, "🌍 التوصيات على مدار الساعة (ما عدا توقف السوق اليومي 23:00-00:00 تقريباً).\n"
                               "🕒 التوصيات خارج لندن/نيويورك بيكون مكتوب عليها 'سيولة أقل'.")
                elif text.startswith("/allday_off"):
                    allday["on"] = False
                    reply(cid, "🕘 التوصيات بس بجلسة لندن + نيويورك (09:00-22:00 بتوقيت ألمانيا).")
                elif text.startswith("/news_on"):
                    news["on"] = True
                    reply(cid, f"📰 فلتر الأخبار مفعّل ({NEWS_BEFORE} د قبل الخبر و{NEWS_AFTER} د بعده).")
                elif text.startswith("/news_off"):
                    news["on"] = False
                    reply(cid, "⏸️ فلتر الأخبار متوقف (التوصيات بتطلع حتى وقت الأخبار).")
                elif text.startswith("/news"):
                    reply(cid, news_text())
                elif text.startswith("/ai"):
                    if not ANTHROPIC_KEY:
                        reply(cid, "أضف ANTHROPIC_API_KEY في Environment على Render لتفعيل العقل الذكي.")
                    else:
                        reply(cid, "🧠 جاري التفكير والبحث بالأخبار...")
                        reply(cid, ai_commentary(analyze()))
                elif text.startswith("/scalpbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_scalp_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/ngbt"):
                    if sms["running"] or ngbt["running"] or obk["running"] or nyema["running"] or oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /ngbt.")
                    else:
                        ngbt["running"] = True
                        threading.Thread(target=run_ngbt, args=(cid,), daemon=True).start()
                elif text.startswith("/obbt"):
                    if sms["running"] or ngbt["running"] or obk["running"] or nyema["running"] or oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /obbt.")
                    else:
                        obk["running"] = True
                        threading.Thread(target=run_obbt, args=(cid,), daemon=True).start()
                elif text.startswith("/nyema"):
                    if sms["running"] or ngbt["running"] or obk["running"] or nyema["running"] or oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /nyema.")
                    else:
                        nyema["running"] = True
                        threading.Thread(target=run_nyema, args=(cid,), daemon=True).start()
                elif text.startswith("/orbold"):
                    if oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /orbold.")
                    else:
                        oldbt["running"] = True
                        threading.Thread(target=run_old_bt, args=(cid, False), daemon=True).start()
                elif text.startswith("/oldbt"):
                    if oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        oldbt["running"] = True
                        threading.Thread(target=run_old_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/strongold"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_strong_old, args=(cid,), daemon=True).start()
                elif text.startswith("/revgbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        days_ = max(60, min(700, num_arg(text, 365)))
                        threading.Thread(target=run_revg_bt, args=(cid, days_), daemon=True).start()
                elif text.startswith("/revg_on"):
                    revg["on"] = True
                    reply(cid, f"🛡️ الحماية بعد الخسارة شغالة: بعد وقف توصية قوية ما في نفس الاتجاه {REVG_H:g} ساعات، "
                               "وبعد خسارتين ورا بعض بنفس الاتجاه ما في نفس الاتجاه 24 ساعة.")
                elif text.startswith("/revg_off"):
                    revg["on"] = False
                    reply(cid, "🛡️ الحماية بعد الخسارة متوقفة (متل قبل).")
                elif text.startswith("/trail_on"):
                    trail["on"] = True
                    reply(cid, f"📈 الوقف المتحرك مفعّل: بعد الهدف 1 الوقف بيلحق السعر على بعد {TRAIL_K:g}R "
                               "وبيحمي جزء من الربح. البوت بيبعتلك كل ما لازم تقدّم الوقف.")
                elif text.startswith("/trail_off"):
                    trail["on"] = False
                    reply(cid, "⚪ الوقف المتحرك متوقف: بعد الهدف 1 الوقف بيضل عند الدخول (متل قبل).")
                elif text.startswith("/week"):
                    reply(cid, week_text())
                elif text.startswith("/restore"):
                    old = (msg.get("reply_to_message") or {}).get("text") or ""
                    db = journal_parse(old) if old.startswith(JTAG.strip()[:12]) else None
                    if db is None:
                        reply(cid, "↩️ اعمل رد (Reply) على رسالة السجل القديمة 📒 واكتب /restore")
                    else:
                        journal_load()
                        db["scalp_open"] = journal["db"].get("scalp_open") or db.get("scalp_open")
                        db["btc"] = journal["db"].get("btc") or db.get("btc")
                        journal["db"], journal["loaded"], journal["fresh"] = db, True, False
                        journal_save()
                        reply(cid, "✅ رجّعت السجل القديم.\n\n" + stats_text())
                elif text.startswith("/stats_reset"):
                    journal_load()
                    journal["db"] = {"k": {k: zk() for k in KINDS}, "last": [],
                                     "scalp_open": journal["db"].get("scalp_open"),
                                     "wk_sent": journal["db"].get("wk_sent"),
                                     "dtl": journal["db"].get("dtl"),
                                     "btc": {"on": btc["on"], "open": (journal["db"].get("btc") or {}).get("open")}}
                    journal["fresh"] = False
                    week_base()
                    journal_save()
                    reply(cid, "🧹 تم تصفير السجل.")
                elif text.startswith("/stats"):
                    reply(cid, stats_text())
                elif text.startswith("/kz_on"):
                    kz_alert["on"] = True
                    reply(cid, "⏰ تنبيه بداية الكيل زون (لندن + نيويورك) مفعّل.")
                elif text.startswith("/kz_off"):
                    kz_alert["on"] = False
                    reply(cid, "⏸️ تنبيه الكيل زون متوقف.")
                elif text.startswith("/cyc_on"):
                    cyc_alert["on"] = True
                    reply(cid, "🔁 تنبيه بداية الدورات الزمنية مفعّل (يومي + H4 + H1).")
                elif text.startswith("/cyc_off"):
                    cyc_alert["on"] = False
                    reply(cid, "⏸️ تنبيه الدورات الزمنية متوقف.")
                elif text.startswith("/range_on"):
                    rng_mode["on"] = True
                    reply(cid, "🔄 وضع تداول النطاق مفعّل (بيشتغل بس لما H4 محايد).")
                elif text.startswith("/range_off"):
                    rng_mode["on"] = False
                    reply(cid, "⏸️ وضع تداول النطاق متوقف.")
                elif text.startswith("/loose_on"):
                    loose["on"] = True
                    reply(cid, "🟡 التوصيات الخفيفة مفعّلة فوق الأصلية: لما الشروط الأصلية ما تكتمل، "
                               "البوت بيجرب شروط أخف وبيبعتها مكتوب عليها 'خفيفة 🟡'. الأصلية ما تغيرت.")
                elif text.startswith("/loose_off"):
                    loose["on"] = False
                    reply(cid, "🔒 التوصيات الخفيفة متوقفة، بس الأصلية شغالة.")
                elif text.startswith("/trend_on"):
                    trend_mode["on"] = True
                    reply(cid, "📈 صفقات مع الترند مفعّلة.")
                elif text.startswith("/trend_off"):
                    trend_mode["on"] = False
                    reply(cid, "⏸️ صفقات مع الترند متوقفة.")
                elif text.startswith("/brt_on"):
                    brt_mode["on"] = True
                    reply(cid, "🔁 صفقات الاختراق وإعادة الاختبار مفعّلة.")
                elif text.startswith("/brt_off"):
                    brt_mode["on"] = False
                    reply(cid, "⏸️ صفقات الاختراق وإعادة الاختبار متوقفة.")
                elif text.startswith("/bosf_on"):
                    bosf["on"] = True
                    reply(cid, "🧱 فلتر الكسر الضعيف شغال: ما في توصيات قوية/سريعة إذا القاع (للشراء) أو القمة (للبيع) "
                               "غير محمية، يعني كسر الهيكل صار بدون سحب سيولة.")
                elif text.startswith("/bosf_off"):
                    bosf["on"] = False
                    reply(cid, "🧱 فلتر الكسر الضعيف متوقف: جودة الهيكل بتظهر بالرسالة كمعلومة بس.")
                elif text.startswith("/bos"):
                    analyze()
                    L_ = []
                    for d_, nm_ in ((1, "شراء"), (-1, "بيع")):
                        L_.append(f"{'🟢' if d_ == 1 else '🔴'} {nm_}: " + bos_text(bos_quality(snap["h1"], d_), d_)[3:])
                    reply(cid, "🧱 جودة كسر الهيكل على H1\n" + "\n".join(L_) +
                          f"\n\nاتجاه H4 الحالي: {nm(snap['t_hi'][1])}\n"
                          f"فلتر الكسر الضعيف: {'شغال 🔒' if bosf['on'] else 'متوقف (معلومة بس)'} (/bosf_on /bosf_off)")
                elif text.startswith("/timef_on"):
                    timef["on"] = True
                    reply(cid, "🔒 فلتر الوقت الميت شغال: ما في توصيات قوية/سريعة وقت استراحة غدا نيويورك، "
                               "وقبل الإغلاق، وجلسة آسيا. (للتجربة شوف قسم ⏰ بنتيجة /backtest)")
                elif text.startswith("/timef_off"):
                    timef["on"] = False
                    reply(cid, "🔓 فلتر الوقت الميت متوقف: التوقيت بيأثر بالسكور بس.")
                elif text.startswith("/time"):
                    analyze()
                    reply(cid, time_text(snap["d1"], snap["h4"], snap["h1"]))
                elif text.startswith("/ict_on"):
                    ict_mode["on"] = True
                    reply(cid, "🎯 صفقات ICT مفعّلة: بوقت الـKill Zone (لندن 08-11 ونيويورك 13-17 بتوقيت ألمانيا تقريباً) "
                               "البوت بيستنى سحب سيولة ← كسر هيكل ← رجوع للـFVG، مع اتجاه D1/H4.")
                elif text.startswith("/ict_off"):
                    ict_mode["on"] = False
                    reply(cid, "⏸️ صفقات ICT متوقفة.")
                elif text.startswith("/ict"):
                    rr = analyze()
                    reply(cid, ict_text(snap["m15"], rr["price"], snap.get("t_hi", [])))
                elif text.startswith("/strong_on"):
                    strong_mode["on"] = True
                    reply(cid, "🚨 التوصيات القوية مفعّلة لحد ما يعيد البوت التشغيل. ⚠️ خسرت على 2020-2024 (/strongold)، ديمو بس.")
                elif text.startswith("/strong_off"):
                    strong_mode["on"] = False
                    reply(cid, "⏸️ التوصيات القوية 🚨 متوقفة.")
                elif text.startswith("/fast_on"):
                    fast_mode["on"] = True
                    reply(cid, "⚡ التوصيات السريعة مفعّلة (بالشروط الجديدة الأشد: ADX≥20 + متوسطات H1 "
                               "معنا + 3 عناصر تأكيد على الأقل).")
                elif text.startswith("/fast_off"):
                    fast_mode["on"] = False
                    reply(cid, "⏸️ التوصيات السريعة ⚡ متوقفة.")
                elif text.startswith("/scalp_on"):
                    scalp["on"] = True
                    reply(cid, "⚡ وضع السكالب مفعّل.")
                elif text.startswith("/scalp_off"):
                    scalp["on"] = False
                    reply(cid, "⏸️ السكالب متوقف (ICT والاختراق والنطاق لسا شغالين).")
                elif text.startswith("/validate"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_validate, args=(cid,), daemon=True).start()
                elif text.startswith("/optimize"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        days = num_arg(text, 365)
                        bt["running"] = True
                        threading.Thread(target=run_optimize, args=(cid, min(max(days, 120), 700)),
                                         daemon=True).start()
                elif text.startswith("/backtest"):
                    if bt["running"]:
                        reply(cid, "الاختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        days = num_arg(text, 180)
                        bt["running"] = True
                        threading.Thread(target=run_backtest, args=(cid, min(max(days, 30), 600)),
                                         daemon=True).start()
                elif text.startswith("/springbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_spring_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/amdbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_amd_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/orbbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_orb_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/sweepbt"):
                    if bt["running"]:
                        reply(cid, "اختبار شغال حالياً، انتظر النتيجة.")
                    else:
                        bt["running"] = True
                        threading.Thread(target=run_swp_bt, args=(cid,), daemon=True).start()
                elif text.startswith("/swp_on"):
                    swp.update(on=True)
                    reply(cid, "💧 إشارات سحب السيولة مفعّلة: سحب قمة/قاع امبارح أو آسيا أو قمم/قيعان متساوية "
                               "← كسر هيكل على M15 ← دخول" + (" (مش ضد الترند)." if swp["trend_only"] else "."))
                elif text.startswith("/swp_off"):
                    swp["on"] = False
                    reply(cid, "⏸️ إشارات سحب السيولة متوقفة.")
                elif text.startswith("/orb_on"):
                    orb.update(fail=True)                  # الاختراق العادي مطفي (خسران بالباك تست)
                    reply(cid, "🔁 إشارات ORB مفعّلة (لندن + نيويورك): اختراق فاشل لنطاق أول نص ساعة"
                               + (" مع الترند بس." if orb["fail_trend"] else "."))
                elif text.startswith("/orb_off"):
                    orb.update(brk=False, fail=False)
                    reply(cid, "⏸️ إشارات ORB متوقفة.")
                elif text.startswith("/amd_on"):
                    amd.update(on=True)
                    reply(cid, "🗽 إشارات افتتاح نيويورك مفعّلة: تلاعب بأول نص ساعة ثم رجوع عكس الافتتاح ← دخول، خروج "
                               + to_local_hm(AMD_EXIT) + " ألمانيا" + (" (مع الترند بس)." if amd["trend_only"] else "."))
                elif text.startswith("/amd_off"):
                    amd["on"] = False
                    reply(cid, "⏸️ إشارات افتتاح نيويورك متوقفة.")
                elif text.startswith("/spr_on"):
                    spring.update(on=True)
                    reply(cid, "🟢 Spring/Upthrust مفعّل: إشارة لما شمعة 15 دقيقة تكسر S3/R3 وتسكّر راجعة"
                               + (" (مع الترند بس)." if spring["trend_only"] else "."))
                elif text.startswith("/spr_off"):
                    spring["on"] = False
                    reply(cid, "⏸️ Spring/Upthrust متوقف.")
                elif text.startswith("/cam_on"):
                    cam["on"] = True
                    reply(cid, "📐 تنبيهات كامارلا مفعّلة: المستويات بتوصلك مع بداية كل يوم (منتصف الليل بتوقيت ألمانيا تقريباً)، "
                               "وتنبيه لما السعر يوصل R3/S3 أو يخترق R4/S4.")
                elif text.startswith("/cam_off"):
                    cam["on"] = False
                    reply(cid, "⏸️ تنبيهات كامارلا متوقفة (الأمر /cam لسا شغال).")
                elif text.startswith("/bias") or text.strip() in BIAS_WORDS:
                    reply(cid, "⏳ عم احسب الانحياز...")
                    reply(cid, bias_text())
                elif text.startswith("/smcbt"):
                    if sms["running"] or ngbt["running"] or obk["running"] or nyema["running"] or oldbt["running"] or trold["running"] or bt["running"] or g15o["running"]:
                        reply(cid, "في اختبار شغال حالياً، انتظر النتيجة وبعدها ابعت /smcbt.")
                    else:
                        sms["running"] = True
                        threading.Thread(target=run_smcbt, args=(cid,), daemon=True).start()
                elif text.startswith(("/smcs", "/smc_on", "/smc_off")):
                    try:
                        reply(cid, sms_cmd(text, str(cid) == str(CHAT)))
                    except Exception as e:
                        reply(cid, f"🧩 خطأ: {str(e)[:150]}")
                elif text.startswith("/smc") or text.strip() in SMC_WORDS:
                    reply(cid, "⏳ عم ارسم خريطة SMC...")
                    smc_send(cid)
                elif text.startswith("/sr") or text.strip() in ("دعم", "مقاومة", "سيولة", "الدعم", "المقاومة", "السيولة"):
                    rr = analyze()
                    reply(cid, sr_text(snap["h1"], rr["price"]))
                elif text.startswith("/cam"):
                    rr = analyze()
                    lv = camarilla(snap.get("h1"))
                    reply(cid, cam_text(lv, rr["price"], rr.get("t_d1")) if lv
                          else "ما في بيانات كافية لحساب كامارلا.")
                elif text.startswith("/levels"):
                    rr = analyze()
                    lv = daily_levels(get("1d", "2y", 3600))
                    if not lv:
                        reply(cid, "ما في بيانات كافية للشمعة اليومية.")
                    else:
                        p = rr["price"]
                        where = "فوق 50% (منطقة غلاء ← الأفضلية للبيع)" if p > lv["mid"] else "تحت 50% (منطقة خصم ← الأفضلية للشراء)"
                        reply(cid, f"📊 مستويات شمعة امبارح\n🔺 القمة: {lv['high']:.2f}\n"
                                   f"⚖️ النص 50%: {lv['mid']:.2f}\n🔻 القاع: {lv['low']:.2f}\n\n"
                                   f"💰 السعر الآن: {p:.2f}\n{where}")
                elif text.startswith("/price"):
                    raw = get_raw("5m", "1d")
                    refresh_offset(float(raw["Close"].iloc[-1]))
                    p = float(shift(raw)["Close"].iloc[-1])
                    reply(cid, f"💰 الذهب الآن: {p:.2f}\n(المصدر: {used['sym']})")
                elif text.startswith("/calib"):
                    parts = text.split()
                    if len(parts) > 1 and parts[1] == "reset":
                        offset["manual"] = 0.0
                        reply(cid, "تم إلغاء المعايرة اليدوية")
                    else:
                        try:
                            target = float(parts[1])
                            raw = get_raw("5m", "1d")
                            last_raw = float(raw["Close"].iloc[-1])
                            refresh_offset(last_raw)
                            offset["manual"] = target - (last_raw + offset["auto"])
                            reply(cid, f"✅ تمت المعايرة على {target:.2f} (فرق {offset['manual']:+.2f})")
                        except Exception:
                            reply(cid, "اكتب السعر من منصتك هكذا: /calib 4193.50")
                elif text.startswith("/auto_on"):
                    auto["on"] = True
                    reply(cid, "✅ التوصيات التلقائية مفعّلة (فحص كل دقيقتين)")
                elif text.startswith("/auto_off"):
                    auto["on"] = False
                    reply(cid, "⏸️ التوصيات التلقائية متوقفة")
                elif text.startswith("/status"):
                    s = active["sig"]
                    t = (f"\nصفقة نشطة: {'شراء' if s['dir'] == 1 else 'بيع'} من {s['entry']:.2f}"
                         f" | SL {s['sl']:.2f} | TP {s['tp']:.2f}") if s else "\nلا صفقة نشطة"
                    reply(cid, f"التلقائي: {'شغال' if auto['on'] else 'متوقف'}\n"
                               f"السكالب: {'شغال ⚡' if scalp['on'] else 'متوقف'}\n"
                               f"البتكوين ₿: {'شغال' if btc['on'] else 'متوقف'}\n"
                               f"السريعة: {'شغالة ⚡ (شروط أشد)' if fast_mode['on'] else 'متوقفة'}\n"
                               f"ICT: {'شغال 🎯' if ict_mode['on'] else 'متوقف'}\n"
                               f"فلتر الوقت الميت: {'شغال 🔒' if timef['on'] else 'متوقف'}\n"
                               f"فلتر الكسر الضعيف: {'شغال 🧱' if bosf['on'] else 'متوقف'}\n"
                               f"الحماية بعد الخسارة: {'شغالة 🛡️' if revg['on'] else 'متوقفة'}\n"
                               f"الساعات: {'على مدار الساعة 🌍' if allday['on'] else 'لندن+نيويورك فقط'}\n"
                               f"الشروط: {'أصلية + خفيفة 🟡' if loose['on'] else 'أصلية بس 🔒'}\n"
                               f"بعد الهدف 1: {'وقف متحرك 📈' if trail['on'] else 'وقف ثابت عند الدخول ⚪'}\n"
                               f"كامارلا: {'شغالة 📐' if cam['on'] else 'متوقفة'}\n"
                               f"Spring/Upthrust: {('شغال 🌱' + (' (مع الترند بس)' if spring['trend_only'] else '')) if spring['on'] else 'متوقف'}\n"
                               f"افتتاح نيويورك: {('شغال 🗽' + (' (مع الترند بس)' if amd['trend_only'] else '')) if amd['on'] else 'متوقف'}\n"
                               f"سحب السيولة: {('شغال 💧' + (' (مش ضد الترند)' if swp['trend_only'] else '')) if swp['on'] else 'متوقف'}\n"
                               f"القوية: {'شغالة 🚨' if strong_mode['on'] else 'متوقفة'}\n"
                               f"التجريبية 🧪: {'شغالة (ديمو)' if (journal['db'].get('sra') or {}).get('on', sra['on']) else 'متوقفة'}\n"
                               f"تجريبية البتكوين 🧪₿: {'شغالة (ديمو)' if (journal['db'].get('srb') or {}).get('on', srb['on']) else 'متوقفة'}\n"
                               f"البتكوين الليلية 🌙₿: {'شغالة (ديمو)' if (journal['db'].get('nb') or {}).get('on', nb['on']) else 'متوقفة'}\n"
                               f"{sdiag_text()}\n"
                               f"المشتركين الإضافيين: {len(EXTRA)}\n"
                               f"ORB: اختراق {('شغال 🏁' + (' (مع الترند)' if orb['brk_trend'] else '')) if orb['brk'] else 'متوقف'}"
                               f" | فاشل {('شغال 🔁' + (' (مع الترند)' if orb['fail_trend'] else '')) if orb['fail'] else 'متوقف'}\n"
                               f"فلتر الأخبار: {'شغال 📰' if news['on'] else 'متوقف'}"
                               f"{(' ⚠️ ' + news['err']) if news['err'] else ''}"
                               f"{(' | معي ' + str(len(news['events'])) + ' خبر من قبل ' + str(int((time.time() - news['ok_t']) / 3600)) + ' ساعة ✅') if news['events'] else (' | ❌ ما في أخبار محمّلة' if news['on'] else '')}\n"
                               f"البيانات: {used['sym']}"
                               f"{(' ⚠️ ' + td_err['msg']) if TD_KEY and td_err['msg'] else ''}\n"
                               f"آخر فحص: {status['msg']} (قبل {int(time.time() - status.get('t', time.time()))} ثانية)"
                               f"{' ⚠️ الفحص التلقائي واقف!' if time.time() - status.get('t', time.time()) > 600 else ''}{t}")
                elif text.startswith("/start"):
                    reply(cid, "أهلاً! الأوامر:\n🧩 توصيات SMC ديمو (ذهب + بتكوين): /smcs النتائج، /smc_on /smc_off، /smcbt الاختبار\n🧪 توصيات تجريبية تلقائية (ديمو): /tw النتائج، /tw_on /tw_off، /acc 1000 حسابك التجريبي (لحساب اللوت)\n🧪₿ نفسها على البتكوين (ديمو): /twb النتائج، /twb_on /twb_off\n🌙₿ البتكوين الليلية (ديمو): /nb النتائج، /nb_on /nb_off\n📝 سجل صفقاتك (ديمو): /buy 3522 شراء مع وقف، /sell 3530 بيع مع وقف، /close إغلاق، /my النتائج\n/tawsiya تحليل كامل\n/d1 حالة الكسر اليومي 📈 (ذهب + بتكوين)\n/d1_on /d1_off تشغيل/إيقاف الكسر اليومي\n/d1bt اختبار الكسر اليومي\n/dtlog السجل الصامت للقمتين والقاعين 📓 (موقّف)\n/dtbt اختبار القمتين والقاعين مع الترند ⛰️ (ذهب)\n/flipbt اختبار الفليب (دعم ↔ مقاومة) على H1 وH4 🔃 (ذهب)\n/flipold فليب 4 ساعات على سنين أقدم 🕰️ (ذهب)\n/g15old عكس الشمعة الكبيرة ⏱ على فترات أقدم 🕰️ (ذهب)\n/ngbt اختبار الذهب بالليل 🌏 (شراء 01:00 ← بيع 08:00)\n/obbt اختبار الأوردر بلوك 🧱 وFVG جوا الأوردر بلوك 🧲 (ذهب + بتكوين)\n/nyema اختبار أول شمعة نيويورك + EMA12 🗽 (ذهب + بتكوين)\n/orbold ORB الفاشل 🔁 لحاله على فترات أقدم 🕰️\n/oldbt البتكوين ₿ وORB الفاشل 🔁 على سنين أقدم 🕰️\n/strongold التوصيات القوية 🚨 على سنين أقدم 🕰️ (ذهب)\n/dtold القمتين والقاعين على سنين أقدم 🕰️ (ذهب)\n/trendold اختبار مع الترند 📈 على فترات أقدم 🕰️ (ذهب)\n/m30bt اختبار شمعة النص ساعة 🕧 (ذهب + بتكوين)\n/g15bt اختبار صفقات ذهب قصيرة (15 دقيقة) ⏱🥇\n/g15 حالة عكس الشمعة الكبيرة ⏱\n/g15_on /g15_off تشغيل/إيقاف عكس الشمعة الكبيرة\n/btc حالة البتكوين ₿\n/btc_on /btc_off تشغيل/إيقاف توصيات البتكوين\n/btcbt اختبار البتكوين على سنة\n/btcsmcbt اختبار SMC للبتكوين (OB/FVG/سيولة/BOS) 🧩\n/btcsmc_on /btcsmc_off فلتر SMC للبتكوين\n/btcsmce_on /btcsmce_off دخول SMC للبتكوين\n/btcf حالة البتكوين السريع ⚡₿ (M15)\n/btcf_on /btcf_off تشغيل/إيقاف البتكوين السريع\n/btcfbt اختبار البتكوين السريع\n/btch حالة البتكوين على الساعة ⏱₿\n/btch_on /btch_off تشغيل/إيقاف البتكوين على الساعة\n/btchbt اختبار البتكوين على الساعة\n/btc30 حالة البتكوين على النص ساعة 🕧₿\n/btc30_on /btc30_off تشغيل/إيقاف البتكوين على النص ساعة\n/btcsr مستويات البتكوين 🧱₿\n/btca_on /btca_off تنبيهات مستويات البتكوين 🔔₿\n/price السعر\n/levels قمة ونص وقاع شمعة امبارح\n/time التحليل الزمني (دورات D1/H4/H1 + أوقات الحركة)\n/cyc_on /cyc_off تنبيه بداية كل دورة زمنية جديدة\n/kz_on /kz_off تنبيه بداية كيل زون لندن ونيويورك\n/timef_on /timef_off فلتر الوقت الميت\n/bos جودة كسر الهيكل (قاع محمي ولا لا)\n/bosf_on /bosf_off فلتر الكسر الضعيف\n/revgbt اختبار الحماية بعد الخسارة 🛡️\n/revg_on /revg_off الحماية بعد الخسارة\n/bias الانحياز: صاعد أو هابط أو محايد 🧭 (ذهب + بتكوين)\n/smc خريطة SMC كاملة: BOS, CHoCH, MSS, FVG, OB, BB, MB, CRT 🧩 (ذهب + بتكوين)\n/sr الدعوم والمقاومات وأماكن السيولة 🧱💧\n/cam مستويات كامارلا لليوم\n/cam_on /cam_off تنبيهات كامارلا\n/spr_on /spr_off إشارات Spring/Upthrust على S3/R3\n/springbt اختبار Spring/Upthrust\n/amd_on /amd_off إشارات افتتاح نيويورك 🗽 (تلاعب ← توسع)\n/amdbt اختبار نمط افتتاح نيويورك\n/orb_on /orb_off إشارات ORB لندن ونيويورك 🏁\n/orbbt اختبار ORB\n/swp_on /swp_off إشارات سحب السيولة 💧\n/sweepbt اختبار سحب السيولة\n/ai قراءة السوق بالذكاء الاصطناعي مع الأخبار\n/backtest 180 اختبار الاستراتيجية على التاريخ\n/calib 4193.5 معايرة السعر على منصتك\n/auto_on /auto_off\n/scalp_on /scalp_off\n/ict وضع السوق حسب ICT (سيولة + Kill Zone)\n/ict_on /ict_off صفقات ICT 🎯\n/strong_on /strong_off التوصيات القوية 🚨\n/fast_on /fast_off التوصيات السريعة ⚡\n/scalpbt مقارنة الشروط الحالية مع الأخف\n/loose_on /loose_off شروط أخف = صفقات أكتر\n/range_on /range_off تداول النطاق\n/news الأخبار القوية هذا الأسبوع\n/news_on /news_off فلتر الأخبار (مع تقرير بعد كل خبر)\n/trail_on /trail_off وقف متحرك بعد الهدف 1\n/week ملخص الأسبوع لحد هلأ (التقرير الكامل بيوصل كل أحد 20:00)\n/allday_on /allday_off توصيات على مدار الساعة\n/stats نتائج التوصيات\n/stats_reset تصفير السجل\n/status")
        except Exception as e:
            status["msg"] = f"cmd error: {e}"
            print(f"[commands] error: {e}", flush=True)
            time.sleep(5)


def keepalive():
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        print("[keepalive] RENDER_EXTERNAL_URL not set, skipping", flush=True)
        return
    while True:
        time.sleep(600)
        try:
            requests.get(url, timeout=20)
        except Exception as e:
            print(f"[keepalive] {e}", flush=True)


@app.route("/")
def home():
    return f"gold-bot running | {status['msg']}"


try:
    send(f"🔄 البوت اشتغل من جديد | السكالب: {'شغال ⚡' if scalp['on'] else 'متوقف'}"
         f" | البيانات: {'فورية (Twelve Data)' if TD_KEY else 'Yahoo (متأخرة ~10 دقائق)'}")
except Exception as e:
    print(f"[startup] {e}", flush=True)

scalp_restore()
active_restore()
revg_restore()
try:
    week_base()                                  # بداية عدّ الأسبوع (إذا ما في وحدة محفوظة)
except Exception as e:
    print(f"[week] {e}", flush=True)
threading.Thread(target=loop, daemon=True).start()
threading.Thread(target=btc_loop, daemon=True).start()
threading.Thread(target=gk_loop, daemon=True).start()
if DTL_ON:
    threading.Thread(target=dtl_loop, daemon=True).start()
threading.Thread(target=my_loop, daemon=True).start()
threading.Thread(target=commands, daemon=True).start()
threading.Thread(target=keepalive, daemon=True).start()
threading.Thread(target=holiday_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
