# AuroQuant 英語サイト

GitHub Pages にそのまま置ける静的サイトです（ビルド不要）。

- `index.html` … 本文
- `styles.css` … デザイン（黒×金）
- `config.js` … **リンクはここだけ書き換えればOK**（XS／HFMのIBリンク、Telegram、YouTube、myfxbook、メール）。空欄のボタンは「soon」と表示されて押せない状態になります
- `assets/` … 画像

## まだ埋まっていないところ（`TODO(Leo)` で検索）
- AI Scalper Hedge の説明文、バックテスト画像、リアル口座のレポート
- 資金の目安（日本版の 1〜2万円／10万円／50万円 をドル換算した仮の数字）
- TickScalper の myfxbook URL（`config.js`）

## 公開のしかた
ブランド用のGitHubアカウントで `<アカウント名>.github.io` というリポジトリを作り、このフォルダの中身を置く → Settings → Pages で公開。
アドレスは `https://<アカウント名>.github.io` になります。
