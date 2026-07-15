# ざっくり朝ビュー (GitHub Pages自動更新版)

毎営業日 朝7:40〜8:15頃(JST)に市況ページが自動更新される。ブックマークしたURLを開くだけで、NY市況・主要指標・チャート画像のダイジェストが見られる。

## ページの内容

- **数値テーブル**: NYダウ / S&P500 / NASDAQ / SOX / VIX / 米10年債 / ドル円 / WTI / 金 / CME日経先物 / 米指数先物(前日比・色分け)
- **市場内部指標**: 日経VI / 騰落レシオ / 空売り比率(nikkei225jp.comから自動抽出)
- **サイトスクリーンショット3枚**: 世界の株価ダッシュボード / 騰落レシオ時系列表 / finvizヒートマップ
- **自前生成チャート4枚**(ローソク足+25MA/75MA): CME日経先物 / S&P500 / SOX / ドル円
- ルールベースの「ざっくり所感」

スクショ対象は `daily_brief.py` の `SHOT_TARGETS`、チャート対象は `CHART_TARGETS` で編集可。

## セットアップ手順(所要10分)

**secretsやパスワードの設定は一切不要。**

### 1. GitHubリポジトリを作る

1. https://github.com/new で新規リポジトリ作成。**Public**を選択
   (無料プランのGitHub PagesはPublicリポジトリのみ。ページには`noindex`を入れてあるので検索エンジンには載らないが、URLを知っていれば誰でも見られる)
2. 以下をアップロード:
   - `daily_brief.py`
   - `requirements.txt`
   - `README.md`
3. `.github/workflows/morning-brief.yml` は Add file → **Create new file** で、ファイル名欄に `.github/workflows/morning-brief.yml` と入力(スラッシュで自動的にフォルダになる)→ 中身をコピペ → Commit

### 2. GitHub Pagesを有効化

リポジトリの **Settings → Pages → Build and deployment → Source** を **「GitHub Actions」** に変更。

### 3. 手動実行

1. **Actions** タブ → `morning-brief` → **Run workflow**
2. 3〜6分で完了。成功するとページURLが実行結果に表示される
   - URL形式: `https://<ユーザー名>.github.io/<リポジトリ名>/`
3. このURLをブックマーク。以降は毎営業日の朝、自動で内容が更新される

### 4. 結果確認

- ページを開いてスクショの切り取り範囲・内部指標3つ(日経VI/騰落レシオ/空売り比率)の値が妥当かチェック
- おかしい場合: Actionsの実行ログのエラー文と、Artifacts(`brief-debug`)の画像をClaudeに渡せば修正できる

## 注意事項

- **cron**: JST平日7:40起動設定。GitHub Actions側の遅延で実更新は7:45〜8:15にばらつく。ページ下部の生成時刻で確認できる
- **祝日非対応**(祝日も更新されるが前営業日データの再掲になるだけ)
- **60日間リポジトリ更新がないとスケジュール実行が自動停止**(GitHub仕様)。通知が来たらActionsタブで再有効化
- **ページは常に最新1回分のみ**(過去分は残らない)。履歴が欲しくなったら日付別ページ生成に改修可能
- スクショはサイト構造・広告に依存。初回はズレる可能性が高い前提で、結果を見て調整する
- メール送信機能もコードには残してある。使う場合は環境変数 `SEND_MAIL=1` とGmail系secretsをワークフローに追加する

## ローカルでの動作確認(任意)

```bash
pip install -r requirements.txt
playwright install chromium

# ダミーデータでレイアウト確認(通信なし)
MOCK=1 python daily_brief.py      # Windowsは set MOCK=1 → python daily_brief.py

# 実データで生成
python daily_brief.py
```

`site/index.html` をブラウザで開けば結果を確認できる。
