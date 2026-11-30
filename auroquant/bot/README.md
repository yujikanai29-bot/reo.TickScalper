# AuroQuant Telegramボット — 設置手順（0円）

プログラムは `worker.js` の1ファイルだけです。Cloudflare Workers の無料枠（1日10万回まで）で動きます。
パソコンに何かをインストールする必要はなく、ブラウザだけで設置できます。

## ボットでできること
- **よくある質問ボタン**：EAは無料？／口座の作り方／資金の目安／どのEA？／VPS／リスク／対応国
- **「I opened an account」**：業者を選ぶ → 日本在住でないことを確認 → 口座番号を入力 → レオさんのTelegramに届く
- **それ以外のメッセージ**：レオさんのTelegramに転送（`uid:数字` 付き）
- **レオさんの返事**：転送されたメッセージに「返信」で文章・ファイル・画像を送ると、そのままお客さんに届く
  - EAのファイルも、この「返信」で送ればOK
  - 口座の通知には「✅ Linked」「❌ Not found」ボタンがあり、押すと英語の定型文がお客さんに送られる
  - お客さんが画像を送ってきた場合は、画像ではなく「📎 ATTACHMENT」と書かれた方のメッセージに返信してください

## 設置手順

### 1. ボットを作る（Telegram）
1. Telegramで **@BotFather** を開き、`/newbot` と送る
2. 表示名：`AuroQuant`、ユーザー名：`AuroQuantBot` など（`bot` で終わる必要あり。使われていたら別案に）
3. 届いた **トークン**（`123456:ABC...` のような文字列）を控える。**他人に見せない**

### 2. 自分のTelegram IDを調べる
- Telegramで **@userinfobot** に何か送ると、`Id: 123456789` が返ってきます。これが `ADMIN_CHAT_ID` です

### 3. Cloudflare に置く
1. https://dash.cloudflare.com で無料アカウントを作成（メール確認だけ）
2. 左メニュー **Workers & Pages** → **Create** → **Create Worker** → 名前 `auroquant-bot` → **Deploy**
3. **Edit code** を開き、中身を全部消して `worker.js` の内容を貼り付け → **Deploy**
4. Workerの **Settings → Variables and Secrets** で次を追加：

| 名前 | 種類 | 値 |
|---|---|---|
| `BOT_TOKEN` | Secret | 手順1のトークン |
| `WEBHOOK_SECRET` | Secret | 適当な英数字30文字くらい（例：パスワード生成ツールで作る） |
| `ADMIN_CHAT_ID` | Text | 手順2の数字 |
| `XS_LINK` | Text | XSのIBリンク |
| `HFM_LINK` | Text | HFMのIBリンク（確認が取れるまで空のまま） |
| `SITE_URL` | Text | 英語サイトのアドレス |

5. Workerのアドレス（`https://auroquant-bot.〇〇.workers.dev`）を控える

### 4. TelegramとWorkerをつなぐ
ブラウザのアドレス欄に次を入れて開く（`<>` の部分を置き換え）：

```
https://api.telegram.org/bot<BOT_TOKEN>/setWebhook?url=<WorkerのアドレスURL>&secret_token=<WEBHOOK_SECRET>&allowed_updates=["message","callback_query"]
```

`"ok":true` と出れば完了です。

### 5. 動作確認
- ボットに `/start` → 管理者用の説明が出ます
- `/menu` → お客さん側のメニューが出るので、ボタンを一通り押して確認できます

## 文章を変えたいとき
`worker.js` の上の方（`WELCOME` と `FAQ`）が英語の文面です。変えたい内容を日本語で伝えてもらえれば、英語にして差し替えます。
