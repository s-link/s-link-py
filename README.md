# s-link-py

S-LiNK 2.0 のホスト側ライブラリ（Python）です。計測制御機器（デバイス）に USB-MIDI の SysEx でリクエストを送り、センサーの値を読み、出力を動かします。

- もとにした文書: S-LiNK 2.0 規格書 版 0.6、機能表 版 0.6（`version_minor` 2、`function_table_revision` 1）
- Python の標準ライブラリだけで動きます（確認したのは Python 3.14）。pip は使いません。
- **実際の MIDI ライブラリには、つないでいません。** MIDI の入出力は、差しかえ口（下の「MIDI につなぐ」）だけを用意しています。
- 規格書と機能表だけを見て作りました。ほかの S-LiNK の実装は見ていません。規格を読んで迷った箇所は [SPEC-QUESTIONS.md](SPEC-QUESTIONS.md) にまとめました。
- 実機では試していません。確かめたのは、同梱の模擬デバイスとテストベクタに対してだけです。

## 試験

s-link-py の直下で、次を実行します。

```
python3 -m unittest
```

`tests/data/test-vectors.json` は、規格のリポジトリにある `test-vectors.json` の複製です（書きかえていません）。`tests/test_vectors.py` が全件を照合します。時間に関わる動作（期限、維持送信、通信途絶）は、手で進める時計（`ManualClock`）で試験するので、実時間では待ちません。

## s-link-js のシミュレーターとの相互の試験

隣に `../s-link-js` があり、Node.js が使えるときは、`python3 -m unittest` が次の 2 つも走らせます（無ければ飛ばします。場所は環境変数 `SLINK_JS_DIR` で変えられます）。ライブラリの本体（`slink/`）は、ほかの実装を見ずに作ったままで、この試験のために変えていません。

- `tests/test_interop_js.py`: このライブラリの `Connection` を、s-link-js のシミュレーターにつないで動かします（一覧の取得、読み書き、維持送信、通知と欠落、`PENDING`、再起動からの復旧など 24 件）。
- `tests/test_interop_differential.py`: 同じリクエストを、このライブラリの模擬デバイスと s-link-js のシミュレーターに送り、応答のバイト列を比べます（18 の場面、111 手順。うちリクエストは 95 件）。

2026-12-29 の時点で、応答が食いちがうのは次の 1 種類です。一覧は `tests/test_interop_differential.py` の `KNOWN_DIFFERENCES` にあり、増えても減っても試験が落ちます。中身は `python3 -m tests.test_interop_differential` で見られます。

| 食いちがい | s-link-py の模擬デバイス | s-link-js のシミュレーター | |
|---|---|---|---|
| `PENDING` の `wait` | 残りの処理時間（ms の整数でなければ切り上げ） | 20 ms の余裕を足す | どちらも規格に合う（比べている場面は 300 ms と 320 ms） |

最初に比べたときは、ほかに 2 種類の食いちがいがありました（定義より長いリクエストの扱いと、長さフィールドが合わないときの `ERROR` の中身）。どちらも規格のあいまいさによるもので、2026-12-29 に決まり、模擬デバイスを直しました（SPEC-QUESTIONS.md の 1 と 2）。

## 入っているもの

| ファイル | 中身 |
|---|---|
| `slink/codec.py` | データ型（U7・S7・U14・U28・S28・S35・U42・ASCII・TEXT）の符号化と復元 |
| `slink/framing.py` | 受信ストリームから SysEx を組み立てる。System Real Time の切り分け、他社の SysEx の読み飛ばし、長さの検証。USB-MIDI Event Packet との変換 |
| `slink/messages.py` | 全コマンドのメッセージの組み立てと解釈 |
| `slink/functions.py` | 機能表（63 件）。値のバイト列 ⇔ 整数 ⇔ 物理量の変換、`WRITE` の値の検査 |
| `slink/host.py` | `Connection`（リクエストと応答の対応付け、期限、`transaction_id` の採番、維持送信、通知登録、チャンネル一覧）と `discover()`（`HELLO` による探索） |
| `slink/transport.py` | MIDI の入出力と時計の差しかえ口。`SystemClock`、`ManualClock` |
| `slink/simulator.py` | 試験用の模擬デバイス `SimulatedDevice` |
| `tests/` | 試験 |
| `tests/interop_js/bridge.mjs` | s-link-js のシミュレーターを、標準入出力ごしに試験から動かす橋（Node.js） |

## 使い方（模擬デバイスで試す）

```python
from slink import Connection, ManualClock
from slink.simulator import SimChannel, SimulatedDevice, loopback

clock = ManualClock()
device = SimulatedDevice(clock, [
    SimChannel('TEMP', 0, exponent=-2, value=2350),      # 23.50 ℃
    SimChannel('BUTTON', 1, value=0),
    SimChannel('SERVO', 2, exponent=-1),
])
output, input = loopback(device)
connection = Connection(output, input, clock)
clock.add_listener(device.tick)          # 時計が進むたびに呼ぶ
clock.add_listener(connection.tick)

connection.initialize()                  # HELLO → 機器の情報 → チャンネル一覧
for channel in connection.channels:
    print(channel.name, channel.port, channel.exponent, channel.status)

reading = connection.read('TEMP', 0)
print(reading.value, reading.unit)       # 23.5 degC

connection.write('SERVO', 2, 90)         # 90 度。指数 −1 なので 900 を送る
clock.advance(5.0)                       # この間、0.5 秒ごとに KEEPALIVE を送る
connection.release(2)                    # PORT_RELEASE

subscription = connection.subscribe('BUTTON', 1, lambda event: print(event))
device.set_value('BUTTON', 1, 1)         # InputEvent(value=1, event_number=1, ...)
connection.unsubscribe(subscription)
```

## MIDI につなぐ

次の 2 つのメソッドを持つオブジェクトを、使う側で用意します。

```python
class MyOutput:                      # ホスト → デバイス
    def send(self, data: bytes):     # SysEx 1 件（F0 〜 F7）を送る
        ...

class MyInput:                       # デバイス → ホスト
    def set_callback(self, callback):
        # 受信したバイト列（bytes）を callback(data) に渡す。None なら止める。
        # 区切りは SysEx の境界でなくてよい。System Real Time が混ざっていてもよい
        ...
```

USB-MIDI Event Packet を直接あつかう場合は、`slink.framing.to_usb_midi_packets()` と `from_usb_midi_packets()` を使えます。

### 探索（どの出力ポートとどの入力ポートが同じデバイスか）

```python
from slink import discover

result = discover(outputs, inputs)       # すべての出力ポートと入力ポートを渡す
for connection in result.connections:    # 確定した接続
    connection.initialize()
result.ambiguous      # 確定できなかった組（応答が複数の入力ポートに届いた、など）
result.unresponsive   # 3 回送っても応答がなかった出力ポートの番号
```

`discover()` は、各出力ポートから探索全体で異なる `transaction_id` を付けて `HELLO` を送り、1 秒待ちます。応答のない出力ポートには、1 秒おきに合わせて 3 回まで送ります。

**すでに接続があるとき（機器を足したとき）は、その接続を `existing` に渡します。**

```python
result = discover(outputs, inputs, existing=connections)   # ポートは全部渡してよい
connections += result.connections                          # 結果は新しい接続だけ
```

- `existing` の接続が使っている出力ポートと入力ポートは、探索の対象から外します（`HELLO` を送らず、入力ポートの受け口にも触りません）。同じオブジェクトかどうかで見分けるので、接続を作ったときと同じポートのオブジェクトを渡してください。
- 待っている間は、0.1 秒ごと（`tick_interval`）に `existing` の接続の `tick()` を呼びます。探索の間も維持送信が続き、出力と通知登録は保たれます（規格書 5.4.1「ほかの接続は継続する」）。
- `output_index`・`input_index`・`ambiguous`・`unresponsive` の番号は、渡した `outputs`・`inputs` での番号です。`existing` の接続のポートは、どこにも出ません。
- `existing` を渡さないときは、渡した入力ポートすべての受け口を探索が取り、終わりに外します。**使用中の接続の入力ポートを、`existing` なしで渡さないでください**（その接続が応答も通知も受け取れなくなります）。また、待っている間はほかの接続の `tick()` を呼びません。

探索で使った番号は、探索の終わりから 1 秒が過ぎるまで、次の探索でも使いません（規格書 5.4 の手順 1）。そのために、番号の採番は `discover()` の呼び出しをまたいで、プロセスの中で 1 つを共有します。別の採番を使いたいときは、`discover(..., tid_allocator=TransactionIdAllocator())` のように渡します（`slink.host.TransactionIdAllocator`）。

### `tick()` を呼ぶ

`Connection` は自分ではスレッドもタイマーも持ちません。**使う側が `connection.tick()` を定期的に（0.1 秒に 1 回くらい）呼びます。** `tick()` は次のことをします。

- 期限を過ぎたリクエストを失敗（`RequestTimeout`）にする
- 出力や通知登録を維持している間、前回の送信から 0.5 秒が過ぎたら `KEEPALIVE` を送る

`read()` や `write()` のように応答を待つメソッドは、待つ間、自分で `tick()` を呼びます。`feed()`・`tick()`・送信は内部でロックしているので、MIDI の受信が別のスレッドから届いてもかまいません。

## `Connection` のおもなメソッド

応答を待つもの（失敗は例外）:

| メソッド | 内容 |
|---|---|
| `initialize()` | `hello()`、機器の情報、`refresh_channels()` をまとめて行う |
| `hello()` | `HELLO`。`version_minor` が 2 より小さい機器は `UnsupportedVersionError` にし、以後リクエストを送らない |
| `get_model_id()` `get_device_id()` `get_firmware_version()` | 機器が未対応なら `None` |
| `refresh_channels()` | 規格書 5.9 の手順で、チャンネル一覧と利用状況を取得する |
| `poll_channel_status()` | 利用状況を更新する。一覧が変わっていたら取り直す |
| `read(機能, port)` | `Reading` を返す。`value`（物理量）、`values`（欄ごと）、`raw`（整数）、`millivolts`（A/D 値の電圧換算） |
| `write(機能, port, 値)` | 物理量で指定する。欄が複数ある機能は `write('STEPPER', 4, angle=90, speed=30)` |
| `release(port)` `release_outputs()` | `PORT_RELEASE` |
| `subscribe(機能, port, callback)` `unsubscribe(登録)` | 入力値の変化通知 |
| `port_name(port)` `port_label(port)` | 割り当て先の名前。同じ `port` には 1 回だけ問い合わせる |
| `channel_electrical(機能, port)` | 信号端子の電気特性 |
| `recover()` | `ERROR(DEVICE_RESET)` を受けた後の復旧（`HELLO` → 一覧 → 通知の再登録） |

機能は、識別子（`'TEMP'`）でも機能番号（`0x0304`）でも指定できます。

応答を待たないもの: `request_read()` など `request_` で始まるメソッドは、送ってすぐ `Request` を返します。`request.done`、`request.result()`、`request.add_done_callback()` で結果を受け取ります。複数のリクエストを送ってから、`transaction_id` で応答と対応付ける使い方ができます。

### 例外

| 例外 | 意味 |
|---|---|
| `DeviceError` | デバイスが `ERROR` を返した。`code`（`ErrorCode`）と `name`（`'NOT_PRESENT'` など） |
| `RequestTimeout` | 期限までに応答がなかった |
| `ValueRangeError` | `WRITE` の値が、そのチャンネルで受け付けられる範囲の外（送る前に止めた） |
| `UnsupportedVersionError` | 対応しない旧版の機器 |
| `UnsupportedDescriptorError` | `descriptor_bytes` が 8 でない |
| `ChannelListChanged` | 一覧を読んでいる途中で一覧が変わり続けた |

どれも `SLinkError` の子です（`ValueRangeError` だけは `ValueError` の子）。

## このライブラリが自動で行うこと（規格がホストに課す義務）

- `transaction_id` は、前回の次の番号から探し、応答待ちの番号と再利用待ちの番号を飛ばす。期限切れの番号は、期限から 1 秒が過ぎるまで使わない。
- `PENDING` を受けたら、その受信時刻から `wait` ms 後（＋余裕 50 ms）まで待つ。もう一度受けたら数え直す。
- 出力・通知登録を維持している間と、`PENDING` で応答を待っている間は、送信の間隔が 1 秒を超えないように `KEEPALIVE` を送る（既定は 0.5 秒）。出力ポートの `send()` が例外を出して送れなかったリクエストは、送信に数えない（次の `tick()` で `KEEPALIVE` を送る）。
- 不正なレスポンスや通知（長さが合わない、欄が足りない、リクエストと対応しない）は破棄し、返信しない。
- 通知は、現在の登録と `subscription_id` が合うものだけを受け取る。イベント番号の欠落を見つけたら、新しい `subscription_id` で登録し直す（コールバックには、`gap=True` の通知の後に、`resync=True` の新しい基準が届く）。
- `subscription_id` は登録のたびに新しい値にする。最初の値は乱数。
- 既知のレスポンスの後ろに付いた未知の末尾フィールドは読み飛ばす。知らない機能番号のチャンネルは `function` が `None` になる（一覧での位置は数える）。
- 非公式の機能番号（`0x3E00`–`0x3EFF`）は、その接続で `model_id` を確かめてから `register_functions(model_id, 定義)` で登録したものだけを解釈する。

## 自動では行わないこと

- **`ERROR(DEVICE_RESET)` からの復旧**: `connection.reset_detected` が `True` になり、`on_device_reset` を呼びます。`recover()` は使う側が呼びます。出力（`WRITE`）は自動では再開しません。
- **再起動の検出のための定期的な読み取り**: 通知登録だけを維持して `KEEPALIVE` しか送っていないと、デバイスの再起動に気付けません（規格書 5.17）。使う側が `read()` か `poll_channel_status()` を定期的に呼びます。
- **`tick()` の呼び出し**（上記）。2 秒を超えて送信が空いた場合は、`tick()` がそれに気付き、手元の出力と通知登録の記録を消して `on_link_lost` を呼びます。
- **MIDI ポートの開閉、機器の抜き差しの検出**: 使う側が行い、取り外した接続では `connection.close()` を呼びます。

## 模擬デバイス

`SimulatedDevice` は、規格書 5.14.2 のエラーの判定順、割り当て先の状態（箇条 7）、通信途絶の監視（箇条 8）、`PENDING` と処理の取り消し、通知登録を実装しています。試験からは次のように操作できます。

```python
device.set_value('BUTTON', 1, 1)            # 値を変える（登録中なら INPUT_EVENT を送る）
device.channel('TEMP', 0).present = False   # センサーを抜く（NOT_PRESENT）
device.set_channels([...])                  # チャンネル一覧を変える（更新番号が進む）
device.reboot()                             # 再起動
device.drop_events(2)                       # 次の通知 2 件を捨てる（欠落の試験）
device.port_state(3)                        # 'released' / 'input' / 'output'
device.output_value(3)                      # 最後に受理した WRITE の (function_id, 値)
```

`SimChannel(..., delay=0.5)` のように `delay` を 0.1 秒より大きくすると、そのチャンネルへのリクエストに `PENDING` を返します。`wait` は残りの処理時間で、ms の整数でなければ切り上げます（`wait` の中に次の応答が出るように）。

時間のかかるチャンネルへの `INPUT_SUBSCRIBE` が処理中のときに、同じチャンネルへの `INPUT_UNSUBSCRIBE` が届くと、登録が終わるのを待ってから解除します（規格書 5.17「同じチャンネルへの登録と解除は、受信順に処理します」）。登録の正常レスポンス、解除の正常レスポンスの順に返し、そのあと通知は出ません。待ちが 0.1 秒を超えるときは、解除にも `PENDING` を返します。待っている間に登録が `WRITE`・`PORT_RELEASE`・通信途絶で取り消されたときは、解除は取り消さず、もとの時刻に成功で応答します。

`set_channels()` で消えたチャンネルに処理中のリクエストがあれば、`ERROR(CANCELLED)` を返します。同じ `port` にほかのチャンネルが残るときは、その `port` の状態（入力・出力）と出力の値は変えません。`port` ごと消えたときは、解放状態に戻します。

通信途絶（2 秒）は、`tick()` のときと、メッセージを受けたときの両方で判定します。`tick()` を呼ばずに 2 秒を超えて空いた場合も、次のリクエストを扱う前に、出力の解放と通知登録の解除を行います。

## ライセンス

Apache License 2.0 です。全文は `LICENSE` にあります。
