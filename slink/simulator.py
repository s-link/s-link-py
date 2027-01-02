"""試験用のシミュレーター（規格どおりに応答する模擬のデバイス）。

実機のかわりに Connection の相手になる。MIDI も実時間も使わない。

    clock = ManualClock()
    device = SimulatedDevice(clock, [SimChannel('TEMP', 0, exponent=-2, value=2350)])
    output, input = loopback(device)
    connection = Connection(output, input, clock)
    clock.add_listener(device.tick)
    clock.add_listener(connection.tick)
"""

import math

from . import functions as ftable
from . import messages as m
from .codec import decode_int
from .constants import (DEVICE_LINK_TIMEOUT, DEVICE_ONLY_COMMANDS,
                        DEVICE_RESPONSE_LIMIT, FLAG_OUTPUT,
                        FUNCTION_TABLE_REVISION, NO_FUNCTION, NO_PORT,
                        REQUEST_COMMANDS, VERSION_MINOR, ChannelStatus, Command,
                        ErrorCode)
from .framing import SysExReassembler
from .transport import MidiInput, MidiOutput

_U28_MODULO = 1 << 28
_U42_MODULO = 1 << 42
_RGB = 0x100B
_TIME_EPSILON = 1e-9             # 秒。時刻の比較で見のがす、浮動小数点の誤差

RELEASED, INPUT, OUTPUT = 'released', 'input', 'output'


class SimChannel:
    """模擬のデバイスが持つチャンネル 1 つ。

    function     機能（識別子、機能番号、FunctionDef のどれか）
    port         割り当て先の番号
    flags        省略すると、機能表の access から bit0 だけを決める
    value        READ で返す値（送受信する整数。欄が複数なら辞書か並び）。
                 None なら、測定値がまだない（MEASURE_FAILED）
    present      False なら、センサーが未接続（NOT_PRESENT）
    measure_failed  True なら MEASURE_FAILED
    disabled     True なら、現在の構成で無効（CHANNEL_DISABLED）
    busy         True なら BUSY
    status       CHANNEL_STATUS で返す利用状況。省略すると present / disabled から決める
    electrical   CHANNEL_ELECTRICAL で返す項目の辞書
    delay        処理にかかる時間（秒）。0.1 を超えると PENDING を返す
    led_count    RGB の LED の数
    """

    def __init__(self, function, port, *, flags=None, bits=0, reference_mv=0,
                 exponent=0, value=None, present=True, measure_failed=False,
                 disabled=False, busy=False, status=None, electrical=None,
                 delay=0.0, led_count=1):
        self.function = ftable.get(function)
        self.function_id = (self.function.function_id if self.function is not None
                            else ftable.function_id_of(function))
        self.port = port
        if flags is None:
            flags = FLAG_OUTPUT if (self.function and self.function.is_output) else 0
        self.flags = flags
        self.bits = bits
        self.reference_mv = reference_mv
        self.exponent = exponent
        self.value = self._normalize(value)
        self.present = present
        self.measure_failed = measure_failed
        self.disabled = disabled
        self.busy = busy
        self.status = status
        self.electrical = dict(electrical or {})
        self.delay = delay
        self.led_count = led_count

    def _normalize(self, value):
        if value is None or self.function is None:
            return value
        return self.function._as_mapping(value)

    @property
    def is_output(self):
        if self.function is not None:
            return self.function.is_output
        return bool(self.flags & FLAG_OUTPUT)

    @property
    def descriptor(self):
        return m.ChannelDescriptor(self.function_id, self.port, self.flags,
                                   self.bits, self.reference_mv, self.exponent)

    def encoded_value(self):
        if self.function is None:
            return bytes(self.value)
        return self.function.encode_raw(self.value)


class _Operation:
    """受け付けて、まだ最終の応答を返していないリクエスト。

    kind は 'read' / 'subscribe' / 'write' と、処理中の登録が終わるのを待っている
    'unsubscribe'。'unsubscribe' は、WRITE・PORT_RELEASE・通信途絶でも取り消さない
    （登録が取り消されたら、「一致する登録がない」成功として終わる）。
    """

    def __init__(self, kind, command, transaction_id, channel, done_at, extra=None):
        self.kind = kind
        self.command = command
        self.transaction_id = transaction_id
        self.channel = channel
        self.done_at = done_at
        self.next_pending_at = None
        self.extra = extra


class SimulatedDevice:
    """模擬のデバイス。

    receive(data)  ホストから届いたバイト列を渡す
    tick()         時刻の経過を処理する（通信途絶の監視、処理中のリクエストの完了）
    connect(fn)    デバイスが送るバイト列の届け先を決める
    sent           デバイスが送ったメッセージ（bytes）の記録
    """

    def __init__(self, clock, channels=(), *, model_id='com.example.simulator',
                 device_id='SIM-0001', firmware_version='0.0.0', port_names=None,
                 unimplemented=(), version_minor=VERSION_MINOR,
                 function_table_revision=FUNCTION_TABLE_REVISION,
                 max_descriptors=None, max_subscriptions=8, pending_wait_ms=None):
        self.clock = clock
        self.channels = list(channels)
        self.model_id = model_id
        self.device_id = device_id
        self.firmware_version = firmware_version
        self.port_names = dict(port_names or {})
        self.unimplemented = {Command[c] if isinstance(c, str) else Command(c)
                              for c in unimplemented}
        self.version_minor = version_minor
        self.function_table_revision = function_table_revision
        self.max_descriptors = max_descriptors or m.max_descriptors()
        self.max_subscriptions = max_subscriptions
        self.pending_wait_ms = pending_wait_ms
        self.time_offset_us = 0      # device_time に足す値（周回の試験用）
        self.sent = []
        self._sender = None
        self._reassembler = SysExReassembler()
        self._drop_events = 0
        self._boot()

    def _boot(self):
        self._boot_time = self.clock.now()
        self.capability_served = False
        self.capability_revision = 0
        self._states = {}            # port → INPUT / OUTPUT（なければ解放状態）
        self._outputs = {}           # port → (function_id, 最後に受理した値)
        self._subscriptions = {}     # (function_id, port) → [subscription_id, event_number]
        self._operations = []
        self._last_request = None    # 形式の整ったリクエストを最後に受信した時刻
        self._reassembler.reset()

    # ------------------------------------------------------------ 試験からの操作

    def connect(self, sender):
        self._sender = sender

    def reboot(self):
        """再起動する。状態をすべて初期化し、処理中のリクエストには応答しない。"""
        self._boot()

    def channel(self, function, port):
        fid = ftable.function_id_of(function)
        for channel in self.channels:
            if channel.function_id == fid and channel.port == port:
                return channel
        raise LookupError('チャンネルがない')

    def port_state(self, port):
        """割り当て先の状態（'released' / 'input' / 'output'）。"""
        return self._states.get(port, RELEASED)

    def output_value(self, port):
        """最後に受理した WRITE の (function_id, 値)。出力状態でなければ None。"""
        return self._outputs.get(port)

    def subscription_ids(self):
        """有効な通知登録の {(function_id, port): subscription_id}。"""
        return {key: entry[0] for key, entry in self._subscriptions.items()}

    def set_value(self, function, port, value):
        """入力チャンネルの値を変える。通知登録中で値が変われば INPUT_EVENT を送る。"""
        channel = self.channel(function, port)
        old = channel.value
        channel.value = channel._normalize(value)
        entry = self._subscriptions.get((channel.function_id, port))
        if (entry is None or channel.value == old or channel.value is None
                or not channel.present or channel.measure_failed):
            return
        entry[1] = (entry[1] + 1) % _U28_MODULO
        if self._drop_events > 0:
            self._drop_events -= 1
            return
        self._send(m.build_input_event(entry[0], entry[1], channel.function_id, port,
                                       self.device_time(), channel.value['value']))

    def drop_events(self, count):
        """これから発生する通知を count 件、送らずに捨てる（欠落の試験用）。"""
        self._drop_events = count

    def set_channels(self, channels):
        """チャンネル一覧を変える（拡張モジュールの着脱）。更新番号を 1 進める。

        消えたチャンネルで処理中のリクエストには ERROR(CANCELLED) を返し、その
        通知登録を破棄する（7.1）。port ごと消えたときは、その port を解放状態に戻す。
        同じ port にほかのチャンネルが残るときは、port の状態と出力は変えない。
        """
        new_channels = list(channels)
        new_ports = {c.port for c in new_channels}
        new_keys = {(c.function_id, c.port) for c in new_channels}
        self._cancel_operations(
            where=lambda op: (op.channel.function_id, op.channel.port) not in new_keys)
        for port in {c.port for c in self.channels} - new_ports:
            self._states.pop(port, None)
            self._outputs.pop(port, None)
        for key in list(self._subscriptions):
            if key not in new_keys:
                del self._subscriptions[key]
        self.channels = new_channels
        self.capability_revision = (self.capability_revision + 1) & 0x3FFF

    def device_time(self):
        """デバイス時刻（起動後の µs、U42 で周回）。"""
        micros = int(round((self.clock.now() - self._boot_time) * 1000000))
        return (micros + self.time_offset_us) % _U42_MODULO

    # ------------------------------------------------------------ 送受信

    def _send(self, data):
        self.sent.append(data)
        if self._sender is not None:
            self._sender(data)

    def _error(self, transaction_id, command, function_id, port, code):
        self._send(m.build_error(transaction_id, command, function_id, port, code))

    def receive(self, data):
        for received in self._reassembler.feed(data):
            self._handle(received)

    def _handle(self, received):
        command, payload = received.command, received.payload
        # 箇条 8: 前のリクエストから 2 秒を過ぎていれば、tick() が呼ばれていなくても、
        # このメッセージを扱う前に途絶の処理をする
        self._check_link(self.clock.now())
        if not received.ok:
            # 5.14.1。リクエストで、transaction_id を読み取れたときだけ BAD_REQUEST を返す。
            # 通信途絶の監視時間は更新しない
            if command in DEVICE_ONLY_COMMANDS or len(payload) < 2:
                return
            if received.actual_length < 2:
                return
            # 長さが不正なメッセージでは、transaction_id より後ろの byte を解釈しない
            self._error(decode_int('U14', payload), command, NO_FUNCTION, NO_PORT,
                        ErrorCode.BAD_REQUEST)
            return

        # 5.14.2 の 1: デバイス送信専用のコマンドと、短すぎるメッセージは破棄
        if command in DEVICE_ONLY_COMMANDS or len(payload) < 2:
            return
        self._last_request = self.clock.now()   # 箇条 8: 形式の整ったリクエスト
        tid = decode_int('U14', payload)

        # 2: 未対応のコマンド
        if command not in REQUEST_COMMANDS or command in self.unimplemented:
            self._error(tid, command, NO_FUNCTION, NO_PORT,
                        ErrorCode.UNSUPPORTED_COMMAND)
            return
        command = Command(command)
        function_id, port = self._error_fields(command, payload)

        # 3: 形式が不正（必須フィールドが足りない）。定義より長いリクエストは、
        # 後ろの byte を読み飛ばして処理する。WRITE の値の長さは、あとで判定する
        required = m.REQUEST_PAYLOAD_LENGTH[command]
        if len(payload) < required:
            self._error(tid, command, function_id, port, ErrorCode.BAD_REQUEST)
            return

        # 4: CAPABILITY(index=0) に正常レスポンスを返す前
        if not self.capability_served and command in (
                Command.READ, Command.WRITE, Command.PORT_RELEASE,
                Command.INPUT_SUBSCRIBE, Command.CHANNEL_STATUS):
            self._error(tid, command, function_id, port, ErrorCode.DEVICE_RESET)
            return

        code = self._HANDLERS[command](self, tid, payload, function_id, port)
        if code is not None:
            self._error(tid, command, function_id, port, code)

    def _error_fields(self, command, payload):
        if command not in REQUEST_COMMANDS or command in self.unimplemented:
            return NO_FUNCTION, NO_PORT
        return m.error_fields_from_request(command, payload)

    # ------------------------------------------------------------ 判定の部品

    def _lookup(self, function_id, port):
        """5.14.2 の 5 と 6。(チャンネル, エラーコード) を返す。"""
        same_function = [c for c in self.channels if c.function_id == function_id]
        if not same_function:
            return None, ErrorCode.UNSUPPORTED_FUNCTION_ID
        for channel in same_function:
            if channel.port == port:
                return channel, None
        return None, ErrorCode.BAD_PORT

    def _has_port(self, port):
        return any(c.port == port for c in self.channels)

    def _cancel_operations(self, port=None, kinds=('read', 'subscribe', 'write'),
                           where=None):
        """処理中のリクエストを取り消し、元の transaction_id で ERROR(CANCELLED) を返す。

        port を渡すと、その割り当て先のものだけ。where（_Operation を受けて真偽を返す
        関数）を渡すと、それが真のものだけ。
        """
        keep = []
        for op in self._operations:
            if ((port is None or op.channel.port == port) and op.kind in kinds
                    and (where is None or where(op))):
                self._error(op.transaction_id, op.command, op.channel.function_id,
                            op.channel.port, ErrorCode.CANCELLED)
            else:
                keep.append(op)
        self._operations = keep

    def _drop_subscriptions(self, port):
        for key in [k for k in self._subscriptions if k[1] == port]:
            del self._subscriptions[key]

    def _start_slow(self, kind, command, tid, channel, extra=None):
        """100 ms を超える処理。PENDING を返して受け付ける（5.15）。"""
        op = _Operation(kind, command, tid, channel,
                        self.clock.now() + channel.delay, extra)
        self._operations.append(op)
        self._send_pending(op)

    def _send_pending(self, op):
        now = self.clock.now()
        # 5.15: PENDING を送ってから wait ms 以内に次の応答を送る。残りの処理時間が
        # ms の整数でなければ切り上げる（浮動小数点の誤差で 1 ms 増えないようにする）
        remaining_ms = max(0, math.ceil((op.done_at - now - _TIME_EPSILON) * 1000))
        wait_ms = min(remaining_ms, self.pending_wait_ms or 16383, 16383)
        if wait_ms < remaining_ms:
            op.next_pending_at = now + wait_ms / 1000.0
        else:
            op.next_pending_at = None
        self._send(m.build_pending(op.transaction_id, op.command,
                                   op.channel.function_id, op.channel.port, wait_ms))

    # ------------------------------------------------------------ コマンド

    def _hello(self, tid, payload, function_id, port):
        self._send(m.build_hello_response(tid, self.version_minor,
                                          self.function_table_revision))

    def _model_id(self, tid, payload, function_id, port):
        self._send(m.build_string_response(Command.MODEL_ID, tid, self.model_id))

    def _device_id(self, tid, payload, function_id, port):
        self._send(m.build_string_response(Command.DEVICE_ID, tid, self.device_id))

    def _firmware_version(self, tid, payload, function_id, port):
        self._send(m.build_string_response(Command.FIRMWARE_VERSION, tid,
                                           self.firmware_version))

    def _capability(self, tid, payload, function_id, port):
        index = payload[2]
        total = len(self.channels)
        if index >= total and not (total == 0 and index == 0):
            return ErrorCode.BAD_REQUEST
        chosen = self.channels[index:index + self.max_descriptors]
        self._send(m.build_capability_response(
            tid, total, index, [c.descriptor for c in chosen]))
        if index == 0:
            self.capability_served = True

    def _channel_status(self, tid, payload, function_id, port):
        statuses = []
        for channel in self.channels:
            if channel.status is not None:
                statuses.append(int(channel.status))
            elif channel.disabled:
                statuses.append(ChannelStatus.DISABLED)
            elif channel.present:
                statuses.append(ChannelStatus.AVAILABLE)
            else:
                statuses.append(ChannelStatus.NOT_CONNECTED)
        self._send(m.build_channel_status_response(
            tid, self.capability_revision, statuses))

    def _channel_electrical(self, tid, payload, function_id, port):
        channel, code = self._lookup(function_id, port)
        if code is not None:
            return code
        self._send(m.build_channel_electrical_response(
            tid, function_id, port, channel.electrical))

    def _port_name(self, tid, payload, function_id, port):
        if not self._has_port(port):
            return ErrorCode.BAD_PORT
        self._send(m.build_port_name_response(tid, port,
                                              self.port_names.get(port, '')))

    def _keepalive(self, tid, payload, function_id, port):
        self._send(m.build_keepalive_response(tid))

    def _input_checks(self, channel, port):
        """READ と INPUT_SUBSCRIBE に共通の、判定順 8〜10 の一部。"""
        if self.port_state(port) == OUTPUT:
            return ErrorCode.ROLE_CONFLICT
        if channel.disabled:
            return ErrorCode.CHANNEL_DISABLED
        if channel.busy:
            return ErrorCode.BUSY
        return None

    @staticmethod
    def _measure_error(channel):
        """判定順 11 と 12。"""
        if not channel.present:
            return ErrorCode.NOT_PRESENT
        if channel.value is None or channel.measure_failed:
            return ErrorCode.MEASURE_FAILED
        return None

    def _read(self, tid, payload, function_id, port):
        channel, code = self._lookup(function_id, port)
        if code is not None:
            return code
        if channel.is_output:
            return ErrorCode.BAD_REQUEST
        code = self._input_checks(channel, port)
        if code is not None:
            return code
        if channel.delay > DEVICE_RESPONSE_LIMIT:
            self._states[port] = INPUT
            self._start_slow('read', Command.READ, tid, channel)
            return None
        return self._finish_read(tid, channel)

    def _finish_read(self, tid, channel):
        code = self._measure_error(channel)
        if code is not None:
            return code
        self._states[channel.port] = INPUT
        self._send(m.build_read_response(tid, channel.function_id, channel.port,
                                         channel.encoded_value()))

    def _input_subscribe(self, tid, payload, function_id, port):
        subscription_id = decode_int('U42', payload, 5)
        channel, code = self._lookup(function_id, port)
        if code is not None:
            return code
        if channel.function is None or not channel.function.subscribable:
            return ErrorCode.BAD_REQUEST
        code = self._input_checks(channel, port)
        if code is not None:
            return code
        key = (function_id, port)
        if key not in self._subscriptions \
                and len(self._subscriptions) >= self.max_subscriptions:
            return ErrorCode.BUSY
        if channel.delay > DEVICE_RESPONSE_LIMIT:
            self._states[port] = INPUT
            self._start_slow('subscribe', Command.INPUT_SUBSCRIBE, tid, channel,
                             subscription_id)
            return None
        return self._finish_subscribe(tid, channel, subscription_id)

    def _finish_subscribe(self, tid, channel, subscription_id):
        code = self._measure_error(channel)
        if code is not None:
            return code
        self._states[channel.port] = INPUT
        # 同じ (function_id, port) の古い登録は、新しい登録に置き換わる
        self._subscriptions[(channel.function_id, channel.port)] = [subscription_id, 0]
        self._send(m.build_input_subscribe_response(
            tid, channel.function_id, channel.port, subscription_id, 0,
            self.device_time(), channel.value['value']))

    def _input_unsubscribe(self, tid, payload, function_id, port):
        subscription_id = decode_int('U42', payload, 5)
        # 5.17: 同じチャンネルへの登録と解除は、受信順に処理する。先に受け付けた登録
        # （と、それを待っている解除）が処理中なら、それが終わってから解除する。
        # 解除は 7.1 の「取り消す処理」に入っていないので、登録を取り消さない
        earlier = [op for op in self._operations
                   if op.kind in ('subscribe', 'unsubscribe')
                   and (op.channel.function_id, op.channel.port) == (function_id, port)]
        if earlier:
            now = self.clock.now()
            op = _Operation('unsubscribe', Command.INPUT_UNSUBSCRIBE, tid,
                            earlier[-1].channel, max(o.done_at for o in earlier),
                            subscription_id)
            self._operations.append(op)
            # 100 ms 以内に最終の応答を返せないときだけ、PENDING を返す（5.15）
            if op.done_at - now > DEVICE_RESPONSE_LIMIT + _TIME_EPSILON:
                self._send_pending(op)
            return None
        self._finish_unsubscribe(tid, function_id, port, subscription_id)

    def _finish_unsubscribe(self, tid, function_id, port, subscription_id):
        entry = self._subscriptions.get((function_id, port))
        if entry is not None and entry[0] == subscription_id:
            del self._subscriptions[(function_id, port)]
        self._send(m.build_input_unsubscribe_response(tid, function_id, port,
                                                      subscription_id))

    def _write(self, tid, payload, function_id, port):
        channel, code = self._lookup(function_id, port)
        if code is not None:
            return code
        if not channel.is_output:
            return ErrorCode.BAD_REQUEST
        data = payload[5:]
        if channel.function is not None:
            definition = channel.function
            if len(data) != definition.value_size:
                return ErrorCode.BAD_REQUEST
            value = definition.decode_raw(data)
            try:
                definition.check_write(value, channel.flags, channel.exponent)
            except ftable.ValueRangeError:
                return ErrorCode.BAD_REQUEST
            if definition.function_id == _RGB and value['index'] >= channel.led_count:
                return ErrorCode.BAD_REQUEST
        else:
            value = bytes(data)
        if channel.disabled:
            return ErrorCode.CHANNEL_DISABLED
        if channel.busy:
            return ErrorCode.BUSY
        # 受け付ける。同じ割り当て先の処理中のリクエストを取り消してから応答する（7.1）
        self._cancel_operations(port)
        self._drop_subscriptions(port)
        self._states[port] = OUTPUT
        self._outputs[port] = (function_id, value)
        if channel.delay > DEVICE_RESPONSE_LIMIT:
            self._start_slow('write', Command.WRITE, tid, channel)
        else:
            self._send(m.build_ack(tid, Command.WRITE, function_id, port))

    def _port_release(self, tid, payload, function_id, port):
        if not self._has_port(port):
            return ErrorCode.BAD_PORT
        self._cancel_operations(port)
        self._drop_subscriptions(port)
        self._states.pop(port, None)
        self._outputs.pop(port, None)
        self._send(m.build_ack(tid, Command.PORT_RELEASE, NO_FUNCTION, port))

    _HANDLERS = {
        Command.HELLO: _hello,
        Command.MODEL_ID: _model_id,
        Command.DEVICE_ID: _device_id,
        Command.FIRMWARE_VERSION: _firmware_version,
        Command.CAPABILITY: _capability,
        Command.CHANNEL_STATUS: _channel_status,
        Command.CHANNEL_ELECTRICAL: _channel_electrical,
        Command.PORT_NAME: _port_name,
        Command.KEEPALIVE: _keepalive,
        Command.READ: _read,
        Command.INPUT_SUBSCRIBE: _input_subscribe,
        Command.INPUT_UNSUBSCRIBE: _input_unsubscribe,
        Command.WRITE: _write,
        Command.PORT_RELEASE: _port_release,
    }

    # ------------------------------------------------------------ 時間

    def tick(self):
        now = self.clock.now()
        self._check_link(now)

        for op in list(self._operations):
            if op not in self._operations:
                continue
            if now >= op.done_at:
                self._operations.remove(op)
                self._complete(op)
            elif op.next_pending_at is not None \
                    and now >= op.next_pending_at - _TIME_EPSILON:
                # 前の PENDING の wait が切れる時刻。足し算の誤差で 1 回分おくれないように、
                # わずかに手前から送る
                self._send_pending(op)

    def _check_link(self, now):
        """箇条 8: 形式の整ったリクエストを最後に受信してから 2 秒が過ぎていたら、
        出力を解放し、通知登録を解除し、処理中のリクエストを取り消す。"""
        if self._last_request is None \
                or now - self._last_request <= DEVICE_LINK_TIMEOUT:
            return
        self._last_request = None
        for port in [p for p, s in self._states.items() if s == OUTPUT]:
            del self._states[port]
            self._outputs.pop(port, None)
        self._subscriptions.clear()
        self._cancel_operations()

    def _complete(self, op):
        channel = op.channel
        code = None
        if op.kind == 'read':
            code = self._finish_read(op.transaction_id, channel)
        elif op.kind == 'subscribe':
            code = self._finish_subscribe(op.transaction_id, channel, op.extra)
        elif op.kind == 'unsubscribe':
            self._finish_unsubscribe(op.transaction_id, channel.function_id,
                                     channel.port, op.extra)
        else:
            self._send(m.build_ack(op.transaction_id, Command.WRITE,
                                   channel.function_id, channel.port))
        if code is not None:
            self._error(op.transaction_id, op.command, channel.function_id,
                        channel.port, code)


# ---------------------------------------------------------------- つなぎ

class LoopbackOutput(MidiOutput):
    """ホストの MIDI 出力ポートの代わり。送ったバイト列を模擬のデバイスに渡す。"""

    def __init__(self, device):
        self.device = device
        self.sent = []

    def send(self, data):
        self.sent.append(bytes(data))
        self.device.receive(data)


class LoopbackInput(MidiInput):
    """ホストの MIDI 入力ポートの代わり。模擬のデバイスが送ったバイト列を受け取る。"""

    def __init__(self, device):
        self.device = device

    def set_callback(self, callback):
        self.device.connect(callback)


def loopback(device):
    """模擬のデバイスにつながる (MidiOutput, MidiInput) の組を返す。"""
    return LoopbackOutput(device), LoopbackInput(device)
