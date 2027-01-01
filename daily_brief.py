# -*- coding: utf-8 -*-
"""
市況メモ (旧「ざっくり朝ビュー」) — ダークなタイル型の市況ブリーフHTML

- 数値: yfinance
- チャート: yfinanceデータからmplfinanceでローソク足生成(25/75MA付き)
- 内部指標(日経VI/騰落レシオ/空売り比率): Playwrightでnikkei225jp.comから抽出
- finviz S&P500ヒートマップ: Playwrightでスクリーンショット
- 配信: Gmail (HTMLメール、画像インライン埋め込み)

環境変数:
  GMAIL_ADDRESS, GMAIL_APP_PASSWORD, MAIL_TO
  MOCK=1    ダミーデータ+合成チャートで整形確認(通信・送信なし)
  DRY_RUN=1 実データ取得、送信せずHTMLをファイル保存
"""

import os
import re
import smtplib
import ssl
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.header import Header
from pathlib import Path

JST = timezone(timedelta(hours=9))
NOW = datetime.now(JST)
WORKDIR = Path("./_out")
WORKDIR.mkdir(exist_ok=True)

# サイト名(タブ/ポータル表示)と、ページ見出し(日付+曜日+時刻入り)。
# 平日 朝8時・夕方16時 の2回更新。「朝/夕」の呼び分けは廃止し、時刻(08時/16時)で表す。
SITE_NAME = "市況メモ"
_WD = ["月", "火", "水", "木", "金", "土", "日"]
PAGE_TITLE = (f'{NOW.strftime("%Y/%m/%d")} ({_WD[NOW.weekday()]}) '
             f'{NOW.strftime("%H")}時の市況メモ')

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/126.0 Safari/537.36")}

# ============================================================
# 1. 数値系 (yfinance)
# ============================================================
TICKERS = [
    ("^DJI",   "NYダウ",        0, ""),
    ("^GSPC",  "S&P500",        1, ""),
    ("^IXIC",  "NASDAQ",        1, ""),
    ("^SOX",   "SOX指数",       1, ""),
    ("^VIX",   "VIX",           2, ""),
    # 金利は rates(fetch_us_rates / MOF) 側で 5日/25日平均つきで扱うため TICKERS から分離。
    ("JPY=X",  "ドル円",         2, ""),
    ("CL=F",   "WTI原油",       2, "$"),
    ("GC=F",   "金先物",         1, "$"),
    ("NIY=F",  "CME日経先物(円建て)", 0, ""),
    ("ES=F",   "S&P500先物",    1, ""),
    ("NQ=F",   "NASDAQ100先物", 1, ""),
]

# 政策金利: 無料の日次取得先が無いため定数で保持。決定会合で変わったら手で更新する。
# ページ上の「修正」ボタンでブラウザ内に上書き保存(localStorage)も可能(更新日は自動記録)。
# ここの値/日付は初期値(=そのブラウザで未修正のときに表示される既定値)。
POLICY_RATES = {
    "us_policy": dict(label="米 政策金利", val="4.50", asof="2025/12/19"),
    "jp_policy": dict(label="日 政策金利", val="0.50", asof="2025/12/19"),
}

# 自前ローソク足チャート(直近25営業日・5/25MA付き)。yfinanceデータから生成。
# 世界の株価ダッシュボード(スクショ)がブロックされたため、その代替。
# 形式: (yfinanceシンボル, 日本語タイトル, 英語タイトル, cid)
CHART_TARGETS = [
    ("^N225", "日経平均 (日足25日)",        "Nikkei 225",      "chart_n225"),
    ("^DJI",  "NYダウ (日足25日)",          "Dow Jones",       "chart_dji"),
    ("CL=F",  "WTI原油 (日足25日)",         "WTI Crude Oil",   "chart_wti"),
    ("GC=F",  "金先物 (日足25日)",          "Gold Futures",    "chart_gold"),
    ("^TNX",  "米10年債利回り (日足25日)",  "US 10Y Yield",    "chart_tnx"),
    # 政策金利そのものの日足は存在しないため、米短期金利(13週国債利回り)を目安として代用。
    ("^IRX",  "米短期金利=政策金利の目安 (日足25日)", "US 13W T-Bill Yield", "chart_irx"),
]


def fetch_prices():
    """返り値: (指標dict, 基準日文字列)"""
    import yfinance as yf
    out = {}
    asof = None
    symbols = [t[0] for t in TICKERS]
    data = yf.download(symbols, period="10d", interval="1d",
                       group_by="ticker", auto_adjust=False,
                       progress=False, threads=True)
    for sym, name, digits, unit in TICKERS:
        try:
            df = data[sym].dropna(subset=["Close"])
            closes = df["Close"]
            last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
            chg = last - prev
            out[name] = dict(last=last, chg=chg, pct=chg / prev * 100,
                             digits=digits, unit=unit)
            # 基準日は米国株指数のみで判定(為替・先物は当日足が立つため除外)
            if sym in ("^DJI", "^GSPC", "^IXIC"):
                d = df.index[-1]
                if asof is None or d > asof:
                    asof = d
        except Exception:
            out[name] = None
    return out, asof.strftime("%m/%d") if asof is not None else "?"


# ============================================================
# 2. チャート自前生成 (mplfinance)
# ============================================================
def _normalize_ohlc(df):
    """yfinanceのMultiIndex列や欠損に対応してOHLC DataFrameを返す"""
    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df = df.droplevel(1, axis=1) if df.columns.nlevels == 2 else df
    df = df[["Open", "High", "Low", "Close"]].dropna()
    return df


def _jp_candle_style():
    """日本式(上昇=赤 / 下落=青)・ダーク背景のローソク足スタイル。"""
    import mplfinance as mpf
    mc = mpf.make_marketcolors(up="#e05555", down="#4f8bff",
                               edge="inherit", wick="inherit", volume="in")
    return mpf.make_mpf_style(
        base_mpf_style="nightclouds", marketcolors=mc,
        gridstyle=":", facecolor="#171b22", figcolor="#171b22",
        edgecolor="#2a2f3a", gridcolor="#2a2f3a",
        rc={"axes.labelcolor": "#cdd3db", "xtick.color": "#9aa4b2",
            "ytick.color": "#9aa4b2", "axes.edgecolor": "#2a2f3a",
            "text.color": "#e9edf2", "axes.titlecolor": "#e9edf2",
            "figure.facecolor": "#171b22", "savefig.facecolor": "#171b22"})


def make_charts(errors):
    """CHART_TARGETSのローソク足PNGを生成。返り値: [(cid, タイトル, パス, None)]
    直近25営業日を表示し、5日/25日移動平均を重ねる(MAは十分な履歴から算出)。"""
    if not CHART_TARGETS:
        return []
    import yfinance as yf
    import matplotlib
    matplotlib.use("Agg")
    import mplfinance as mpf

    style = _jp_candle_style()
    results = []
    for sym, title_jp, title_en, cid in CHART_TARGETS:
        try:
            # 25日表示 + 25MAのため、余裕をもって約4ヶ月分を取得
            df = yf.download(sym, period="4mo", interval="1d",
                             auto_adjust=False, progress=False)
            df = _normalize_ohlc(df)
            if len(df) < 30:
                raise ValueError(f"データ不足 ({len(df)}本)")
            mav5 = df["Close"].rolling(5).mean()
            mav25 = df["Close"].rolling(25).mean()
            view = df.iloc[-25:]
            aps = [
                mpf.make_addplot(mav5.iloc[-25:], color="#5b9bff", width=1.0),
                mpf.make_addplot(mav25.iloc[-25:], color="#ffa552", width=1.0),
            ]
            path = WORKDIR / f"{cid}.png"
            mpf.plot(
                view, type="candle", style=style, addplot=aps,
                figsize=(8, 3.8), tight_layout=True,
                title=f"{title_en}  (5MA:blue / 25MA:orange)",
                datetime_format="%m/%d", xrotation=0,
                savefig=dict(fname=str(path), dpi=110),
            )
            results.append((cid, title_jp, path, None))
        except Exception as e:
            errors.append(f"チャート生成({title_jp}): {type(e).__name__}: {e}")
    return results


# ------------------------------------------------------------
# 日本10年国債利回り: yfinance非対応のため財務省(MOF)公式CSVから取得。
#   jgbcm_all.csv(全履歴・月次更新) + jgbcm.csv(当月分) をマージして最新25日を得る。
# ------------------------------------------------------------
_MOF_JGB_ALL = "https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv"
_MOF_JGB_NOW = "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv"
_ERA_BASE = {"R": 2018, "H": 1988, "S": 1925}  # 令和/平成/昭和 → 西暦オフセット


def _wareki_to_date(token):
    """'R8.7.31' → date(2026, 7, 31)"""
    import datetime as _dt
    base = _ERA_BASE.get(token[0])
    y, m, d = token[1:].split(".")
    return _dt.date(base + int(y), int(m), int(d))


def _parse_mof_jgb_multi(text, out1, out10):
    """MOF CSVをパースし {date:利回り} を out1(1年=列1)/out10(10年=列10) に格納。"""
    for line in text.splitlines():
        parts = line.split(",")
        if not parts or len(parts) <= 10:
            continue
        tok = parts[0].strip()
        if not tok or tok[0] not in _ERA_BASE or not tok[1:2].isdigit():
            continue
        try:
            d = _wareki_to_date(tok)
        except (ValueError, IndexError):
            continue
        for idx, out in ((1, out1), (10, out10)):
            try:
                out[d] = float(parts[idx])
            except (ValueError, IndexError):
                continue


def fetch_jgb_multi(errors):
    """財務省CSVから日本国債利回りの時系列を返す。
    返り値: {"jp1": Series or None, "jp10": Series or None}"""
    import requests
    import pandas as pd
    d1, d10 = {}, {}
    for url in (_MOF_JGB_ALL, _MOF_JGB_NOW):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            r.raise_for_status()
            _parse_mof_jgb_multi(r.content.decode("cp932", errors="ignore"), d1, d10)
        except Exception as e:
            errors.append(f"日本国債({url.split('/')[-1]}): {type(e).__name__}: {e}")

    def _series(d):
        if not d:
            return None
        s = pd.Series(d).sort_index()
        s.index = pd.to_datetime(s.index)
        return s
    return {"jp1": _series(d1), "jp10": _series(d10)}


def make_jgb_chart(errors, series=None):
    """日本10年国債利回りの折れ線チャート(直近25営業日・5/25MA・ダーク)。
    series を渡せば再取得せずそれを使う。返り値: [(cid,題,パス,None)]"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    import pandas as pd

    if os.environ.get("MOCK") == "1":
        import numpy as np
        idx = pd.bdate_range(end=NOW.date(), periods=50)
        rng = np.random.default_rng(3)
        s = pd.Series(2.70 + np.cumsum(rng.normal(0, 0.015, 50)), index=idx)
    else:
        s = series if series is not None else fetch_jgb_multi(errors).get("jp10")
        if s is None or len(s) < 5:
            errors.append("日本国債: 有効データが取得できずチャート省略")
            return []
    try:
        mav5 = s.rolling(5).mean()
        mav25 = s.rolling(25).mean()
        view = s.iloc[-25:]
        fig, ax = plt.subplots(figsize=(8, 3.8), facecolor="#171b22")
        ax.set_facecolor("#171b22")
        ax.plot(view.index, view.values, color="#e05555", lw=1.8, marker="o", ms=3)
        ax.plot(view.index, mav5.iloc[-25:].values, color="#5b9bff", lw=1.0)
        ax.plot(view.index, mav25.iloc[-25:].values, color="#ffa552", lw=1.0)
        ax.set_title("Japan 10Y JGB Yield  (5MA:blue / 25MA:orange)",
                     color="#e9edf2")
        ax.grid(True, ls=":", alpha=0.5, color="#2a2f3a")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
        ax.yaxis.set_label_position("right")
        ax.yaxis.tick_right()
        ax.set_ylabel("%", color="#cdd3db")
        ax.tick_params(colors="#9aa4b2")
        for sp in ax.spines.values():
            sp.set_color("#2a2f3a")
        fig.autofmt_xdate(rotation=0)
        fig.tight_layout()
        path = WORKDIR / "chart_jgb.png"
        fig.savefig(str(path), dpi=110, facecolor="#171b22")
        plt.close(fig)
        return [("chart_jgb", "日本10年国債利回り (日足25日)", path, None)]
    except Exception as e:
        errors.append(f"チャート生成(日本10年国債): {type(e).__name__}: {e}")
        return []


# ------------------------------------------------------------
# 金利(5日/25日平均つき): 米=yfinance / 日=MOF。build_rates でまとめる。
# ------------------------------------------------------------
def _series_stats(s, digits=3):
    """pandas.Series から {last,chg,pct,ma5,ma25,digits,unit} を作る。失敗時 None。"""
    s = s.dropna()
    if len(s) < 2:
        return None
    last, prev = float(s.iloc[-1]), float(s.iloc[-2])
    chg = last - prev
    ma5 = float(s.tail(5).mean()) if len(s) >= 5 else None
    ma25 = float(s.tail(25).mean()) if len(s) >= 25 else None
    return dict(last=last, chg=chg, pct=(chg / prev * 100 if prev else 0.0),
                ma5=ma5, ma25=ma25, digits=digits, unit="%")


def _fetch_fred_series(series_id, errors):
    """FRED の日次CSV(fredgraph.csv)を pandas.Series(直近60営業日)で返す。失敗時 None。
    FRED は GitHub Actions 等のcloud IPをブロックしないため、CIでも安定して取得できる。"""
    import io, csv
    import pandas as pd
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series_id
    try:
        import requests
        text = requests.get(url, headers={"User-Agent": "Mozilla/5.0"},
                            timeout=30).text
    except Exception as e:
        errors.append(f"FRED({series_id})取得: {type(e).__name__}: {e}")
        return None
    dates, vals = [], []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        d, v = row[0].strip(), row[1].strip()
        if v in ("", ".") or not d or d[0].isalpha():  # ヘッダ/欠損をスキップ
            continue
        try:
            vals.append(float(v))
            dates.append(d)
        except ValueError:
            continue
    if len(vals) < 2:
        errors.append(f"FRED({series_id}): データ不足")
        return None
    return pd.Series(vals[-60:], index=pd.to_datetime(dates[-60:]))


def _yf_close_series(sym, errors):
    """yfinance 単一銘柄の Close(pandas.Series)を返す。失敗時 None。"""
    try:
        import yfinance as yf
        df = yf.download(sym, period="3mo", interval="1d",
                         auto_adjust=False, progress=False)
        if df is None or df.empty:
            return None
        col = df["Close"]
        if hasattr(col, "columns"):  # 単一でもMultiIndexになる版への保険
            col = col.iloc[:, 0]
        return col
    except Exception as e:
        errors.append(f"米金利({sym}): {type(e).__name__}: {e}")
        return None


def fetch_us_rates(errors):
    """米10年・米2年の利回りを5日/25日平均つきで取得。
    2年はYahooに指数が無く先物(2YY=F)がCIで不安定なため FRED(DGS2)を主とし、
    10年は^TNXを主に、それぞれ逆系統をフォールバックにして二重化する。"""
    out = {"us10": None, "us2": None}
    scratch = []  # 中間の取得失敗は、最終的に値が埋まればユーザー向けには出さない

    # 米10年: ^TNX(Yahoo) 主 → FRED(DGS10) 従
    s = _yf_close_series("^TNX", scratch)
    if s is not None:
        out["us10"] = _series_stats(s, 3)
    if out["us10"] is None:
        fs = _fetch_fred_series("DGS10", scratch)
        if fs is not None:
            out["us10"] = _series_stats(fs, 3)
    if out["us10"] is None:
        errors.append("米10年: ^TNX/FRED(DGS10) いずれも取得不可")

    # 米2年: FRED(DGS2) 主 → 2YY=F(Yahoo) 従
    fs = _fetch_fred_series("DGS2", scratch)
    if fs is not None:
        out["us2"] = _series_stats(fs, 3)
    if out["us2"] is None:
        s = _yf_close_series("2YY=F", scratch)
        if s is not None:
            out["us2"] = _series_stats(s, 3)
    if out["us2"] is None:
        errors.append("米2年: FRED(DGS2)/Yahoo(2YY=F) いずれも取得不可")

    return out


def build_rates(errors, jgb):
    """金利セクション用: {us10,us2,jp10,jp1} 各 _series_stats(or None)。
    jgb は fetch_jgb_multi の戻り(MOCK時は None で可)。"""
    us = fetch_us_rates(errors)
    rates = {"us10": us.get("us10"), "us2": us.get("us2"),
             "jp10": None, "jp1": None}
    for key in ("jp10", "jp1"):
        s = (jgb or {}).get(key)
        if s is not None:
            try:
                rates[key] = _series_stats(s, 3)
            except Exception as e:
                errors.append(f"日本金利({key}): {type(e).__name__}: {e}")
    return rates


# ============================================================
# 3. Playwright: サイトスクショ + 表のDOM再構築 + 内部指標抽出
# ============================================================
# 取得対象の設定。増減したい場合はここを編集する。
#   mode="table":  スクショではなく表データをDOMから読み、自前のHTML表として描画
#                  (追従メニューバーの写り込み問題を原理的に回避)
#   selectors:     スクショ時のセレクタ候補。"largest-table"=最大のtable、
#                  "panel:ラベル"=ラベルを含む最小パネル、
#                  "panel2:A|B"=AとB両方を含む最小コンテナ、None=ビューポート
#   extract=(指標キー, 表ヘッダーのキーワード): ページの表から数値も取得
# 「世界の株価ダッシュボード」(sekai-kabuka スクショ)はアクセス制限で取得不可のため撤去。
# 代わりに主要銘柄のローソク足チャート(CHART_TARGETS)を掲載する。
SHOT_TARGETS = [
    dict(url="https://nikkei225jp.com/data/sinyou.php",
         cid="sinyou", title="信用評価損益率・信用残",
         mode="table", max_rows=15,
         alt_url="https://stock-marketdata.com/shinyozandaka.html",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000),
    dict(url="https://nikkei225jp.com/data/karauri.php",
         cid="karauri", title="空売り比率 90営業日",
         mode="table", max_rows=15,
         alt_url="https://stock-marketdata.com/karauri.html",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000,
         extract=("short_ratio", ["合計", "空売り比率"])),
    dict(url="https://nikkei225jp.com/data/touraku.php",
         cid="touraku_table", title="騰落レシオ 90営業日",
         mode="table", max_rows=15,
         alt_url="https://nikkeiyosoku.com/up_down_ratio/",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000,
         extract=("touraku", ["25"])),
    # 価格帯別 外資系バイアス: 先物手口ページ→オプション手口ページの順で探す
    dict(url="https://nikkei225jp.com/data/futures.php",
         cid="bias_fut", title="価格帯別 外資系バイアス(週次)",
         selectors=["panel:価格帯別"], viewport=(1280, 1600), wait_ms=12000,
         fallback_viewport=False),
    dict(url="https://nikkei225jp.com/data/option.php",
         cid="bias_opt", title="価格帯別 外資系バイアス(週次)",
         selectors=["panel:価格帯別"], viewport=(1280, 1600), wait_ms=12000,
         fallback_viewport=False, skip_if=["bias_fut"]),
    # finviz S&P500ヒートマップは廃止(レイアウト刷新で削除)。
]

# 表に日付らしき文字列(例 2026/07/15, 2026-07-15)が現れるまで待つ
_DATE_READY_JS = "() => /20\\d\\d[\\/\\-]\\d{1,2}[\\/\\-]\\d{1,2}/.test(document.body.innerText)"

_LARGEST_TABLE_JS = """() => {
    let best = null, area = 0;
    document.querySelectorAll('table').forEach(t => {
        const r = t.getBoundingClientRect();
        const a = r.width * r.height;
        if (a > area && r.width > 300) { area = a; best = t; }
    });
    return best;
}"""

_PANEL_JS = """(label) => {
    let best = null, area = Infinity;
    document.querySelectorAll('div, table, section').forEach(el => {
        if (!el.innerText || !el.innerText.includes(label)) return;
        const r = el.getBoundingClientRect();
        const a = r.width * r.height;
        if (r.width >= 400 && r.height >= 250 && a < area) { area = a; best = el; }
    });
    return best;
}"""

_PANEL2_JS = """(labels) => {
    const [a, b] = labels.split('|');
    let best = null, area = Infinity;
    document.querySelectorAll('div, table, section, main').forEach(el => {
        const t = el.innerText || '';
        if (!t.includes(a) || !t.includes(b)) return;
        const r = el.getBoundingClientRect();
        const ar = r.width * r.height;
        if (r.width >= 600 && r.height >= 400 && ar < area) { area = ar; best = el; }
    });
    return best;
}"""

_HIDE_STICKY_JS = """() => {
    document.querySelectorAll('*').forEach(el => {
        const s = getComputedStyle(el);
        if (s.position === 'fixed' || s.position === 'sticky') {
            el.style.setProperty('display', 'none', 'important');
        }
    });
}"""

_KILL_OVERLAYS_JS = """(el) => {
    const r = el.getBoundingClientRect();
    document.querySelectorAll('body *').forEach(o => {
        if (o === el || el.contains(o) || o.contains(el)) return;
        const s = getComputedStyle(o);
        const or = o.getBoundingClientRect();
        if (or.width === 0 || or.height === 0) return;
        const overlaps = or.bottom > r.top && or.top < r.top + 120 &&
                         or.right > r.left && or.left < r.right;
        if (!overlaps) return;
        const z = parseInt(s.zIndex) || 0;
        if (s.position === 'fixed' || s.position === 'sticky' ||
            (s.position === 'absolute' && z >= 5) || z >= 100) {
            o.remove();
        }
    });
}"""

# 表のヘッダー行からキーワード列を特定し、最初のデータ行の値を返す
_TABLE_VALUE_JS = """(keyword) => {
    for (const table of document.querySelectorAll('table')) {
        const rows = [...table.querySelectorAll('tr')];
        if (rows.length < 2) continue;
        for (let h = 0; h < Math.min(3, rows.length - 1); h++) {
            const headers = [...rows[h].querySelectorAll('th,td')].map(c => c.innerText);
            const idx = headers.findIndex(x => x.includes(keyword));
            if (idx < 0) continue;
            for (let r = h + 1; r < Math.min(rows.length, h + 4); r++) {
                const cells = [...rows[r].querySelectorAll('th,td')].map(c => c.innerText.trim());
                if (cells.length > idx) {
                    const v = parseFloat(cells[idx].replace(/,/g, ''));
                    if (!isNaN(v)) return v;
                }
            }
        }
    }
    return null;
}"""

# ページ内最大の表から先頭maxRows行のセルテキストを2次元配列で取得
_TABLE_DATA_JS = """(maxRows) => {
    let best = null, area = 0;
    document.querySelectorAll('table').forEach(t => {
        const r = t.getBoundingClientRect();
        const a = r.width * r.height;
        if (a > area && r.width > 300) { area = a; best = t; }
    });
    if (!best) return null;
    const rows = [...best.querySelectorAll('tr')].slice(0, maxRows);
    return rows.map(tr =>
        [...tr.querySelectorAll('th,td')].map(c => c.innerText.trim()));
}"""


def _shoot(page, path, selectors, fallback_viewport=True):
    """セレクタ候補を順に試して要素スクショ。全滅時はfallback_viewportに従う"""
    for sel in selectors:
        try:
            if sel is None:
                page.screenshot(path=str(path))
                return True
            if sel == "largest-table":
                el = page.evaluate_handle(_LARGEST_TABLE_JS).as_element()
            elif sel.startswith("panel2:"):
                el = page.evaluate_handle(_PANEL2_JS, sel[7:]).as_element()
            elif sel.startswith("panel:"):
                el = page.evaluate_handle(_PANEL_JS, sel[6:]).as_element()
            else:
                el = page.query_selector(sel)
            if el:
                el.scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                try:
                    page.evaluate(_KILL_OVERLAYS_JS, el)
                    page.wait_for_timeout(200)
                except Exception:
                    pass
                el.screenshot(path=str(path))
                return True
        except Exception:
            continue
    if fallback_viewport:
        page.screenshot(path=str(path))
        return True
    return False


def _extract_indicator(text, labels, lo=None, hi=None):
    """ページテキストからラベル近傍の数値を拾う(妥当性レンジ付き)"""
    for label in labels:
        for m in re.finditer(re.escape(label) +
                             r"[^0-9\-]{0,60}?(-?\d{1,3}(?:,\d{3})*(?:\.\d+)?)", text):
            try:
                v = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if (lo is None or v >= lo) and (hi is None or v <= hi):
                return v
    return None


def _short_date(cell):
    """先頭列の日付 'YYYY-MM-DD'/'YYYY/MM/DD' を 'MM/DD' に短縮(年はヘッダに表示)。
    10列表でも全列を横スクロール無しで収めるため。日付以外はそのまま返す。"""
    m = re.match(r"\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})", cell or "")
    if m:
        return f"{int(m.group(2)):02d}/{int(m.group(3)):02d}"
    return cell


def _num(cell):
    """表セル文字列から数値を取り出す(カンマ/%/+を除去)。不可なら None。"""
    try:
        return float(cell.replace(",", "").replace("%", "").replace("+", ""))
    except (ValueError, AttributeError):
        return None


def _heat_fixed(v, center=100.0, half=60.0, maxa=0.55):
    """騰落レシオ用: 100中心の発散ヒートマップ(高い=赤/低い=青)。ダーク背景向け。"""
    d = v - center
    a = min(abs(d) / half, 1.0) * maxa
    if a < 0.02:
        return ""
    r, g, b = (229, 80, 80) if d >= 0 else (80, 130, 235)
    return f"background:rgba({r},{g},{b},{a:.2f})"


def _heat_rel(v, lo, hi, maxa=0.5):
    """列内の相対ヒートマップ(大きい=赤/小さい=青)。ダーク背景向け。"""
    if hi <= lo:
        return ""
    d = (v - lo) / (hi - lo) - 0.5
    a = abs(d) * 2 * maxa
    if a < 0.04:
        return ""
    r, g, b = (229, 80, 80) if d >= 0 else (80, 130, 235)
    return f"background:rgba({r},{g},{b},{a:.2f})"


def _render_table(rows):
    """DOM取得の表データを、全列そのまま・横スクロール無し(CSSの table.data)で描画。
    数字の大小が効く列はマス目の濃淡(ヒートマップ)を付ける:
      - ヘッダに「騰落レシオ」を含む列 → 100中心(高=赤/低=青)
      - 「空売り」かつ「合計」を含む列、「評価損益」を含む列 → 列内相対(大=赤/小=青)
    符号つきセルは 日本式(+ =赤 / - =青)で着色。"""
    if not rows:
        return ""
    header = rows[0]
    modes = {}   # 列index -> "touraku" | "rel"
    for i, h in enumerate(header):
        t = (h or "").replace("\n", "")
        if "騰落レシオ" in t:
            modes[i] = "touraku"
        elif ("空売り" in t and "合計" in t) or "評価損益" in t:
            modes[i] = "rel"
    # 相対ヒートマップ列の min/max をデータ行から収集
    relrange = {}
    for i, m in modes.items():
        if m != "rel":
            continue
        vals = [_num(r[i]) for r in rows[1:] if i < len(r)]
        vals = [x for x in vals if x is not None]
        if vals:
            relrange[i] = (min(vals), max(vals))

    html = ['<table class="data">']
    for ri, row in enumerate(rows):
        is_header = ri == 0 or (row and not re.search(r"\d", "".join(row)))
        html.append("<tr>")
        for ci, cell in enumerate(row):
            if is_header:
                html.append(f"<th>{cell}</th>")
                continue
            style = cls = ""
            v = _num(cell)
            if ci in modes and v is not None:
                style = (_heat_fixed(v) if modes[ci] == "touraku"
                         else _heat_rel(v, *relrange[ci]) if ci in relrange else "")
            elif cell.startswith("+"):
                cls = "up"
            elif cell.startswith("-") and v is not None:
                cls = "down"
            sattr = f' style="{style}"' if style else ""
            cattr = f' class="{cls}"' if cls else ""
            text = _short_date(cell) if ci == 0 else cell
            html.append(f"<td{cattr}{sattr}>{text}</td>")
        html.append("</tr>")
    html.append("</table>")
    return "".join(html)


def fetch_table_requests(url, max_rows=15):
    """代替サイトからrequestsで最大の表を取得して行データを返す(失敗時None)"""
    import requests
    from bs4 import BeautifulSoup
    r = requests.get(url, headers=UA, timeout=25)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    best, best_score = None, 0
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if len(trs) < 3:
            continue
        cols = max(len(tr.find_all(["th", "td"])) for tr in trs)
        score = len(trs) * cols
        if score > best_score:
            best, best_score = table, score
    if best is None:
        return None
    rows = []
    for tr in best.find_all("tr")[:max_rows]:
        rows.append([c.get_text(strip=True) for c in tr.find_all(["th", "td"])])
    return rows if len(rows) >= 3 else None


def _value_from_rows(rows, keywords, lo, hi):
    """行データのヘッダーからキーワード列を特定し、最初のデータ行の値を返す"""
    for kw in keywords:
        for h in range(min(3, len(rows) - 1)):
            idx = next((i for i, c in enumerate(rows[h]) if kw in c), -1)
            if idx < 0:
                continue
            for r in range(h + 1, min(len(rows), h + 4)):
                if len(rows[r]) > idx:
                    try:
                        v = float(rows[r][idx].replace(",", "").replace("%", ""))
                    except ValueError:
                        continue
                    if lo <= v <= hi:
                        return v
    return None


# 各指標の妥当性レンジ(誤爆防止)
IND_RANGE = {"nikkei_vi": (10, 90), "touraku": (40, 200), "short_ratio": (15, 70)}


def fetch_indicators_requests(errors):
    """requestsで取れる内部指標を先行取得(残りはPlaywright側で補完)"""
    import requests
    out = {"nikkei_vi": None, "touraku": None, "short_ratio": None}

    # 日経VI 第一ソース: 日経公式の日次CSV(前営業日終値)
    try:
        r = requests.get(
            "https://indexes.nikkei.co.jp/nkave/historical/"
            "nikkei_stock_average_vi_daily_jp.csv",
            headers=UA, timeout=25)
        r.raise_for_status()
        lo, hi = IND_RANGE["nikkei_vi"]
        lines = [l for l in r.text.splitlines() if l.strip()]
        for line in reversed(lines[-5:]):
            for f in reversed(line.split(",")):
                try:
                    v = float(f.strip().strip('"'))
                except ValueError:
                    continue
                if lo <= v <= hi:
                    out["nikkei_vi"] = v
                    break
            if out["nikkei_vi"] is not None:
                break
    except Exception as e:
        errors.append(f"日経VI(公式CSV): {type(e).__name__}: {e}")

    # 第二ソース: 日経公式プロフィールページ(リアルタイム値)
    if out["nikkei_vi"] is None:
        try:
            r = requests.get(
                "https://indexes.nikkei.co.jp/nkave/index/profile?idx=nk225vi",
                headers=UA, timeout=25)
            r.raise_for_status()
            lo, hi = IND_RANGE["nikkei_vi"]
            m = re.search(r"ボラティリティー・インデックス", r.text)
            seg = r.text[m.end():m.end() + 2000] if m else r.text
            for mm in re.finditer(r"([\d,]+\.\d+)", seg):
                v = float(mm.group(1).replace(",", ""))
                if lo <= v <= hi:
                    out["nikkei_vi"] = v
                    break
        except Exception as e:
            errors.append(f"日経VI(公式ページ): {type(e).__name__}: {e}")
    return out


def playwright_capture(errors, indicators=None):
    """返り値: (indicators dict, media list)
    media: dict(kind="img", cid, title, path, url)
        or dict(kind="table", cid, title, html, url)"""
    if indicators is None:
        indicators = {"nikkei_vi": None, "touraku": None, "short_ratio": None}
    media = []
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        errors.append("Playwright未インストール")
        return indicators, media

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0 Safari/537.36"),
            locale="ja-JP",
        )

        done = set()
        for t in SHOT_TARGETS:
            if any(c in done for c in t.get("skip_if", [])):
                continue
            try:
                page = ctx.new_page()
                page.set_viewport_size(
                    {"width": t["viewport"][0], "height": t["viewport"][1]})
                page.goto(t["url"], timeout=45000, wait_until="domcontentloaded")
                if "/data/" in t["url"]:
                    try:
                        page.wait_for_function(_DATE_READY_JS, timeout=20000)
                    except Exception:
                        pass
                page.wait_for_timeout(t["wait_ms"])
                try:
                    page.evaluate(_HIDE_STICKY_JS)
                    page.wait_for_timeout(300)
                except Exception:
                    pass

                captured = False
                # 表モード: DOMから表データを読んで自前描画(だめなら1回リロードして再試行)
                if t.get("mode") == "table":
                    for attempt in range(2):
                        try:
                            data = page.evaluate(_TABLE_DATA_JS, t.get("max_rows", 15))
                            n_tables = page.evaluate(
                                "() => document.querySelectorAll('table').length")
                            print(f"[debug] {t['cid']} attempt{attempt}: "
                                  f"tables={n_tables}, rows={len(data) if data else 0}")
                            if data and len(data) >= 3 and max(len(r) for r in data) >= 3:
                                media.append(dict(kind="table", cid=t["cid"],
                                                  title=t["title"],
                                                  html=_render_table(data),
                                                  url=t["url"]))
                                done.add(t["cid"])
                                captured = True
                                break
                        except Exception as e:
                            print(f"[debug] {t['cid']} attempt{attempt}: {e}")
                        if attempt == 0:
                            page.reload(timeout=45000, wait_until="domcontentloaded")
                            try:
                                page.wait_for_function(_DATE_READY_JS, timeout=25000)
                            except Exception:
                                pass
                            page.wait_for_timeout(t["wait_ms"])
                    # 代替サイトからrequestsで表を取得
                    if not captured and "alt_url" in t:
                        try:
                            rows = fetch_table_requests(t["alt_url"],
                                                        t.get("max_rows", 15))
                            if rows:
                                media.append(dict(
                                    kind="table", cid=t["cid"],
                                    title=t["title"] + " (代替ソース)",
                                    html=_render_table(rows),
                                    url=t["alt_url"]))
                                done.add(t["cid"])
                                captured = True
                                # 数値も代替表から取得
                                if "extract" in t:
                                    key, keywords = t["extract"]
                                    if indicators.get(key) is None:
                                        indicators[key] = _value_from_rows(
                                            rows, keywords, *IND_RANGE[key])
                        except Exception as e:
                            print(f"[debug] {t['cid']} alt: {e}")
                    if not captured:
                        errors.append(f"{t['title']}: 表データを取得できずスクショに切替")
                # 通常モード or 表モードの失敗時: スクショ
                if not captured:
                    path = WORKDIR / f"{t['cid']}.png"
                    if _shoot(page, path, t["selectors"],
                              t.get("fallback_viewport", True)):
                        media.append(dict(kind="img", cid=t["cid"],
                                          title=t["title"], path=path,
                                          url=t["url"]))
                        done.add(t["cid"])
                    else:
                        errors.append(f"取得({t['title']}): 対象パネルが見つからずスキップ")

                # ページの表から数値も取得(extract設定がある対象のみ)
                if "extract" in t:
                    key, keywords = t["extract"]
                    if indicators.get(key) is None:
                        for kw in keywords:
                            try:
                                v = page.evaluate(_TABLE_VALUE_JS, kw)
                                lo, hi = IND_RANGE[key]
                                if v is not None and lo <= float(v) <= hi:
                                    indicators[key] = float(v)
                                    break
                            except Exception:
                                pass
                page.close()
            except Exception as e:
                errors.append(f"取得({t['title']}): {type(e).__name__}: {e}")

        # 日経VIがまだ取れていなければ公式ページを実ブラウザで開いて抽出
        if indicators["nikkei_vi"] is None:
            try:
                page = ctx.new_page()
                page.set_viewport_size({"width": 1200, "height": 900})
                page.goto("https://indexes.nikkei.co.jp/nkave/index/profile?idx=nk225vi",
                          timeout=45000, wait_until="domcontentloaded")
                page.wait_for_timeout(5000)
                indicators["nikkei_vi"] = _extract_indicator(
                    page.inner_text("body"),
                    ["ボラティリティー・インデックス"], *IND_RANGE["nikkei_vi"])
                page.close()
            except Exception as e:
                errors.append(f"日経VI(ブラウザ): {type(e).__name__}: {e}")

        browser.close()
    return indicators, media


# ============================================================
# 4. 表示ヘルパー / HTML本文(ダーク・タイル)
# ============================================================
def _link(title, url):
    if not url:
        return title
    return (f'<a href="{url}" target="_blank" rel="noopener" '
            f'style="color:inherit;text-decoration:none">{title}</a>')


def _tile(label, d):
    """価格/金利タイル。d: {last,chg,pct,digits,unit,(ma5,ma25)} or None。"""
    if d is None:
        return (f'<div class="tile"><div class="lab">{label}</div>'
                f'<div class="val" style="color:var(--sub);font-size:.9rem">取得失敗'
                f'</div></div>')
    digits = d.get("digits", 2)
    unit = d.get("unit", "")
    pct = d.get("pct", 0.0) or 0.0
    if pct > 0.05:
        cls, ar = "up", "▲"
    elif pct < -0.05:
        cls, ar = "down", "▼"
    else:
        cls, ar = "flat", "→"
    if unit == "$":
        v = f"${d['last']:,.{digits}f}"
    else:
        v = f"{d['last']:,.{digits}f}{unit}"
    chg = f"{ar} {d['chg']:+,.{digits}f} ({pct:+.2f}%)"
    ma = ""
    if d.get("ma5") is not None and d.get("ma25") is not None:
        ma = (f'<div class="ma">5日 {d["ma5"]:,.{digits}f} ・ '
              f'25日 {d["ma25"]:,.{digits}f}</div>')
    return (f'<div class="tile"><div class="lab">{label}</div>'
            f'<div class="val">{v}</div>'
            f'<div class="chg {cls}">{chg}</div>{ma}</div>')


def _vi_tile(ind):
    v = ind.get("nikkei_vi")
    vs = f"{v:.2f}" if v is not None else "—"
    return (f'<div class="tile"><div class="lab">日経VI</div>'
            f'<div class="val">{vs}</div><div class="ma">変動率指数</div></div>')


def _policy_tile(key, cfg):
    """政策金利(定数)タイル。ページ上の「修正」でlocalStorage上書き可。"""
    return (f'<div class="tile ratetile" data-key="{key}">'
            f'<button class="editbtn" type="button" onclick="editRate(this)">修正</button>'
            f'<div class="lab">{cfg["label"]}</div>'
            f'<div class="val"><span class="rv">{cfg["val"]}</span>%</div>'
            f'<div class="chg flat upd">更新 {cfg["asof"]}</div></div>')


def _tiles(inner):
    return f'<div class="tiles">{inner}</div>'


_CSS = """
:root{--bg:#0e1116;--panel:#171b22;--panel2:#1e232b;--fg:#e9edf2;--sub:#9aa4b2;
--line:#272d37;--accent:#5b8cff;--up:#ff6b6b;--down:#5b9bff;--flat:#8a93a2}
*{box-sizing:border-box}html,body{margin:0}
body{background:var(--bg);color:var(--fg);
font-family:-apple-system,'Hiragino Sans','Yu Gothic',Meiryo,'Noto Sans JP',sans-serif;
-webkit-font-smoothing:antialiased;line-height:1.5;padding:14px 12px 40px}
.wrap{max-width:620px;margin:0 auto}
header{margin:2px 2px 16px}
h1{font-size:1.32rem;font-weight:700;margin:0 0 3px;letter-spacing:.01em}
.asof{font-size:.76rem;color:var(--sub)}
section{margin:0 0 16px}
h2{font-size:.82rem;font-weight:600;color:var(--sub);letter-spacing:.06em;
margin:0 0 8px;padding-left:9px;border-left:3px solid var(--accent)}
h2 a{color:inherit;text-decoration:none}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:7px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:11px;
padding:9px 11px;position:relative}
.tile .lab{font-size:.74rem;color:var(--sub);margin-bottom:1px;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.tile .val{font-size:1.18rem;font-weight:700;line-height:1.15;font-variant-numeric:tabular-nums}
.tile .chg{font-size:.78rem;font-weight:600;font-variant-numeric:tabular-nums}
.tile .ma{font-size:.68rem;color:var(--sub);margin-top:3px;font-variant-numeric:tabular-nums}
.up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--flat)}
.editbtn{position:absolute;top:7px;right:8px;font-size:.64rem;color:var(--sub);
background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:2px 7px;cursor:pointer}
.editbtn:hover{color:var(--fg);border-color:var(--accent)}
.upd{font-size:.72rem}
.editrow{display:flex;gap:5px;align-items:center;margin:2px 0}
.editrow input{width:5.2em;font-size:1rem;padding:2px 5px;border-radius:6px;
border:1px solid var(--accent);background:var(--panel2);color:var(--fg);font-variant-numeric:tabular-nums}
.editrow button{font-size:.85rem;padding:2px 9px;border-radius:6px;border:1px solid var(--line);
background:var(--panel2);color:var(--fg);cursor:pointer}
.charts{display:grid;gap:11px}
figure{margin:0;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
figcaption{font-size:.82rem;font-weight:600;padding:9px 12px 4px}
figure img{width:100%;display:block}
.tablewrap{background:var(--panel);border:1px solid var(--line);border-radius:12px;
padding:10px 10px;margin:0 0 11px;overflow-x:auto}
.tablewrap h3{font-size:.86rem;margin:0 0 7px;font-weight:600}
.tablewrap h3 a{color:inherit;text-decoration:none}
.tbimg{width:100%;display:block;border-radius:8px}
table.data{border-collapse:collapse;width:100%;
font-size:clamp(8px,2.35vw,11px);font-variant-numeric:tabular-nums}
table.data th,table.data td{border-bottom:1px solid var(--line);padding:4px 1px;
text-align:right;line-height:1.18}
table.data td{white-space:nowrap}
table.data th{color:var(--sub);font-weight:600;white-space:pre-line;vertical-align:bottom;font-size:.92em}
table.data th:first-child,table.data td:first-child{text-align:left}
table.data tbody tr:nth-child(even){background:rgba(255,255,255,.02)}
details.err{margin-top:8px;font-size:.7rem;color:var(--sub)}
footer{font-size:.7rem;color:var(--sub);margin-top:22px;text-align:center}
"""

_POLICY_SCRIPT = """
<script>
(function(){
  function today(){
    var d=new Date(),m=('0'+(d.getMonth()+1)).slice(-2),day=('0'+d.getDate()).slice(-2);
    return d.getFullYear()+'/'+m+'/'+day;
  }
  document.querySelectorAll('.ratetile').forEach(function(t){
    var saved=null;
    try{ saved=JSON.parse(localStorage.getItem('policyrate_'+t.dataset.key)); }catch(e){}
    if(saved && saved.val){
      t.querySelector('.rv').textContent=saved.val;
      t.querySelector('.upd').textContent='更新 '+saved.date;
    }
  });
  window.editRate=function(btn){
    var t=btn.closest('.ratetile');
    if(t.querySelector('.editrow')) return;
    var valdiv=t.querySelector('.val'),rv=t.querySelector('.rv'),upd=t.querySelector('.upd');
    var wrap=document.createElement('div'); wrap.className='editrow';
    wrap.innerHTML='<input type="text" inputmode="decimal" value="'+rv.textContent+'"><button type="button">\\u2713</button><button type="button">\\u2715</button>';
    valdiv.style.display='none';
    valdiv.parentNode.insertBefore(wrap,valdiv.nextSibling);
    var inp=wrap.querySelector('input'),bs=wrap.querySelectorAll('button');
    inp.focus(); inp.select();
    function close(){ wrap.remove(); valdiv.style.display=''; }
    function save(){
      var v=inp.value.trim(); if(v===''){ close(); return; }
      rv.textContent=v;
      var d=today(); upd.textContent='更新 '+d;
      try{ localStorage.setItem('policyrate_'+t.dataset.key, JSON.stringify({val:v,date:d})); }catch(e){}
      close();
    }
    bs[0].onclick=save; bs[1].onclick=close;
    inp.addEventListener('keydown',function(e){ if(e.key==='Enter')save(); if(e.key==='Escape')close(); });
  };
})();
</script>
"""


def build_html(p, ind, rates, media, errors, asof="?"):
    charts = [m for m in media
              if m["kind"] == "img" and m["cid"].startswith("chart_")]
    tables = [m for m in media
              if m["kind"] == "table"
              or (m["kind"] == "img" and m["cid"].startswith("bias"))]

    us_mkt = _tiles("".join(_tile(n, p.get(n))
                    for n in ["NYダウ", "S&P500", "NASDAQ", "SOX指数", "VIX"]))
    rate_sec = _tiles(
        _policy_tile("us_policy", POLICY_RATES["us_policy"])
        + _policy_tile("jp_policy", POLICY_RATES["jp_policy"])
        + _tile("米 2年国債", rates.get("us2"))
        + _tile("日 1年国債", rates.get("jp1"))
        + _tile("米 10年国債", rates.get("us10"))
        + _tile("日 10年国債", rates.get("jp10")))
    fx = _tiles("".join(_tile(n, p.get(n))
                for n in ["ドル円", "WTI原油", "金先物"]))
    jp = _tiles("".join(_tile(n, p.get(n))
                for n in ["CME日経先物(円建て)", "S&P500先物", "NASDAQ100先物"])
                + _vi_tile(ind))

    tbl_html = ""
    for m in tables:
        head = _link(m["title"], m.get("url"))
        if m["kind"] == "table":
            tbl_html += f'<div class="tablewrap"><h3>{head}</h3>{m["html"]}</div>'
        else:
            tbl_html += (f'<div class="tablewrap"><h3>{head}</h3>'
                         f'<img class="tbimg" src="cid:{m["cid"]}" '
                         f'alt="{m["title"]}"></div>')

    ch_html = ""
    for m in charts:
        head = _link(m["title"], m.get("url"))
        ch_html += (f'<figure><figcaption>{head}</figcaption>'
                    f'<img src="cid:{m["cid"]}" alt="{m["title"]}"></figure>')

    err_html = ""
    if errors:
        items = "".join(f"<li>{e}</li>" for e in errors)
        err_html = (f'<details class="err"><summary>取得エラー詳細 ({len(errors)}件)'
                    f"</summary><ul>{items}</ul></details>")

    gen = NOW.strftime("%Y/%m/%d %H:%M")
    us_label = f"米国市場（{asof} 終値）"
    body = (
        f'<header><h1>{PAGE_TITLE}</h1>'
        f'<div class="asof">生成 {gen} JST ・ 米国終値 {asof}</div></header>'
        f'<section><h2>{_link(us_label, "https://sekai-kabuka.com/shisuu.html")}</h2>'
        f'{us_mkt}</section>'
        f'<section><h2>{_link("金利（左=米国／右=日本）", "https://nikkei225jp.com/fx/")}</h2>'
        f'{rate_sec}</section>'
        f'<section><h2>{_link("為替・商品", "https://nikkei225jp.com/fx/")}</h2>{fx}</section>'
        f'<section><h2>{_link("日本株 手掛かり", "https://nikkei225jp.com/cme/")}</h2>{jp}</section>'
        f'<section><h2>信用・需給</h2>{tbl_html}</section>'
        f'<section><h2>チャート（日足25日・5/25MA）</h2><div class="charts">{ch_html}</div></section>'
        f'{err_html}'
        f'<footer>yfinance / nikkei225jp.com / 財務省 ・ 私的利用</footer>'
    )

    return (
        '<!DOCTYPE html>\n<html lang="ja"><head><meta charset="utf-8">'
        '<meta name="robots" content="noindex,nofollow">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{SITE_NAME}</title><style>{_CSS}</style></head><body>"
        f'<div class="wrap">{body}</div>{_POLICY_SCRIPT}</body></html>'
    )


# ============================================================
# 6. 送信
# ============================================================
def send_mail(subject, html, images):
    addr = os.environ["GMAIL_ADDRESS"]
    pw = os.environ["GMAIL_APP_PASSWORD"]
    to = os.environ.get("MAIL_TO", addr)

    msg = MIMEMultipart("related")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = addr
    msg["To"] = to
    msg.attach(MIMEText(html, "html", "utf-8"))

    for item in images:
        if item.get("kind") != "img":
            continue
        with open(item["path"], "rb") as f:
            img = MIMEImage(f.read())
        img.add_header("Content-ID", f"<{item['cid']}>")
        img.add_header("Content-Disposition", "inline",
                       filename=f"{item['cid']}.png")
        msg.attach(img)

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx) as s:
        s.login(addr, pw)
        s.sendmail(addr, [to], msg.as_string())


# ============================================================
# 7. MOCK
# ============================================================
def mock_data():
    p = {}
    vals = {
        "NYダウ": (44650, -120, 0), "S&P500": (6320.5, 42.1, 1),
        "NASDAQ": (20890.3, 185.2, 1), "SOX指数": (5420.8, 130.9, 1),
        "VIX": (16.42, -0.85, 2),
        "ドル円": (156.42, 0.38, 2), "WTI原油": (71.85, -0.92, 2),
        "金先物": (3350.1, 12.4, 1), "CME日経先物(円建て)": (41250, 310, 0),
        "S&P500先物": (6335.2, 8.1, 1), "NASDAQ100先物": (23012.5, 40.2, 1),
    }
    units = {"WTI原油": "$", "金先物": "$"}
    for name, (last, chg, digits) in vals.items():
        p[name] = dict(last=last, chg=chg, pct=chg / (last - chg) * 100,
                       digits=digits, unit=units.get(name, ""))
    ind = {"nikkei_vi": 21.35, "touraku": 124.6, "short_ratio": 42.7}
    rates = {
        "us10": dict(last=4.312, chg=0.021, pct=0.49, ma5=4.301, ma25=4.255,
                     digits=3, unit="%"),
        "us2": dict(last=4.285, chg=0.015, pct=0.35, ma5=4.278, ma25=4.240,
                    digits=3, unit="%"),
        "jp10": dict(last=1.615, chg=0.012, pct=0.75, ma5=1.608, ma25=1.585,
                     digits=3, unit="%"),
        "jp1": dict(last=0.795, chg=0.004, pct=0.51, ma5=0.792, ma25=0.780,
                    digits=3, unit="%"),
    }
    return p, ind, rates


def mock_charts():
    """合成データで CHART_TARGETS 分のローソク足を生成(HTMLレイアウト確認用)"""
    import numpy as np
    import pandas as pd
    import matplotlib
    matplotlib.use("Agg")
    import mplfinance as mpf
    style = _jp_candle_style()
    results = []
    base = {"chart_n225": 40000, "chart_dji": 44000, "chart_wti": 72,
            "chart_gold": 3300, "chart_tnx": 4.3, "chart_irx": 4.5}
    for i, (sym, title_jp, title_en, cid) in enumerate(CHART_TARGETS):
        rng = np.random.default_rng(7 + i)
        n = 60
        b = base.get(cid, 100)
        step = b * 0.006
        close = b + np.cumsum(rng.normal(0, step, n))
        o = close + rng.normal(0, step * 0.4, n)
        h = np.maximum(o, close) + abs(rng.normal(0, step * 0.5, n))
        l = np.minimum(o, close) - abs(rng.normal(0, step * 0.5, n))
        idx = pd.bdate_range(end=NOW.date(), periods=n)
        df = pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": close}, index=idx)
        mav5 = df["Close"].rolling(5).mean()
        mav25 = df["Close"].rolling(25).mean()
        view = df.iloc[-25:]
        aps = [mpf.make_addplot(mav5.iloc[-25:], color="#5b9bff", width=1.0),
               mpf.make_addplot(mav25.iloc[-25:], color="#ffa552", width=1.0)]
        path = WORKDIR / f"{cid}.png"
        mpf.plot(view, type="candle", style=style, addplot=aps,
                 figsize=(8, 3.8), tight_layout=True,
                 title=f"{title_en} [MOCK]", datetime_format="%m/%d", xrotation=0,
                 savefig=dict(fname=str(path), dpi=110))
        results.append((cid, title_jp + " [モック]", path, None))
    return results


# ============================================================
def main():
    errors = []
    mock = os.environ.get("MOCK") == "1"

    if mock:
        p, ind, rates = mock_data()
        chart_media = mock_charts()
        media, asof = [], NOW.strftime("%m/%d")
        try:
            jgb_chart = make_jgb_chart(errors)   # MOCKパスで合成
        except Exception as e:
            jgb_chart = None
            errors.append(f"日本国債チャート: {type(e).__name__}: {e}")
    else:
        # 一部のデータ源が失敗しても、ページ生成・デプロイは必ず最後まで走らせる。
        # （未捕捉例外で main ごと落ちると GitHub Pages が更新されないため、各所で握る）
        try:
            p, asof = fetch_prices()
        except Exception as e:
            p, asof = {}, "?"
            errors.append(f"価格取得: {type(e).__name__}: {e}")
        for name, d in p.items():
            if d is None:
                errors.append(f"{name}: yfinance取得失敗")
        try:
            ind = fetch_indicators_requests(errors)
        except Exception as e:
            ind = {}
            errors.append(f"指標取得: {type(e).__name__}: {e}")
        try:
            ind, media = playwright_capture(errors, ind)
        except Exception as e:
            media = []
            errors.append(f"Playwright撮影: {type(e).__name__}: {e}")
        try:
            chart_media = make_charts(errors)
        except Exception as e:
            chart_media = []
            errors.append(f"チャート生成: {type(e).__name__}: {e}")
        # 日本国債(MOF)は1回だけ取得し、金利タイルとチャートで共有する
        try:
            jgb_multi = fetch_jgb_multi(errors)
        except Exception as e:
            jgb_multi = {"jp1": None, "jp10": None}
            errors.append(f"日本国債取得: {type(e).__name__}: {e}")
        try:
            rates = build_rates(errors, jgb_multi)
        except Exception as e:
            rates = {}
            errors.append(f"金利集約: {type(e).__name__}: {e}")
        try:
            jgb_chart = make_jgb_chart(errors, series=jgb_multi.get("jp10"))
        except Exception as e:
            jgb_chart = None
            errors.append(f"日本国債チャート: {type(e).__name__}: {e}")

    # 日本10年国債チャートを 米10年債(chart_tnx)の直後に挿入
    if jgb_chart:
        merged, inserted = [], False
        for it in chart_media:
            merged.append(it)
            if it[0] == "chart_tnx":
                merged.extend(jgb_chart)
                inserted = True
        if not inserted:
            merged.extend(jgb_chart)
        chart_media = merged

    # チャート画像を media に統合(build_html が cid で仕分け: chart_* と bias/表)
    media = [dict(kind="img", cid=c, title=t, path=pth, url=None)
             for (c, t, pth, _) in chart_media] + media

    html = build_html(p, ind, rates, media, errors, asof)

    # --- サイト出力 (GitHub Pages用) ---
    import shutil
    site = Path("site")
    site.mkdir(exist_ok=True)
    page = html
    n_img = n_tbl = 0
    for item in media:
        if item["kind"] == "img":
            page = page.replace(f"cid:{item['cid']}", item["path"].name)
            shutil.copy(item["path"], site / item["path"].name)
            n_img += 1
        else:
            n_tbl += 1
    (site / "index.html").write_text(page, encoding="utf-8")
    print(f"サイト生成: site/index.html")
    print(f"画像{n_img}枚 / 自前表{n_tbl}個 / エラー{len(errors)}件")
    for e in errors:
        print(" -", e)

    # --- メール送信 (SEND_MAIL=1 のときのみ) ---
    if os.environ.get("SEND_MAIL") == "1" and not mock:
        subject = f"市況メモ {NOW.strftime('%m/%d %H')}時"
        send_mail(subject, html, media)
        print("--- メール送信完了 ---")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
