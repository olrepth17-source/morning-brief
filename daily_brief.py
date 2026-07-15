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

# 自前ローソク足チャートの生成対象。現在は無効(サイトスクショで代替)。
# 復活させたい場合は下記形式で追加:
#   ("NIY=F", "CME日経先物 (日足6ヶ月・25/75MA)", "Nikkei 225 Futures CME (Daily 6M)", "chart_nikkei"),
CHART_TARGETS = []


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


def make_charts(errors):
    """CHART_TARGETSのローソク足PNGを生成。返り値: [(cid, タイトル, パス)]"""
    if not CHART_TARGETS:
        return []
    import yfinance as yf
    import matplotlib
    matplotlib.use("Agg")
    import mplfinance as mpf

    results = []
    for sym, title_jp, title_en, cid in CHART_TARGETS:
        try:
            df = yf.download(sym, period="6mo", interval="1d",
                             auto_adjust=False, progress=False)
            df = _normalize_ohlc(df)
            if len(df) < 80:
                raise ValueError(f"データ不足 ({len(df)}本)")
            path = WORKDIR / f"{cid}.png"
            mpf.plot(
                df, type="candle", style="yahoo",
                mav=(25, 75), figsize=(8, 4.2), tight_layout=True,
                title=title_en, savefig=dict(fname=str(path), dpi=110),
            )
            results.append((cid, title_jp, path, None))
        except Exception as e:
            errors.append(f"チャート生成({title_jp}): {type(e).__name__}: {e}")
    return results


# ============================================================
# 3. Playwright: サイトスクショ + 内部指標抽出
# ============================================================
# スクショ対象の設定。増減したい場合はここを編集する。
#   selectors: 先頭から順に試行。"largest-table"=ページ内最大のtable、None=ビューポート全体
#   viewport:  (幅, 高さ)。サイトのレイアウトに合わせる
#   wait_ms:   JS描画待ち時間
SHOT_TARGETS = [
    # extract=(指標キー, 表ヘッダーのキーワード): 撮影した表から数値も取得する
    dict(url="https://sekai-kabuka.com/pc-index.html",
         cid="dash_world", title="世界の株価 ダッシュボード",
         selectors=["panel2:日経平均|台湾", None], viewport=(1000, 1800), wait_ms=10000),
    dict(url="https://nikkei225jp.com/data/sinyou.php",
         cid="sinyou", title="信用評価損益率・信用残",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000),
    dict(url="https://nikkei225jp.com/data/karauri.php",
         cid="karauri", title="空売り比率 90営業日",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000,
         extract=("short_ratio", "合計")),
    dict(url="https://nikkei225jp.com/data/touraku.php",
         cid="touraku_table", title="騰落レシオ 90営業日",
         selectors=["largest-table", None], viewport=(1280, 1400), wait_ms=12000,
         extract=("touraku", "25日")),
    # 価格帯別 外資系バイアス: 先物手口ページ→オプション手口ページの順で探す
    # (パネルが見つからなければ掲載しない: fallback_viewport=False)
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

_LARGEST_TABLE_JS = """() => {
    let best = null, area = 0;
    document.querySelectorAll('table').forEach(t => {
        const r = t.getBoundingClientRect();
        const a = r.width * r.height;
        if (a > area && r.width > 300) { area = a; best = t; }
    });
    return best;
}"""

# 2つのラベルを両方含む最小コンテナを探す(パネルグリッド全景の切り出し用)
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

# 対象要素の上部に重なるオーバーレイ(スクロール追従メニュー等)をDOMから完全削除
# display:noneではなくremove(): サイトJSがスクロールイベントで再表示するのを防ぐ
_KILL_OVERLAYS_JS = """(el) => {
    const r = el.getBoundingClientRect();
    let killed = 0;
    document.querySelectorAll('body *').forEach(o => {
        if (o === el || el.contains(o) || o.contains(el)) return;
        const s = getComputedStyle(o);
        const or = o.getBoundingClientRect();
        if (or.width === 0 || or.height === 0) return;
        // 対象要素の上端120px以内に重なっているか
        const overlaps = or.bottom > r.top && or.top < r.top + 120 &&
                         or.right > r.left && or.left < r.right;
        if (!overlaps) return;
        const z = parseInt(s.zIndex) || 0;
        if (s.position === 'fixed' || s.position === 'sticky' ||
            (s.position === 'absolute' && z >= 5) || z >= 100) {
            o.remove(); killed++;
        }
    });
    return killed;
}"""

# fixed/sticky要素(追従メニューバー等)を非表示化: 要素スクショへの被り込み防止
_HIDE_STICKY_JS = """() => {
    document.querySelectorAll('*').forEach(el => {
        const s = getComputedStyle(el);
        if (s.position === 'fixed' || s.position === 'sticky') {
            el.style.setProperty('display', 'none', 'important');
        }
    });
}"""

# 表のヘッダー行からキーワード列を特定し、最初のデータ行の値を返す
_TABLE_VALUE_JS = """(keyword) => {
    for (const table of document.querySelectorAll('table')) {
        const rows = [...table.querySelectorAll('tr')];
        if (rows.length < 2) continue;
        // ヘッダー行は先頭3行から探す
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

# ラベル文字列を含む「最小の妥当サイズパネル」を探す(Xボタン付きパネルの切り出し用)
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

# 表に日付らしき文字列(例 2026/07/15, 2026-07-15)が現れるまで待つ
_DATE_READY_JS = "() => /20\\d\\d[\\/\\-]\\d{1,2}[\\/\\-]\\d{1,2}/.test(document.body.innerText)"


def _shoot(page, path, selectors, fallback_viewport=True):
    """セレクタ候補を順に試して要素スクショ。
    "largest-table"=最大のtable、"panel:ラベル"=ラベルを含む最小パネル、None=ビューポート。
    全滅時: fallback_viewport=Trueならビューポート撮影、Falseなら撮影しない(False返し)"""
    for sel in selectors:
        try:
            if sel is None:
                page.screenshot(path=str(path))
                return True
            if sel == "largest-table":
                el = page.evaluate_handle(_LARGEST_TABLE_JS).as_element()
            elif sel.startswith("panel:"):
                el = page.evaluate_handle(_PANEL_JS, sel[6:]).as_element()
            elif sel.startswith("panel2:"):
                el = page.evaluate_handle(_PANEL2_JS, sel[7:]).as_element()
            else:
                el = page.query_selector(sel)
            if el:
                el.scroll_into_view_if_needed()
                page.wait_for_timeout(500)
                # スクロールでメニューバーが再表示されるサイトがあるため、
                # スクロール後にオーバーレイをDOMから削除してから撮影する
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
    """ページテキストからラベル近傍の数値を拾う。lo/hiで妥当性レンジを指定し、
    レンジ外の候補(例: ラベルの隣に株価が来ているケース)は読み飛ばす"""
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


# 各指標の妥当性レンジ(誤爆防止)
IND_RANGE = {"nikkei_vi": (10, 90), "touraku": (40, 200), "short_ratio": (15, 70)}


def fetch_indicators_requests(errors):
    """stock-marketdata.comのサーバーレンダリング済み時系列表から内部指標を取得。
    ページ内の最初のデータ行(=最新営業日)の値を、妥当性レンジで検証して採用"""
    import requests
    out = {"nikkei_vi": None, "touraku": None, "short_ratio": None}
    # 日経VI: 日経公式インデックスサイト(静的HTML)を第一ソースに
    try:
        r = requests.get("https://indexes.nikkei.co.jp/nkave/index/profile?idx=nk225vi",
                         headers=UA, timeout=25)
        r.raise_for_status()
        lo, hi = IND_RANGE["nikkei_vi"]
        for m in re.finditer(r"([\d,]+\.\d+)", r.text):
            v = float(m.group(1).replace(",", ""))
            if lo <= v <= hi:
                out["nikkei_vi"] = v
                break
    except Exception as e:
        errors.append(f"nikkei_vi取得(日経公式): {type(e).__name__}: {e}")

    # 補助ソース: stock-marketdata(失敗しても後段のスクショ表抽出でカバーするためエラー欄非表示)
    srcs = [
        ("short_ratio", "https://stock-marketdata.com/karauri.html"),
        ("nikkei_vi",   "https://stock-marketdata.com/vi.html"),
    ]
    for key, url in srcs:
        if out[key] is not None:
            continue
        lo, hi = IND_RANGE[key]
        try:
            r = requests.get(url, headers=UA, timeout=25)
            r.raise_for_status()
            for m in re.finditer(r"20\d{2}/\d{2}/\d{2}\D{0,60}?(\d{1,3}(?:\.\d+)?)", r.text):
                v = float(m.group(1))
                if lo <= v <= hi:
                    out[key] = v
                    break
        except Exception:
            pass
    return out


def playwright_capture(errors, indicators=None):
    """返り値: (indicators dict, screenshots [(cid, タイトル, パス)])
    indicators: 既に取得済みの値(None項目のみPlaywrightで補完する)"""
    if indicators is None:
        indicators = {"nikkei_vi": None, "touraku": None, "short_ratio": None}
    shots = []
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        errors.append("Playwright未インストール")
        return indicators, shots

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0 Safari/537.36"),
            locale="ja-JP",
        )

        # --- 設定リストのスクショを順に撮影 ---
        done = set()
        for t in SHOT_TARGETS:
            # skip_if: 指定cidが撮影済みならこの対象はスキップ(代替ソース用)
            if any(c in done for c in t.get("skip_if", [])):
                continue
            try:
                page = ctx.new_page()
                page.set_viewport_size(
                    {"width": t["viewport"][0], "height": t["viewport"][1]})
                page.goto(t["url"], timeout=45000, wait_until="domcontentloaded")
                # データ系ページは日付文字列の出現(=表の描画完了)を待つ
                if "/data/" in t["url"]:
                    try:
                        page.wait_for_function(_DATE_READY_JS, timeout=20000)
                    except Exception:
                        pass  # 出なくても続行(固定待機でカバー)
                page.wait_for_timeout(t["wait_ms"])
                # 追従メニューバー等を非表示化してから撮影(表の先頭行への被り防止)
                try:
                    page.evaluate(_HIDE_STICKY_JS)
                    page.wait_for_timeout(300)
                except Exception:
                    pass
                path = WORKDIR / f"{t['cid']}.png"
                if _shoot(page, path, t["selectors"],
                          t.get("fallback_viewport", True)):
                    shots.append((t["cid"], t["title"], path, t["url"]))
                    done.add(t["cid"])
                else:
                    errors.append(f"スクショ({t['title']}): 対象パネルが見つからずスキップ")

                # 撮影した表から数値も取得(extract設定がある対象のみ)
                if "extract" in t:
                    key, keyword = t["extract"]
                    if indicators.get(key) is None:
                        try:
                            v = page.evaluate(_TABLE_VALUE_JS, keyword)
                            lo, hi = IND_RANGE[key]
                            if v is not None and lo <= float(v) <= hi:
                                indicators[key] = float(v)
                        except Exception:
                            pass

                # ついでに数値抽出(該当ページのみ)
                page.close()
            except Exception as e:
                errors.append(f"スクショ({t['title']}): {type(e).__name__}: {e}")

        # --- 内部指標のフォールバック抽出(日本市況ページ、未取得がある場合のみ) ---
        try:
            if all(v is not None for v in indicators.values()):
                raise StopIteration  # 全て取得済み
            page = ctx.new_page()
            page.set_viewport_size({"width": 1280, "height": 1000})
            page.goto("https://nikkei225jp.com/chart/", timeout=45000,
                      wait_until="domcontentloaded")
            page.wait_for_timeout(10000)
            body_text = page.inner_text("body")
            if indicators["nikkei_vi"] is None:
                indicators["nikkei_vi"] = _extract_indicator(
                    body_text, ["日経VI", "日経平均VI", "VI指数"], *IND_RANGE["nikkei_vi"])
            if indicators["touraku"] is None:
                indicators["touraku"] = _extract_indicator(
                    body_text, ["騰落レシオ", "騰落ﾚｼｵ"], *IND_RANGE["touraku"])
            if indicators["short_ratio"] is None:
                indicators["short_ratio"] = _extract_indicator(
                    body_text, ["空売り比率", "空売比率"], *IND_RANGE["short_ratio"])
            page.close()
        except StopIteration:
            pass
        except Exception as e:
            errors.append(f"nikkei225jp抽出: {type(e).__name__}: {e}")

        browser.close()
    return indicators, shots


# ============================================================
# 4. 所感 (ルールベース)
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


def comment_lines(p, ind):
    lines = []

    def pct(name):
        d = p.get(name)
        return d["pct"] if d else None

    us = [x for x in (pct("NYダウ"), pct("S&P500"), pct("NASDAQ")) if x is not None]
    if us:
        avg = sum(us) / len(us)
        if avg >= 0.8:
            lines.append("米株は主要3指数そろって強い。リスクオン寄りの流れ。")
        elif avg >= 0.2:
            lines.append("米株は小じっかり。")
        elif avg <= -0.8:
            lines.append("米株は大きめの下げ。日本株も売り先行を想定。")
        elif avg <= -0.2:
            lines.append("米株は軟調。")
        else:
            lines.append("米株はまちまち、方向感薄い。")

    sox, ndq = pct("SOX指数"), pct("NASDAQ")
    if sox is not None and ndq is not None and abs(sox - ndq) >= 1.0:
        rel = "強い" if sox > ndq else "弱い"
        lines.append(f"SOXがNASDAQ比で{rel}(乖離{sox - ndq:+.1f}pt)。半導体は指数と別の動きに注意。")

    vix = p.get("VIX")
    if vix:
        v = vix["last"]
        if v >= 25:
            lines.append(f"VIX {v:.1f}と高水準。ボラ拡大局面、ポジション軽めゾーン。")
        elif v >= 20:
            lines.append(f"VIX {v:.1f}、やや警戒水準。")
        elif v <= 13:
            lines.append(f"VIX {v:.1f}と低位。楽観の反動には留意。")

    fut = p.get("CME日経先物(円建て)")
    if fut and fut["pct"] is not None and abs(fut["pct"]) >= 0.5:
        d = "GU" if fut["pct"] > 0 else "GD"
        lines.append(f"CME日経先物は前日比{fut['pct']:+.1f}%、{d}スタート想定。")

    t = ind.get("touraku")
    if t is not None:
        if t >= 120:
            lines.append(f"騰落レシオ{t:.0f}は過熱圏。短期の押し警戒。")
        elif t <= 80:
            lines.append(f"騰落レシオ{t:.0f}は売られすぎ圏。リバウンド物色の余地。")
    s = ind.get("short_ratio")
    if s is not None:
        if s >= 45:
            lines.append(f"空売り比率{s:.1f}%と高い。踏み上げ・買い戻し余地。")
        elif s <= 35:
            lines.append(f"空売り比率{s:.1f}%と低め。買い戻し余力は乏しい。")
    vi = ind.get("nikkei_vi")
    if vi is not None and vi >= 25:
        lines.append(f"日経VI {vi:.1f}と高止まり。オプションは波乱を織り込み。")

    if not lines:
        lines.append("特筆すべき偏りなし。個別材料主導の一日か。")
    return lines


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


def build_html(p, ind, charts, shots, errors, asof="?"):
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

    comments = "".join(f'<li style="margin:4px 0">{c}</li>'
                       for c in comment_lines(p, ind))

    img_html = ""
    for cid, title, _, link in shots + charts:  # サイトスクショ→自前チャートの順
        head = (f'<a href="{link}" target="_blank" rel="noopener" '
                f'style="color:#345;text-decoration:none">{title} ↗</a>') if link else title
        img_html += (f'<h3 style="margin:18px 0 6px;font-size:14px;color:#345">{head}</h3>'
                     f'<img src="cid:{cid}" style="width:100%;max-width:760px;'
                     f'border:1px solid #ddd" alt="{title}">')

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
<title>ざっくり朝ビュー {date_str}</title></head>
<body style="font-family:'Hiragino Sans','Yu Gothic',Meiryo,sans-serif;
color:#222;margin:0;padding:12px;background:#fafafa">
<div style="max-width:680px;margin:auto;background:#fff;padding:16px 20px;
border-radius:8px">
<h2 style="margin:0 0 2px;font-size:18px">ざっくり朝ビュー</h2>
<div style="color:#888;font-size:12px">{date_str} {NOW.strftime('%H:%M')} JST 生成</div>

{_section(f"米国市場({asof} 終値)", ["NYダウ", "S&P500", "NASDAQ", "SOX指数", "VIX"], p, "https://sekai-kabuka.com/shisuu.html")}
{_section("金利・為替・商品", ["米10年債利回り", "ドル円", "WTI原油", "金先物"], p, "https://nikkei225jp.com/fx/")}
{_section("日本株 手掛かり", ["CME日経先物(円建て)", "S&P500先物", "NASDAQ100先物"], p, "https://nikkei225jp.com/cme/")}

<h3 style="margin:18px 0 6px;border-left:4px solid #345;padding-left:8px;
font-size:15px">市場内部指標</h3>
{ind_table}

<h3 style="margin:18px 0 6px;border-left:4px solid #a33;padding-left:8px;
font-size:15px">ざっくり所感</h3>
<ul style="font-size:13px;padding-left:20px;margin:6px 0">{comments}</ul>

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

    for cid, _, path, _link in images:
        with open(path, "rb") as f:
            img = MIMEImage(f.read())
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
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
    """合成データでローソク足を1枚生成(HTMLレイアウト確認用)"""
    import numpy as np
    import pandas as pd
    import matplotlib
    matplotlib.use("Agg")
    import mplfinance as mpf
    rng = np.random.default_rng(7)
    n = 120
    close = 40000 + np.cumsum(rng.normal(30, 300, n))
    o = close + rng.normal(0, 120, n)
    h = np.maximum(o, close) + abs(rng.normal(0, 150, n))
    l = np.minimum(o, close) - abs(rng.normal(0, 150, n))
    idx = pd.bdate_range(end=NOW.date(), periods=n)
    df = pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": close}, index=idx)
    path = WORKDIR / "chart_nikkei.png"
    mpf.plot(df, type="candle", style="yahoo", mav=(25, 75),
             figsize=(8, 4.2), tight_layout=True,
             title="Nikkei 225 Futures [MOCK DATA]",
             savefig=dict(fname=str(path), dpi=110))
    return [("chart_nikkei", "CME日経先物 (日足6ヶ月・25/75MA) [モック]", path, None)]


# ============================================================
def main():
    errors = []
    mock = os.environ.get("MOCK") == "1"

    if mock:
        p, ind = mock_data()
        charts, shots, asof = [], [], NOW.strftime("%m/%d")
    else:
        p, asof = fetch_prices()
        for name, d in p.items():
            if d is None:
                errors.append(f"{name}: yfinance取得失敗")
        charts = make_charts(errors)
        ind = fetch_indicators_requests(errors)
        ind, shots = playwright_capture(errors, ind)

    html = build_html(p, ind, charts, shots, errors, asof)

    # --- サイト出力 (GitHub Pages用) ---
    import shutil
    site = Path("site")
    site.mkdir(exist_ok=True)
    page = html
    for cid, _, path, _link in charts + shots:
        page = page.replace(f"cid:{cid}", path.name)
        shutil.copy(path, site / path.name)
    (site / "index.html").write_text(page, encoding="utf-8")
    print(f"サイト生成: site/index.html")
    print(f"チャート{len(charts)}枚 / スクショ{len(shots)}枚 / エラー{len(errors)}件")
    for e in errors:
        print(" -", e)

    # --- メール送信 (SEND_MAIL=1 のときのみ) ---
    if os.environ.get("SEND_MAIL") == "1" and not mock:
        subject = f"【朝刊】ざっくり市況ビュー {NOW.strftime('%m/%d')}"
        send_mail(subject, html, charts + shots)
        print("--- メール送信完了 ---")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
