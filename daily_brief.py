# -*- coding: utf-8 -*-
"""
ざっくり朝ビュー v2 (チャート画像つきHTMLメール版)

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

# 平日 朝8時・夕方16時 の2回更新。生成時刻で「朝/夕」を出し分ける。
VIEW_NAME = "ざっくり朝ビュー" if NOW.hour < 12 else "ざっくり夕ビュー"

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
    ("^TNX",   "米10年債利回り", 3, "%"),
    ("JPY=X",  "ドル円",         2, ""),
    ("CL=F",   "WTI原油",       2, "$"),
    ("GC=F",   "金先物",         1, "$"),
    ("NIY=F",  "CME日経先物(円建て)", 0, ""),
    ("ES=F",   "S&P500先物",    1, ""),
    ("NQ=F",   "NASDAQ100先物", 1, ""),
]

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
    """日本式(上昇=赤 / 下落=青)のローソク足スタイル。"""
    import mplfinance as mpf
    mc = mpf.make_marketcolors(up="#c62828", down="#1565c0",
                               edge="inherit", wick="inherit", volume="in")
    return mpf.make_mpf_style(base_mpf_style="yahoo", marketcolors=mc,
                              gridstyle=":", facecolor="white")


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
                mpf.make_addplot(mav5.iloc[-25:], color="#1976d2", width=1.0),
                mpf.make_addplot(mav25.iloc[-25:], color="#e65100", width=1.0),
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


def _parse_mof_jgb(text, out):
    """MOF CSVをパースし {date: 10年利回り} を out に格納。10年は列インデックス10。"""
    for line in text.splitlines():
        parts = line.split(",")
        if not parts or len(parts) <= 10:
            continue
        tok = parts[0].strip()
        if not tok or tok[0] not in _ERA_BASE or not tok[1:2].isdigit():
            continue
        try:
            out[_wareki_to_date(tok)] = float(parts[10])
        except (ValueError, IndexError):
            continue


def fetch_jgb_10y(errors):
    """財務省CSVから日本10年国債利回りの時系列(pandas.Series)を返す。失敗時 None。"""
    import requests
    import pandas as pd
    data = {}
    for url in (_MOF_JGB_ALL, _MOF_JGB_NOW):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            r.raise_for_status()
            _parse_mof_jgb(r.content.decode("cp932", errors="ignore"), data)
        except Exception as e:
            errors.append(f"日本国債({url.split('/')[-1]}): {type(e).__name__}: {e}")
    if not data:
        return None
    s = pd.Series(data).sort_index()
    s.index = pd.to_datetime(s.index)
    return s


def make_jgb_chart(errors):
    """日本10年国債利回りの折れ線チャート(直近25営業日・5/25MA)。返り値: [(cid,題,パス,None)]"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    import pandas as pd

    if os.environ.get("MOCK") == "1":
        import numpy as np
        idx = pd.bdate_range(end=NOW.date(), periods=50)
        rng = np.random.default_rng(3)
        s = pd.Series(1.55 + np.cumsum(rng.normal(0, 0.015, 50)), index=idx)
    else:
        s = fetch_jgb_10y(errors)
        if s is None or len(s) < 5:
            errors.append("日本国債: 有効データが取得できずチャート省略")
            return []
    try:
        mav5 = s.rolling(5).mean()
        mav25 = s.rolling(25).mean()
        view = s.iloc[-25:]
        fig, ax = plt.subplots(figsize=(8, 3.8))
        ax.plot(view.index, view.values, color="#c62828", lw=1.8, marker="o", ms=3)
        ax.plot(view.index, mav5.iloc[-25:].values, color="#1976d2", lw=1.0)
        ax.plot(view.index, mav25.iloc[-25:].values, color="#e65100", lw=1.0)
        ax.set_title("Japan 10Y JGB Yield  (5MA:blue / 25MA:orange)")
        ax.grid(True, ls=":", alpha=0.6)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
        ax.yaxis.set_label_position("right")
        ax.yaxis.tick_right()
        ax.set_ylabel("%")
        fig.autofmt_xdate(rotation=0)
        fig.tight_layout()
        path = WORKDIR / "chart_jgb.png"
        fig.savefig(str(path), dpi=110)
        plt.close(fig)
        return [("chart_jgb", "日本10年国債利回り (日足25日)", path, None)]
    except Exception as e:
        errors.append(f"チャート生成(日本10年国債): {type(e).__name__}: {e}")
        return []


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
    dict(url="https://finviz.com/map.ashx?t=sec",
         cid="finviz_map", title="S&P500 ヒートマップ",
         selectors=["#map", ".map", "canvas", None], viewport=(1280, 900), wait_ms=6000),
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


def _render_table(rows):
    """DOMから取得した表データを自前のHTML表として描画(サイト風の配色)"""
    html = ['<div style="overflow-x:auto"><table style="border-collapse:collapse;'
            'font-size:12px;white-space:nowrap">']
    for i, row in enumerate(rows):
        is_header = i == 0 or (row and not re.search(r"\d", "".join(row)))
        html.append("<tr>")
        for cell in row:
            if is_header:
                html.append(f'<th style="background:#4a4a52;color:#fff;padding:4px 8px;'
                            f'font-weight:normal;border:1px solid #666">{cell}</th>')
            else:
                color = ""
                if cell.startswith("+"):
                    color = "color:#1a7f37;"
                elif cell.startswith("-"):
                    color = "color:#c62828;"
                align = "right" if re.search(r"\d", cell) else "left"
                html.append(f'<td style="padding:3px 8px;border:1px solid #ddd;'
                            f'text-align:{align};{color}">{cell}</td>')
        html.append("</tr>")
    html.append("</table></div>")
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
# 4. 表示ヘルパー(矢印・色)
# ============================================================
def arrow(pct):
    if pct is None:
        return "・"
    if pct >= 1.0:
        return "⬆⬆"
    if pct >= 0.15:
        return "⬆"
    if pct <= -1.0:
        return "⬇⬇"
    if pct <= -0.15:
        return "⬇"
    return "→"


def color(pct):
    if pct is None:
        return "#666"
    if pct > 0.05:
        return "#c62828"   # 日本式: 上昇=赤
    if pct < -0.05:
        return "#1565c0"   # 下落=青
    return "#666"


# ============================================================
# 5. HTML本文
# ============================================================
def _row_html(name, d):
    if d is None:
        return (f'<tr><td style="padding:3px 8px">{name}</td>'
                f'<td colspan="2" style="padding:3px 8px;color:#999">取得失敗</td></tr>')
    v = f"{d['last']:,.{d['digits']}f}{d['unit']}"
    c = color(d["pct"])
    return (f'<tr><td style="padding:3px 8px">{name}</td>'
            f'<td style="padding:3px 8px;text-align:right;font-weight:bold">{v}</td>'
            f'<td style="padding:3px 8px;text-align:right;color:{c}">'
            f"{arrow(d['pct'])} {d['chg']:+,.{d['digits']}f} ({d['pct']:+.2f}%)</td></tr>")


def _link(title, url):
    if not url:
        return title
    return (f'<a href="{url}" target="_blank" rel="noopener" '
            f'style="color:inherit;text-decoration:none">{title} ↗</a>')


def _section(title, names, p, url=None):
    rows = "".join(_row_html(n, p.get(n)) for n in names)
    return (f'<h3 style="margin:18px 0 6px;border-left:4px solid #345;'
            f'padding-left:8px;font-size:15px">{_link(title, url)}</h3>'
            f'<table style="border-collapse:collapse;font-size:13px;width:100%;'
            f'max-width:560px">{rows}</table>')


def build_html(p, ind, media, errors, asof="?"):
    date_str = NOW.strftime("%Y/%m/%d (%a)")

    def fmt(v, spec, na="N/A"):
        return format(v, spec) if v is not None else na

    ind_table = (
        '<table style="border-collapse:collapse;font-size:13px">'
        f'<tr><td style="padding:3px 8px">{_link("日経VI", "https://stock-marketdata.com/vi.html")}</td>'
        f'<td style="padding:3px 8px;font-weight:bold">{fmt(ind["nikkei_vi"], ".2f")}</td></tr>'
        f'<tr><td style="padding:3px 8px">{_link("騰落レシオ(25日)", "https://nikkei225jp.com/data/touraku.php")}</td>'
        f'<td style="padding:3px 8px;font-weight:bold">{fmt(ind["touraku"], ".1f")}</td></tr>'
        f'<tr><td style="padding:3px 8px">{_link("空売り比率(前営業日)", "https://nikkei225jp.com/data/karauri.php")}</td>'
        f'<td style="padding:3px 8px;font-weight:bold">'
        f'{fmt(ind["short_ratio"], ".1f")}{"%" if ind["short_ratio"] is not None else ""}</td></tr>'
        "</table>"
    )

    img_html = ""
    for item in media:
        head = _link(item["title"], item.get("url"))
        img_html += f'<h3 style="margin:18px 0 6px;font-size:14px;color:#345">{head}</h3>'
        if item["kind"] == "img":
            img_html += (f'<img src="cid:{item["cid"]}" style="width:100%;max-width:760px;'
                         f'border:1px solid #ddd" alt="{item["title"]}">')
        else:  # table
            img_html += item["html"]

    err_html = ""
    if errors:
        items = "".join(f"<li>{e}</li>" for e in errors)
        err_html = (f'<details style="margin-top:16px;font-size:11px;color:#999">'
                    f"<summary>取得エラー詳細 ({len(errors)}件)</summary>"
                    f"<ul>{items}</ul></details>")

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="robots" content="noindex,nofollow">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{VIEW_NAME} {date_str}</title></head>
<body style="font-family:'Hiragino Sans','Yu Gothic',Meiryo,sans-serif;
color:#222;margin:0;padding:12px;background:#fafafa">
<div style="max-width:680px;margin:auto;background:#fff;padding:16px 20px;
border-radius:8px">
<h2 style="margin:0 0 2px;font-size:18px">{VIEW_NAME}</h2>
<div style="color:#888;font-size:12px">{date_str} {NOW.strftime('%H:%M')} JST 生成</div>

{_section(f"米国市場({asof} 終値)", ["NYダウ", "S&P500", "NASDAQ", "SOX指数", "VIX"], p, "https://sekai-kabuka.com/shisuu.html")}
{_section("金利・為替・商品", ["米10年債利回り", "ドル円", "WTI原油", "金先物"], p, "https://nikkei225jp.com/fx/")}
{_section("日本株 手掛かり", ["CME日経先物(円建て)", "S&P500先物", "NASDAQ100先物"], p, "https://nikkei225jp.com/cme/")}

<h3 style="margin:18px 0 6px;border-left:4px solid #345;padding-left:8px;
font-size:15px">市場内部指標</h3>
{ind_table}

{img_html}
{err_html}
<div style="margin-top:20px;font-size:10px;color:#bbb">
yfinance / nikkei225jp.com / finviz | 私的利用</div>
</div></body></html>"""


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
        "VIX": (16.42, -0.85, 2), "米10年債利回り": (4.312, 0.021, 3),
        "ドル円": (156.42, 0.38, 2), "WTI原油": (71.85, -0.92, 2),
        "金先物": (3350.1, 12.4, 1), "CME日経先物(円建て)": (41250, 310, 0),
        "S&P500先物": (6335.2, 8.1, 1), "NASDAQ100先物": (23012.5, 40.2, 1),
    }
    units = {"米10年債利回り": "%", "WTI原油": "$", "金先物": "$"}
    for name, (last, chg, digits) in vals.items():
        p[name] = dict(last=last, chg=chg, pct=chg / (last - chg) * 100,
                       digits=digits, unit=units.get(name, ""))
    ind = {"nikkei_vi": 21.35, "touraku": 124.6, "short_ratio": 42.7}
    return p, ind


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
        aps = [mpf.make_addplot(mav5.iloc[-25:], color="#1976d2", width=1.0),
               mpf.make_addplot(mav25.iloc[-25:], color="#e65100", width=1.0)]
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
        p, ind = mock_data()
        chart_media = mock_charts()
        media, asof = [], NOW.strftime("%m/%d")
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

    # 日本10年国債利回り(MOF)を 米10年債(chart_tnx)の直後に挿入
    try:
        jgb = make_jgb_chart(errors)
    except Exception as e:
        jgb = None
        errors.append(f"日本国債チャート: {type(e).__name__}: {e}")
    if jgb:
        merged, inserted = [], False
        for it in chart_media:
            merged.append(it)
            if it[0] == "chart_tnx":
                merged.extend(jgb)
                inserted = True
        if not inserted:
            merged.extend(jgb)
        chart_media = merged

    # ローソク足チャートを画像セクションの先頭に差し込む(世界株ダッシュボードの代替)
    media = [dict(kind="img", cid=c, title=t, path=pth, url=None)
             for (c, t, pth, _) in chart_media] + media

    html = build_html(p, ind, media, errors, asof)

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
        subject = f"【朝刊】ざっくり市況ビュー {NOW.strftime('%m/%d')}"
        send_mail(subject, html, media)
        print("--- メール送信完了 ---")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
