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

# チャート生成対象 (ticker, HTML見出し(日本語), PNG内タイトル(英語), cid)
# PNG内は英語: 実行環境(GitHub Actions/Ubuntu)に日本語フォントがないため
CHART_TARGETS = [
    ("NIY=F", "CME日経先物 (日足6ヶ月・25/75MA)", "Nikkei 225 Futures CME (Daily 6M)", "chart_nikkei"),
    ("^GSPC", "S&P500 (日足6ヶ月・25/75MA)",      "S&P 500 (Daily 6M)",               "chart_spx"),
    ("^SOX",  "SOX指数 (日足6ヶ月・25/75MA)",     "PHLX Semiconductor SOX (Daily 6M)", "chart_sox"),
    ("JPY=X", "ドル円 (日足6ヶ月・25/75MA)",       "USD/JPY (Daily 6M)",               "chart_usdjpy"),
]


def fetch_prices():
    import yfinance as yf
    out = {}
    symbols = [t[0] for t in TICKERS]
    data = yf.download(symbols, period="7d", interval="1d",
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
        except Exception:
            out[name] = None
    return out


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
            results.append((cid, title_jp, path))
        except Exception as e:
            errors.append(f"チャート生成({title_jp}): {type(e).__name__}: {e}")
    return results


# ============================================================
# 3. Playwright: サイトスクショ + 内部指標抽出
# ============================================================
# スクショ対象の設定。(url, セレクタ候補リスト, cid, メール内タイトル)
# セレクタ候補は先頭から順に試行。"largest-table"=ページ内最大のtable要素、
# None=ビューポート全体。対象を増減したい場合はここを編集する。
SHOT_TARGETS = [
    ("https://nikkei225jp.com/",
     [None],                     # 世界の株価: 冒頭のパネルグリッドをビューポートで撮る
     "dash_world", "世界の株価 ダッシュボード (nikkei225jp.com)"),
    ("https://nikkei225jp.com/data/touraku.php",
     ["largest-table", None],    # 騰落レシオ時系列表
     "touraku_table", "騰落レシオ 時系列 (nikkei225jp.com)"),
    ("https://finviz.com/map.ashx?t=sec",
     ["#map", ".map", "canvas", None],
     "finviz_map", "S&P500 ヒートマップ (finviz)"),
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


def _shoot(page, path, selectors):
    """セレクタ候補を順に試して要素スクショ。全滅ならビューポート撮影"""
    for sel in selectors:
        try:
            if sel is None:
                page.screenshot(path=str(path))
                return
            if sel == "largest-table":
                el = page.evaluate_handle(_LARGEST_TABLE_JS).as_element()
            else:
                el = page.query_selector(sel)
            if el:
                el.screenshot(path=str(path))
                return
        except Exception:
            continue
    page.screenshot(path=str(path))


def _extract_indicator(text, labels):
    """ページテキストからラベル近傍の数値を拾う。labelsは候補ラベルのリスト"""
    for label in labels:
        m = re.search(re.escape(label) + r"[^0-9\-]{0,60}?(-?\d{1,3}(?:,\d{3})*(?:\.\d+)?)", text)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


# 騰落レシオ表の最新行から「騰落レシオ(25日)」列を取得するJS
_TOURAKU_JS = """() => {
    for (const table of document.querySelectorAll('table')) {
        const rows = table.querySelectorAll('tr');
        if (rows.length < 2) continue;
        const headers = [...rows[0].querySelectorAll('th,td')].map(c => c.innerText);
        const idx = headers.findIndex(h => h.includes('25'));
        if (idx < 0) continue;
        const cells = [...rows[1].querySelectorAll('th,td')].map(c => c.innerText.trim());
        if (cells.length > idx) {
            const v = parseFloat(cells[idx].replace(/,/g, ''));
            if (!isNaN(v)) return v;
        }
    }
    return null;
}"""


def playwright_capture(errors):
    """返り値: (indicators dict, screenshots [(cid, タイトル, パス)])"""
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
            viewport={"width": 1380, "height": 1000},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0 Safari/537.36"),
            locale="ja-JP",
        )

        # --- 設定リストのスクショを順に撮影 ---
        for url, selectors, cid, title in SHOT_TARGETS:
            try:
                page = ctx.new_page()
                page.goto(url, timeout=45000, wait_until="domcontentloaded")
                page.wait_for_timeout(8000)  # JS描画待ち(チャート系サイトは長め)
                path = WORKDIR / f"{cid}.png"
                _shoot(page, path, selectors)
                shots.append((cid, title, path))

                # ついでに数値抽出(該当ページのみ)
                if "touraku" in url:
                    try:
                        v = page.evaluate(_TOURAKU_JS)
                        if v:
                            indicators["touraku"] = float(v)
                    except Exception:
                        pass
                if url.rstrip("/").endswith("nikkei225jp.com"):
                    body = page.inner_text("body")
                    indicators["nikkei_vi"] = indicators["nikkei_vi"] or \
                        _extract_indicator(body, ["日経VI", "日経平均VI", "VI指数"])
                page.close()
            except Exception as e:
                errors.append(f"スクショ({title}): {type(e).__name__}: {e}")

        # --- 内部指標の抽出(日本市況ページ) ---
        try:
            page = ctx.new_page()
            page.goto("https://nikkei225jp.com/chart/", timeout=45000,
                      wait_until="domcontentloaded")
            page.wait_for_timeout(8000)
            body_text = page.inner_text("body")
            if indicators["nikkei_vi"] is None:
                indicators["nikkei_vi"] = _extract_indicator(
                    body_text, ["日経VI", "日経平均VI", "VI指数"])
            if indicators["touraku"] is None:
                indicators["touraku"] = _extract_indicator(
                    body_text, ["騰落レシオ", "騰落ﾚｼｵ"])
            indicators["short_ratio"] = _extract_indicator(
                body_text, ["空売り比率", "空売比率"])
            page.close()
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


def _section(title, names, p):
    rows = "".join(_row_html(n, p.get(n)) for n in names)
    return (f'<h3 style="margin:18px 0 6px;border-left:4px solid #345;'
            f'padding-left:8px;font-size:15px">{title}</h3>'
            f'<table style="border-collapse:collapse;font-size:13px;width:100%;'
            f'max-width:560px">{rows}</table>')


def build_html(p, ind, charts, shots, errors):
    date_str = NOW.strftime("%Y/%m/%d (%a)")

    def fmt(v, spec, na="N/A"):
        return format(v, spec) if v is not None else na

    ind_table = (
        '<table style="border-collapse:collapse;font-size:13px">'
        f'<tr><td style="padding:3px 8px">日経VI</td>'
        f'<td style="padding:3px 8px;font-weight:bold">{fmt(ind["nikkei_vi"], ".2f")}</td></tr>'
        f'<tr><td style="padding:3px 8px">騰落レシオ(25日)</td>'
        f'<td style="padding:3px 8px;font-weight:bold">{fmt(ind["touraku"], ".1f")}</td></tr>'
        f'<tr><td style="padding:3px 8px">空売り比率(前営業日)</td>'
        f'<td style="padding:3px 8px;font-weight:bold">'
        f'{fmt(ind["short_ratio"], ".1f")}{"%" if ind["short_ratio"] is not None else ""}</td></tr>'
        "</table>"
    )

    comments = "".join(f'<li style="margin:4px 0">{c}</li>'
                       for c in comment_lines(p, ind))

    img_html = ""
    for cid, title, _ in shots + charts:  # サイトスクショ→自前チャートの順
        img_html += (f'<h3 style="margin:18px 0 6px;font-size:14px;color:#345">{title}</h3>'
                     f'<img src="cid:{cid}" style="width:100%;max-width:640px;'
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

{_section("米国市場(前日終値)", ["NYダウ", "S&P500", "NASDAQ", "SOX指数", "VIX"], p)}
{_section("金利・為替・商品", ["米10年債利回り", "ドル円", "WTI原油", "金先物"], p)}
{_section("日本株 手掛かり", ["CME日経先物(円建て)", "S&P500先物", "NASDAQ100先物"], p)}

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

    for cid, _, path in images:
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
    return [("chart_nikkei", "CME日経先物 (日足6ヶ月・25/75MA) [モック]", path)]


# ============================================================
def main():
    errors = []
    mock = os.environ.get("MOCK") == "1"

    if mock:
        p, ind = mock_data()
        charts, shots = mock_charts(), []
    else:
        p = fetch_prices()
        for name, d in p.items():
            if d is None:
                errors.append(f"{name}: yfinance取得失敗")
        charts = make_charts(errors)
        ind, shots = playwright_capture(errors)

    html = build_html(p, ind, charts, shots, errors)

    # --- サイト出力 (GitHub Pages用) ---
    import shutil
    site = Path("site")
    site.mkdir(exist_ok=True)
    page = html
    for cid, _, path in charts + shots:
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
