# broker_monitor — 複数ブローカーのレート・レイテンシー監視

複数のMT5ターミナルからレートを**読むだけ**のツールです。表示とCSVログ出力のみで、発注機能・売買シグナルはありません。

## 表示項目

ブローカーごと

| 列 | 意味 |
|---|---|
| SPRD(p) | 現在のスプレッド（pips） |
| AGE(ms) | このPCで最後のティックを受け取ってからの経過時間。1秒超で黄、3秒超で赤（フィード停止の目安） |
| PING(ms) | MT5ターミナルが報告するトレードサーバーへのping（`terminal_info().ping_last`） |
| TICK/s | 直近10秒の受信ティック数 |
| DELAY p50/p95 | ティックのサーバー時刻→受信時刻の遅れを、窓内で最も速く届いたティックとの差で表したもの。ブローカーの時計ずれ・タイムゾーンは相殺される |

ブローカーの組ごと

| 列 | 意味 |
|---|---|
| MID DIFF(p) | 仲値の差（pips） |
| MAX\|DIFF\| | 直近の窓（既定60秒）での最大乖離 |
| FEED LEAD-LAG | 価格変化の相互相関から推定した「どちらのフィードが何ms遅れて動くか」。CORRが0.3未満なら `insufficient data` |

## 測定値の読み方（重要）

- **LEAD-LAG はあなたのPCでの受信時刻ベース**です。ブローカーのサーバー → あなたの回線 → ターミナル処理 → ポーリング間隔、のすべてを含みます。VPSの場所を変えれば数値も変わります。
- ブローカーのティック時刻（`time_msc`）を横比較しても遅延は測れません。各社のサーバー時計がずれているためです。このツールが受信時刻で比べているのはそのためです。
- 分解能はおおむね `poll_interval_ms` と `lag_step_ms` で決まります（既定 1ms / 10ms）。
- 受信時刻は `time.perf_counter_ns()`（Windowsでは QueryPerformanceCounter）を使用。`time.time()` はWindowsで約15ms刻みになることがあり、この用途には粗すぎます。

## 使い方

Windows + MT5 が必要です（MetaTrader5 Pythonパッケージの制約）。MT5はブローカーごとに別フォルダにインストールし、それぞれログインしておきます。

```
pip install -r requirements.txt
copy config.example.json config.json   # terminal_path と symbol を書き換える
python monitor.py run --config config.json
```

- `pip_size`: XAUUSDなら通常 0.1、USDJPYなら 0.01
- `symbol` はブローカーごとに名前が違う場合があります（XAUUSD / GOLD / XAUUSDm など）
- `log_ticks: true` で全ティックもCSVに保存（容量が増えます）

MT5なしで動作確認する場合（合成データ。BrokerBは120ms、BrokerCは40ms遅れ、Cは30秒ごとに1.5秒停止）:

```
python monitor.py run --demo
```

## 後から分析

```
python monitor.py analyze "logs/metrics_*.csv"
```

ブローカー／組 × 指標 × 時間帯ごとに件数・平均・中央値・95%点・最大を出します。
