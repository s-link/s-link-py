"""ホスト側の通信手順（規格書 箇条 5、8、9 がホストに課す義務）。

- Connection   1 台のデバイスとの接続。リクエストと応答の対応付け、期限、
               transaction_id の採番、維持送信、通知登録、チャンネル一覧の取得
- discover()   HELLO で MIDI 出力ポートと入力ポートを対応付ける（5.4）

Connection は、送信（MidiOutput.send）・受信（feed）・時刻の経過（tick）で動く。
自分ではスレッドもタイマーも持たない。使う側が tick() を定期的に呼ぶ。
"""

import random
import threading
from collections import namedtuple

from . import functions as ftable
from . import messages as m
from .codec import CodecError, encode_int
from .constants import (ACK_COMMANDS, DESCRIPTOR_BYTES, DEVICE_LINK_TIMEOUT,
                        HELLO_ATTEMPTS, HELLO_TIMEOUT, MAX_TRANSACTION_ID,
                        TRANSACTION_REUSE_DELAY, UNOFFICIAL_FUNCTION_FIRST,
                        UNOFFICIAL_FUNCTION_LAST, VERSION_MINOR, ChannelStatus,
                        Command, ErrorCode, command_name, error_name)
from .framing import SysExReassembler
from .transport import SystemClock

_U28_MODULO = 1 << 28
_U42_MODULO = 1 << 42


# ---------------------------------------------------------------- 例外

class SLinkError(Exception):
    """このライブラリの例外の親。"""


class DeviceError(SLinkError):
    """デバイスが ERROR を返した。code はエラーコード、name はその名前。"""

    def __init__(self, message):
        self.response = message
        self.code = message.error_code
        self.name = error_name(self.code)
        self.request_command = message.request_command
        self.function_id = message.function_id
        self.port = message.port
        super().__init__('ERROR(%s) ← %s' % (self.name,
                                             command_name(self.request_command)))


class RequestTimeout(SLinkError):
    """期限までに応答がなかった。"""


class UnsupportedVersionError(SLinkError):
    """デバイスが、このライブラリの対応しない旧版（version_minor が小さい）。"""


class UnsupportedDescriptorError(SLinkError):
    """CAPABILITY の descriptor_bytes が、このライブラリの対応する長さ（8）でない。"""


class ChannelListChanged(SLinkError):
    """チャンネル一覧を読んでいる途中で、一覧が変わった。"""


class NoTransactionIdError(SLinkError):
    """使える transaction_id が残っていない。"""


class NotSentError(SLinkError):
    """リクエストを送らなかった（事前の確認で止めた）。"""


# ---------------------------------------------------------------- 採番

class TransactionIdAllocator:
    """transaction_id（U14）の採番（箇条 9 の 8・9・32）。

    前回使った値の次から探し、応答待ちの番号と再利用待ちの番号を飛ばす。
    探索（discover()）では、1 つの採番を複数の探索で共有するので、内部でロックする。
    """

    def __init__(self, first=1):
        self._lock = threading.Lock()
        self._next = first & MAX_TRANSACTION_ID
        self._busy = set()
        self._quarantine = {}   # 番号 → 再利用してよくなる時刻

    def allocate(self, now):
        with self._lock:
            for tid in [t for t, until in self._quarantine.items() if until <= now]:
                del self._quarantine[tid]
            for _ in range(MAX_TRANSACTION_ID + 1):
                tid = self._next
                self._next = (tid + 1) & MAX_TRANSACTION_ID
                if tid not in self._busy and tid not in self._quarantine:
                    self._busy.add(tid)
                    return tid
            raise NoTransactionIdError('transaction_id がすべて応答待ちか再利用待ち')

    def release(self, tid):
        """応答を受け取った番号を、すぐ使える状態に戻す。"""
        with self._lock:
            self._busy.discard(tid)

    def quarantine(self, tid, until):
        """期限切れの番号を、until（時刻）まで再利用待ちにする。"""
        with self._lock:
            self._busy.discard(tid)
            self._quarantine[tid] = until

    def copy(self):
        with self._lock:
            other = TransactionIdAllocator(self._next)
            other._busy = set(self._busy)
            other._quarantine = dict(self._quarantine)
        return other

    def _successor(self, tids, until):
        """次の番号だけを引きつぎ、tids を until まで再利用待ちにした新しい採番を返す。

        探索で確定した接続に渡す。ほかの探索が使っている番号は、引きつがない
        （接続ごとの管理になるので、飛ばす必要がない。5.4）。
        """
        with self._lock:
            other = TransactionIdAllocator(self._next)
        for tid in tids:
            other.quarantine(tid, until)
        return other


# discover() が既定で使う採番。探索をまたいで、探索中の番号と再利用待ちの番号を
# 覚えておく（5.4 の手順 1）
_DISCOVERY_TIDS = TransactionIdAllocator()


# ---------------------------------------------------------------- データ

HelloInfo = namedtuple('HelloInfo', 'version_minor function_table_revision')


class Request:
    """送ったリクエスト 1 件。応答か期限切れで done になる。"""

    def __init__(self, command, transaction_id, function_id, port, expect,
                 sent_at, deadline):
        self.command = command
        self.transaction_id = transaction_id
        self.function_id = function_id
        self.port = port
        self.expect = expect          # 応答で照合する欄（名前 → 値）
        self.sent_at = sent_at
        self.deadline = deadline
        self.pending_count = 0        # 受け取った PENDING の数
        self.done = False
        self.response = None          # 正常レスポンス（Message）
        self.error = None             # 失敗の理由（例外）
        self.context = None
        self.internal = False         # 維持送信の KEEPALIVE
        self._callbacks = []

    def add_done_callback(self, callback):
        """done になったときに callback(request) を呼ぶ。"""
        if self.done:
            callback(self)
        else:
            self._callbacks.append(callback)

    def result(self):
        """正常レスポンスを返す。失敗していたら、その例外を送出する。"""
        if not self.done:
            raise SLinkError('まだ応答がない')
        if self.error is not None:
            raise self.error
        return self.response

    def __repr__(self):
        state = 'done' if self.done else 'waiting'
        return 'Request(%s, transaction_id=%d, %s)' % (
            command_name(self.command), self.transaction_id, state)


class Channel:
    """チャンネル 1 つ。CAPABILITY のディスクリプターと、機能表の定義を合わせたもの。

    function は FunctionDef。ホストの知らない機能番号なら None（読み飛ばす）。
    status は CHANNEL_STATUS で得た利用状況（ChannelStatus）。取得していなければ None。
    """

    def __init__(self, index, descriptor, function):
        self.index = index
        self.descriptor = descriptor
        self.function = function
        self.status = None

    function_id = property(lambda self: self.descriptor.function_id)
    port = property(lambda self: self.descriptor.port)
    flags = property(lambda self: self.descriptor.flags)
    bits = property(lambda self: self.descriptor.bits)
    reference_mv = property(lambda self: self.descriptor.reference_mv)
    exponent = property(lambda self: self.descriptor.exponent)
    placement = property(lambda self: self.descriptor.placement)

    @property
    def is_output(self):
        """出力チャンネルか。機能表にある機能では、機能表の access を正とする（6.3）。"""
        if self.function is not None:
            return self.function.is_output
        return self.descriptor.is_output

    @property
    def name(self):
        if self.function is not None:
            return self.function.name
        return '0x%04X' % self.function_id

    def __repr__(self):
        return 'Channel(%s, port=%d)' % (self.name, self.port)


class Reading:
    """READ の結果。

    data    値のバイト列（そのまま）
    raw     欄の名前 → 送受信した整数。ホストの知らない機能では None
    values  欄の名前 → 物理量（exponent を適用済み）。知らない機能では None
    """

    def __init__(self, channel, data):
        self.channel = channel
        self.function = channel.function
        self.data = data
        if self.function is None:
            self.raw = None
            self.values = None
        else:
            self.raw = self.function.decode_raw(data)
            self.values = self.function.to_physical(self.raw, channel.exponent)

    @property
    def value(self):
        """欄が 1 つの機能の値。欄が複数ある機能では values を使う。"""
        if self.values is None:
            raise SLinkError('知らない機能番号の値は data（バイト列）で読む')
        if len(self.values) != 1:
            raise SLinkError('%s の値は複数の欄を持つ。values を使う' % self.function.name)
        return next(iter(self.values.values()))

    @property
    def unit(self):
        return self.function.unit if self.function is not None else None

    @property
    def millivolts(self):
        """kind が adc の値を、ADC 入力の電圧（mV）に直す。換算できなければ None。"""
        if self.function is None or self.function.kind != 'adc':
            return None
        return ftable.adc_to_millivolts(self.value, self.channel.bits,
                                        self.channel.reference_mv)

    def __repr__(self):
        return 'Reading(%s, %r)' % (self.channel.name, self.values or self.data)


InputEvent = namedtuple('InputEvent',
                        'value device_time event_number elapsed_us gap resync')
InputEvent.__doc__ = """通知 1 件。

value         変化後の値（登録・再登録の応答では、そのときの現在値）
device_time   デバイス時刻（µs）
event_number  イベント番号。登録・再登録の応答では 0
elapsed_us    同じ登録の前の時刻からの経過時間（µs）。基準を取り直したときは None
gap           True なら、この通知の前に欠落があった
resync        True なら、通知ではなく、再登録の応答で得た新しい基準
"""


class Subscription:
    """通知登録 1 件。

    再登録（欠落の検出、デバイスの再起動からの復旧）では、同じオブジェクトのまま
    subscription_id が新しい値に変わる。
    """

    def __init__(self, function_id, port, callback):
        self.function_id = function_id
        self.port = port
        self.callback = callback
        self.subscription_id = None
        self.event_number = None
        self.value = None
        self.device_time = None
        self.active = False
        self.end_reason = None   # 'unsubscribed' / 'write' / 'port_release' / 'replaced'
        #                          / 'device_reset' / 'link_lost' / 'resubscribe_failed'
        self.error = None
        self.missed_count = 0    # 欠落を検出した回数
        self._renewing = False

    def __repr__(self):
        return 'Subscription(0x%04X, port=%d, active=%r)' % (
            self.function_id, self.port, self.active)


# ---------------------------------------------------------------- 接続

class Connection:
    """1 台のデバイスとの接続。

    output   MidiOutput（send(data) を持つ）
    input    MidiInput（set_callback(callback) を持つ）。None なら、受信した
             バイト列を自分で feed() に渡す
    clock    now() と sleep(seconds) を持つ時計。省略すると実時間

    response_timeout    リクエストを送ってから最初の応答を待つ時間（秒）
    pending_margin      PENDING の wait に足す余裕（秒）
    keepalive_interval  維持中に、前回の送信からこの時間が過ぎたら KEEPALIVE を送る（秒）
    first_subscription_id  最初の subscription_id。省略すると乱数
    """

    def __init__(self, output, input=None, clock=None, *, response_timeout=0.5,
                 pending_margin=0.05, keepalive_interval=0.5,
                 tid_allocator=None, first_subscription_id=None,
                 poll_interval=0.001):
        if not 0 < keepalive_interval < 1.0:
            raise ValueError('keepalive_interval は 0 より大きく 1 秒より小さくする')
        self.output = output
        self.input = input
        self.clock = clock if clock is not None else SystemClock()
        self.response_timeout = response_timeout
        self.pending_margin = pending_margin
        self.keepalive_interval = keepalive_interval
        self.poll_interval = poll_interval

        self.hello_info = None        # HELLO の応答（HelloInfo）
        self.model_id = None
        self.device_id = None
        self.firmware_version = None
        self.channels = None          # Channel のリスト。未取得なら None
        self.capability_revision = None   # CHANNEL_STATUS 未対応の機器では None
        self.reset_detected = False   # ERROR(DEVICE_RESET) を受けて、まだ復旧していない
        self.on_device_reset = None   # 引数なしで呼ぶ
        self.on_link_lost = None      # 維持送信が 2 秒を超えて空いたときに、引数なしで呼ぶ
        self.stats = {'discarded': 0, 'timeouts': 0, 'keepalives': 0,
                      'keepalive_failures': 0, 'events_ignored': 0}
        self.discard_log = []         # (理由, Received か Message)。直近 50 件

        self._lock = threading.RLock()
        self._reassembler = SysExReassembler()
        self._tids = tid_allocator if tid_allocator is not None else TransactionIdAllocator()
        self._pending = {}            # transaction_id → Request
        self._last_send = None        # 最後にリクエストを送れた時刻
        self._send_count = 0          # 送れたリクエストの数
        self._outputs = set()         # 出力状態にした（と考えられる）port
        self._subscriptions = {}      # (function_id, port) → Subscription
        self._to_restore = []         # 再起動で消えた通知登録
        self._port_names = {}
        self._functions = dict(ftable.FUNCTIONS)
        if first_subscription_id is None:
            first_subscription_id = random.SystemRandom().getrandbits(42)
        self._next_subscription_id = first_subscription_id % _U42_MODULO
        self._version_too_old = False
        if input is not None:
            input.set_callback(self.feed)

    # ------------------------------------------------------------ 状態

    @property
    def output_ports(self):
        """出力を維持している port の集合。"""
        return frozenset(self._outputs)

    @property
    def subscriptions(self):
        """有効な通知登録のリスト。"""
        return list(self._subscriptions.values())

    @property
    def pending_requests(self):
        """応答待ちのリクエストのリスト。"""
        return list(self._pending.values())

    @property
    def maintaining(self):
        """維持送信が要る状態か（箇条 8）。"""
        return bool(self._outputs or self._subscriptions
                    or any(r.pending_count and not r.internal
                           for r in self._pending.values()))

    def close(self):
        """接続を終える（取り外しなど）。応答待ちと通知登録を終了し、受信途中のデータを捨てる。"""
        with self._lock:
            if self.input is not None:
                self.input.set_callback(None)
            self._reassembler.reset()
            for request in list(self._pending.values()):
                self._finish(request, error=SLinkError('接続を閉じた'))
            self._end_all_subscriptions('closed')
            self._outputs.clear()

    # ------------------------------------------------------------ 送信

    def send_request(self, command, body=b'', *, function_id=None, port=None,
                     expect=None, internal=False):
        """リクエストを送り、Request を返す（待たない）。

        body は transaction_id の後ろに続くバイト列。transaction_id は自動で付ける。
        """
        with self._lock:
            if self._version_too_old and command != Command.HELLO:
                raise UnsupportedVersionError(
                    'version_minor %d の機器には対応していないので、リクエストを送らない'
                    % self.hello_info.version_minor)
            now = self.clock.now()
            tid = self._tids.allocate(now)
            try:
                data = m.build_request(command, tid, body)
            except Exception:
                self._tids.release(tid)
                raise
            request = Request(command, tid, function_id, port, expect or {},
                              now, now + self.response_timeout)
            request.internal = internal
            self._pending[tid] = request
            # 「前回の送信時刻」（箇条 8）は、送れたときだけ進める。先に進めておくのは、
            # 送信の中で応答が届き、そこから次のリクエストを送る場合があるため
            previous, sends = self._last_send, self._send_count
            self._last_send = now
            try:
                self.output.send(data)
            except Exception:
                self._pending.pop(tid, None)
                self._tids.release(tid)
                if self._send_count == sends:
                    # 送れなかった。維持送信の間隔は、最後に送れた時刻から数える
                    self._last_send = previous
                raise
            self._send_count += 1
            return request

    def request_hello(self):
        return self.send_request(Command.HELLO)

    def request_model_id(self):
        return self.send_request(Command.MODEL_ID)

    def request_device_id(self):
        return self.send_request(Command.DEVICE_ID)

    def request_firmware_version(self):
        return self.send_request(Command.FIRMWARE_VERSION)

    def request_capability(self, index=0):
        return self.send_request(Command.CAPABILITY, encode_int('U7', index),
                                 expect={'index': index})

    def request_channel_status(self):
        return self.send_request(Command.CHANNEL_STATUS)

    def request_channel_electrical(self, function_id, port):
        return self._request_fp(Command.CHANNEL_ELECTRICAL, function_id, port)

    def request_port_name(self, port):
        return self.send_request(Command.PORT_NAME, encode_int('U7', port),
                                 port=port, expect={'port': port})

    def request_keepalive(self):
        return self.send_request(Command.KEEPALIVE)

    def request_read(self, function_id, port):
        return self._request_fp(Command.READ, function_id, port)

    def request_write(self, function_id, port, value):
        """value は、機能表の payload に従って符号化したバイト列。"""
        return self._request_fp(Command.WRITE, function_id, port, bytes(value))

    def request_port_release(self, port):
        return self.send_request(Command.PORT_RELEASE, encode_int('U7', port),
                                 port=port, expect={'port': port})

    def request_input_subscribe(self, function_id, port, subscription_id):
        return self._request_fp(Command.INPUT_SUBSCRIBE, function_id, port,
                                encode_int('U42', subscription_id),
                                {'subscription_id': subscription_id})

    def request_input_unsubscribe(self, function_id, port, subscription_id):
        return self._request_fp(Command.INPUT_UNSUBSCRIBE, function_id, port,
                                encode_int('U42', subscription_id),
                                {'subscription_id': subscription_id})

    def _request_fp(self, command, function_id, port, extra=b'', expect=None):
        fields = {'function_id': function_id, 'port': port}
        fields.update(expect or {})
        body = encode_int('U14', function_id) + encode_int('U7', port) + extra
        return self.send_request(command, body, function_id=function_id,
                                 port=port, expect=fields)

    # ------------------------------------------------------------ 受信

    def feed(self, data):
        """MIDI 入力ポートで受信したバイト列を渡す。区切りはどこでもよい。"""
        with self._lock:
            for received in self._reassembler.feed(data):
                self._on_received(received)

    def _discard(self, reason, item):
        self.stats['discarded'] += 1
        self.discard_log.append((reason, item))
        del self.discard_log[:-50]

    def _on_received(self, received):
        # 不正なレスポンスや通知は破棄し、エラーを返信しない（5.14.1）
        if not received.ok:
            return self._discard('長さが不正', received)
        try:
            message = m.parse_response(m.Frame(received.command, received.payload))
        except m.ProtocolError as exc:
            return self._discard(str(exc), received)
        if message.command == Command.INPUT_EVENT:
            return self._on_event(message)

        request = self._pending.get(message.transaction_id)
        if request is None:
            return self._discard('応答待ちでない transaction_id', message)

        command = message.command
        if command in (Command.PENDING, Command.ERROR):
            if message.request_command != request.command:
                return self._discard('request_command がリクエストと違う', message)
            if command == Command.PENDING:
                return self._on_pending(request, message)
            return self._finish(request, error=DeviceError(message))

        if command == Command.ACK:
            if (request.command not in ACK_COMMANDS
                    or message.request_command != request.command
                    or message.port != request.port
                    or (request.command == Command.WRITE
                        and message.function_id != request.function_id)):
                return self._discard('ACK がリクエストと合わない', message)
            return self._finish(request, response=message)

        if command != request.command or request.command in ACK_COMMANDS:
            return self._discard('コマンド番号がリクエストと合わない', message)
        for name, value in request.expect.items():
            if message.fields.get(name) != value:
                return self._discard('%s がリクエストと違う' % name, message)
        if command == Command.READ:
            definition = self._functions.get(request.function_id)
            if definition is not None and len(message.value) < definition.value_size:
                return self._discard('値の長さが機能表より短い', message)
        return self._finish(request, response=message)

    def _on_pending(self, request, message):
        # PENDING の受信時刻から wait ms 後まで、次の応答を待つ（5.15）
        request.pending_count += 1
        request.deadline = (self.clock.now() + message.wait / 1000.0
                            + self.pending_margin)
        if request.command == Command.WRITE and request.pending_count == 1:
            # デバイスは PENDING を返した時点で出力状態に切り替えている（7.1）
            self._mark_output(request.port, 'write')

    def _finish(self, request, response=None, error=None, timed_out=False):
        self._pending.pop(request.transaction_id, None)
        if timed_out:
            # 期限から 1 秒以上経ってから再利用する（箇条 9 の 32）
            self._tids.quarantine(request.transaction_id,
                                  request.deadline + TRANSACTION_REUSE_DELAY)
        else:
            self._tids.release(request.transaction_id)
        request.response = response
        request.error = error
        request.done = True

        if error is None:
            if request.command == Command.WRITE:
                self._mark_output(request.port, 'write')
            elif request.command == Command.PORT_RELEASE:
                self._outputs.discard(request.port)
                self._end_subscriptions_on(request.port, 'port_release')
            elif request.command == Command.HELLO:
                self._set_hello(HelloInfo(response.version_minor,
                                          response.function_table_revision))
        elif isinstance(error, DeviceError) and error.code == ErrorCode.DEVICE_RESET:
            self._on_reset()
        if request.internal and error is not None:
            self.stats['keepalive_failures'] += 1

        callbacks, request._callbacks = request._callbacks, []
        for callback in callbacks:
            callback(request)

    def _set_hello(self, info):
        self.hello_info = info
        # 対応していない旧版の機器には、それ以上リクエストを送らない（5.4）
        self._version_too_old = info.version_minor < VERSION_MINOR

    def _mark_output(self, port, reason):
        self._outputs.add(port)
        # WRITE / PORT_RELEASE を受け付けたデバイスは、その割り当て先の通知登録を解除する
        self._end_subscriptions_on(port, reason)

    def _end_subscriptions_on(self, port, reason):
        for key, sub in list(self._subscriptions.items()):
            if sub.port == port:
                del self._subscriptions[key]
                sub.active = False
                sub.end_reason = reason

    def _end_all_subscriptions(self, reason):
        ended = list(self._subscriptions.values())
        self._subscriptions.clear()
        for sub in ended:
            sub.active = False
            sub.end_reason = reason
        return ended

    def _on_reset(self):
        # デバイスが再起動していた。出力は解放され、通知登録は消えている
        self.reset_detected = True
        self._outputs.clear()
        self._to_restore.extend(self._end_all_subscriptions('device_reset'))
        self._port_names.clear()
        if self.on_device_reset is not None:
            self.on_device_reset()

    # ------------------------------------------------------------ 時間

    def tick(self):
        """時刻の経過を処理する。期限切れの判定と、維持送信を行う。

        維持中は、少なくとも 1 秒に数回は呼ぶ。
        """
        with self._lock:
            now = self.clock.now()
            for request in list(self._pending.values()):
                if now > request.deadline and not request.done:
                    self.stats['timeouts'] += 1
                    self._finish(request, timed_out=True, error=RequestTimeout(
                        '%s（transaction_id %d）の応答が期限までに届かなかった'
                        % (command_name(request.command), request.transaction_id)))
            if self._last_send is None or not self.maintaining:
                return
            gap = now - self._last_send
            if gap > DEVICE_LINK_TIMEOUT and (self._outputs or self._subscriptions):
                # 送信が 2 秒を超えて空いた。デバイスは出力を解放し、通知登録を解除している
                self._outputs.clear()
                self._end_all_subscriptions('link_lost')
                if self.on_link_lost is not None:
                    self.on_link_lost()
            if gap >= self.keepalive_interval and self.maintaining \
                    and not self._version_too_old:
                self.stats['keepalives'] += 1
                self.send_request(Command.KEEPALIVE, internal=True)

    def wait(self, request):
        """request が done になるまで待ち、正常レスポンスを返す。失敗なら例外。

        待つ間、tick() と clock.sleep() をくり返す。
        """
        while not request.done:
            self.tick()
            if request.done:
                break
            self.clock.sleep(self.poll_interval)
        return request.result()

    # ------------------------------------------------------------ 機器の情報

    def hello(self):
        """HELLO を送り、HelloInfo（version_minor, function_table_revision）を返す。"""
        self.wait(self.request_hello())
        if self._version_too_old:
            raise UnsupportedVersionError(
                'version_minor %d の機器には対応していない' % self.hello_info.version_minor)
        return self.hello_info

    def _optional_string(self, request, field):
        # 任意のコマンド。未対応（UNSUPPORTED_COMMAND）なら None を返して続ける
        try:
            return getattr(self.wait(request), field)
        except DeviceError as exc:
            if exc.code == ErrorCode.UNSUPPORTED_COMMAND:
                return None
            raise

    def get_model_id(self):
        """機種の識別子を取得する。機器が未対応なら None。"""
        self.model_id = self._optional_string(self.request_model_id(), 'model_id')
        return self.model_id

    def get_device_id(self):
        """個体の ID を取得する。機器が未対応なら None。"""
        self.device_id = self._optional_string(self.request_device_id(), 'device_id')
        return self.device_id

    def get_firmware_version(self):
        """ファームウェアの版を取得する。機器が未対応なら None。"""
        self.firmware_version = self._optional_string(
            self.request_firmware_version(), 'firmware_version')
        return self.firmware_version

    def initialize(self, identify=True):
        """接続時の手順（附属書 A）。HELLO、機器の情報、チャンネル一覧の順に取得する。"""
        self.hello()
        if identify:
            self.get_model_id()
            self.get_device_id()
            self.get_firmware_version()
        return self.refresh_channels()

    def register_functions(self, model_id, definitions):
        """非公式の機能番号（0x3E00–0x3EFF）の定義を、この接続に登録する。

        この接続で取得した model_id が、引数の model_id と一致するときだけ登録する
        （箇条 9 の 17）。
        """
        if self.model_id is None:
            raise SLinkError('先に get_model_id() で機種を確かめる')
        if self.model_id != model_id:
            raise SLinkError('機種が違う: この接続は %r' % (self.model_id,))
        for definition in definitions:
            fid = definition.function_id
            if not UNOFFICIAL_FUNCTION_FIRST <= fid <= UNOFFICIAL_FUNCTION_LAST:
                raise ValueError('非公式の機能番号は 0x3E00–0x3EFF')
        for definition in definitions:
            self._functions[definition.function_id] = definition
        if self.channels is not None:
            for channel in self.channels:
                channel.function = self._functions.get(channel.function_id)

    # ------------------------------------------------------------ チャンネル一覧

    def _check_descriptor_bytes(self, response):
        if response.descriptor_bytes != DESCRIPTOR_BYTES:
            self.channels = None
            raise UnsupportedDescriptorError(
                'descriptor_bytes が %d。この一覧を使ったチャンネル操作は行わない'
                % response.descriptor_bytes)

    def _read_channel_list(self, first=None):
        """CAPABILITY を index = 0 から総数に達するまで読む（5.8）。"""
        response = first if first is not None else self.wait(self.request_capability(0))
        self._check_descriptor_bytes(response)
        total = response.total
        descriptors = list(response.descriptors)
        while len(descriptors) < total:
            try:
                response = self.wait(self.request_capability(len(descriptors)))
            except DeviceError as exc:
                if exc.code == ErrorCode.BAD_REQUEST:
                    raise ChannelListChanged('一覧が短くなった') from exc
                raise
            self._check_descriptor_bytes(response)
            if response.total != total:
                raise ChannelListChanged('読んでいる途中で総数が変わった')
            descriptors.extend(response.descriptors)
        return descriptors

    def refresh_channels(self, max_attempts=5, retry_interval=0.2):
        """チャンネル一覧と利用状況を取得する（5.9 の手順 1〜3）。Channel のリストを返す。

        CHANNEL_STATUS に対応しない機器では、一覧だけを取得する（status は None）。
        """
        last_error = None
        for attempt in range(max_attempts):
            if attempt:
                self.clock.sleep(retry_interval)   # 変更が続くときは間隔を空ける
            try:
                first = self.wait(self.request_capability(0))
                self._check_descriptor_bytes(first)
                try:
                    before = self.wait(self.request_channel_status())
                except DeviceError as exc:
                    if exc.code != ErrorCode.UNSUPPORTED_COMMAND:
                        raise
                    self._set_channels(self._read_channel_list(first), None, None)
                    return self.channels
                descriptors = self._read_channel_list()
                after = self.wait(self.request_channel_status())
            except ChannelListChanged as exc:
                last_error = exc
                continue
            if (before.capability_revision == after.capability_revision
                    and before.total == after.total == len(descriptors)):
                self._set_channels(descriptors, after.capability_revision,
                                   after.statuses)
                return self.channels
            last_error = ChannelListChanged('一覧の取得の前後で更新番号か総数が変わった')
        raise last_error

    def _set_channels(self, descriptors, revision, statuses):
        self.channels = [Channel(i, d, self._functions.get(d.function_id))
                         for i, d in enumerate(descriptors)]
        self.capability_revision = revision
        if statuses is not None:
            for channel, status in zip(self.channels, statuses):
                channel.status = ChannelStatus(status)
        self.reset_detected = False

    def poll_channel_status(self):
        """利用状況を更新する（5.9 の手順 4）。一覧が変わっていたら取り直す。

        一覧を取り直したら True、利用状況だけを更新したら False を返す。
        CHANNEL_STATUS に対応しない機器では None。
        """
        if self.channels is None:
            self.refresh_channels()
            return True
        if self.capability_revision is None:
            return None
        response = self.wait(self.request_channel_status())
        if (response.capability_revision == self.capability_revision
                and response.total == len(self.channels)):
            for channel, status in zip(self.channels, response.statuses):
                channel.status = ChannelStatus(status)
            return False
        self.refresh_channels()
        return True

    def find_channels(self, function=None, port=None):
        """一覧から、機能と port の合うチャンネルを探す。"""
        if self.channels is None:
            raise SLinkError('先に refresh_channels() でチャンネル一覧を取得する')
        fid = None if function is None else self._function_id(function)
        return [c for c in self.channels
                if (fid is None or c.function_id == fid)
                and (port is None or c.port == port)]

    def channel(self, function, port):
        """(機能, port) のチャンネルを返す。一覧になければ LookupError。"""
        found = self.find_channels(function, port)
        if not found:
            raise LookupError('チャンネル一覧にない: (%s, port %d)' % (function, port))
        return found[0]

    def _function_id(self, function):
        if isinstance(function, str):
            for definition in self._functions.values():
                if definition.name == function:
                    return definition.function_id
            raise LookupError('知らない機能: %r' % (function,))
        return ftable.function_id_of(function)

    # ------------------------------------------------------------ 名前・電気特性

    def port_name(self, port):
        """割り当て先の名前を返す。機器が未対応、または名前が空なら None。

        同じ port には 1 回だけ問い合わせ、結果を覚えておく（5.11）。
        """
        if port not in self._port_names:
            try:
                name = self.wait(self.request_port_name(port)).name or None
            except DeviceError as exc:
                if exc.code != ErrorCode.UNSUPPORTED_COMMAND:
                    raise
                name = None
            self._port_names[port] = name
        return self._port_names[port]

    def port_label(self, port):
        """画面に出す名前。名前を取得できなければ port 番号。"""
        return self.port_name(port) or str(port)

    def channel_electrical(self, function, port):
        """信号端子の電気特性を、項目名 → 値の辞書で返す（5.10）。

        返せる項目がない機器では空の辞書。コマンドに未対応なら None。
        """
        fid = self._function_id(function)
        try:
            return dict(self.wait(self.request_channel_electrical(fid, port)).electrical)
        except DeviceError as exc:
            if exc.code == ErrorCode.UNSUPPORTED_COMMAND:
                return None
            raise

    # ------------------------------------------------------------ 読み書き

    def read(self, function, port):
        """値を 1 つ読み、Reading を返す。"""
        channel = self.channel(function, port)
        response = self.wait(self.request_read(channel.function_id, port))
        return Reading(channel, response.value)

    def write(self, function, port, value=None, *, raw=False, validate=True, **fields):
        """出力を駆動する。

        value は物理量（%、deg など）。欄が複数ある機能は、辞書か、欄の名前の
        キーワード引数で指定する（write('STEPPER', 4, angle=90, speed=30)）。
        raw=True なら、物理量ではなく、送受信する整数をそのまま指定する。
        validate=True なら、デバイスが受け付けない値を送る前に ValueRangeError で止める。
        """
        channel = self.channel(function, port)
        definition = channel.function
        if definition is None:
            raise SLinkError('知らない機能番号には request_write() でバイト列を送る')
        if fields:
            if value is not None:
                raise ValueError('value と欄の名前は同時に指定しない')
            value = fields
        if value is None:
            raise ValueError('値を指定する')
        if raw:
            numbers = definition._as_mapping(value)
        else:
            numbers = definition.from_physical(value, channel.exponent)
        if validate:
            definition.check_write(numbers, channel.flags, channel.exponent)
        try:
            data = definition.encode_raw(numbers)
        except CodecError as exc:
            raise ftable.ValueRangeError(str(exc)) from exc
        self.wait(self.request_write(channel.function_id, port, data))

    def release(self, port):
        """割り当て先の駆動を止め、解放状態に戻す（PORT_RELEASE）。"""
        self.wait(self.request_port_release(port))

    def release_outputs(self):
        """出力チャンネルを持つ port をすべて解放する（使い始めに出力を止める、5.4）。"""
        for port in sorted({c.port for c in self.find_channels() if c.is_output}):
            self.release(port)

    def keepalive(self):
        """KEEPALIVE を 1 回送る。維持中は tick() が自動で送るので、ふつうは呼ばない。"""
        self.wait(self.request_keepalive())

    # ------------------------------------------------------------ 通知

    def _new_subscription_id(self):
        sid = self._next_subscription_id
        self._next_subscription_id = (sid + 1) % _U42_MODULO
        return sid

    def subscribe(self, function, port, callback=None):
        """入力値の変化通知を登録し、Subscription を返す。

        callback には InputEvent を渡す。登録時の現在値は、返り値の value で読める。
        """
        channel = self.channel(function, port)
        if channel.function is not None and not channel.function.subscribable:
            raise NotSentError('%s は通知の対象（boolean の入力機能）ではない'
                               % channel.function.name)
        sub = Subscription(channel.function_id, port, callback)
        self.wait(self._send_subscribe(sub))
        return sub

    def _send_subscribe(self, sub, notify_baseline=False):
        """sub のために新しい subscription_id で INPUT_SUBSCRIBE を送る。"""
        sid = self._new_subscription_id()
        sub._renewing = True
        request = self.request_input_subscribe(sub.function_id, sub.port, sid)

        def done(req):
            sub._renewing = False
            key = (sub.function_id, sub.port)
            if req.error is not None:
                was_active = sub.active
                sub.active = False
                sub.error = req.error
                if was_active:
                    sub.end_reason = 'resubscribe_failed'
                    if self._subscriptions.get(key) is sub:
                        del self._subscriptions[key]
                return
            response = req.response
            old = self._subscriptions.get(key)
            if old is not None and old is not sub:
                # 同じチャンネルを再登録すると、古い登録は新しい登録に置き換わる
                old.active = False
                old.end_reason = 'replaced'
            self._subscriptions[key] = sub
            sub.subscription_id = sid
            sub.event_number = response.event_number
            sub.value = response.value
            sub.device_time = response.device_time
            sub.active = True
            sub.end_reason = None
            sub.error = None
            if notify_baseline and sub.callback is not None:
                sub.callback(InputEvent(sub.value, sub.device_time, sub.event_number,
                                        None, False, True))

        request.add_done_callback(done)
        return request

    def unsubscribe(self, subscription):
        """通知登録を解除する。"""
        sub = subscription
        request = self.request_input_unsubscribe(sub.function_id, sub.port,
                                                 sub.subscription_id)

        def done(req):
            if req.error is None:
                key = (sub.function_id, sub.port)
                if self._subscriptions.get(key) is sub:
                    del self._subscriptions[key]
                sub.active = False
                sub.end_reason = 'unsubscribed'

        request.add_done_callback(done)
        self.wait(request)

    def _on_event(self, event):
        sub = self._subscriptions.get((event.function_id, event.port))
        # 現在の登録と subscription_id が一致する通知だけを受け取る（5.17）
        if (sub is None or not sub.active or sub._renewing
                or sub.subscription_id != event.subscription_id):
            self.stats['events_ignored'] += 1
            return
        gap = event.event_number != (sub.event_number + 1) % _U28_MODULO
        elapsed = ftable.elapsed_device_time(sub.device_time, event.device_time)
        sub.event_number = event.event_number
        sub.value = event.value
        sub.device_time = event.device_time
        if sub.callback is not None:
            sub.callback(InputEvent(event.value, event.device_time,
                                    event.event_number, elapsed, gap, False))
        if gap and sub.active and not sub._renewing:
            # 欠落を検出したら、新しい subscription_id で再登録する（箇条 9 の 37）
            sub.missed_count += 1
            self._send_subscribe(sub, notify_baseline=True)

    # ------------------------------------------------------------ 復旧

    def recover(self):
        """ERROR(DEVICE_RESET) を受けた後の復旧。HELLO から接続手順をやり直し、
        チャンネル一覧を取り直してから、通知登録を新しい subscription_id で登録し直す。

        出力は自動では再開しない。再登録できた Subscription のリストを返す。
        """
        self.hello()
        self.refresh_channels()
        lost, self._to_restore = self._to_restore, []
        restored = []
        for sub in lost:
            try:
                self.wait(self._send_subscribe(sub, notify_baseline=True))
            except SLinkError as exc:
                sub.error = exc
                sub.end_reason = 'resubscribe_failed'
            else:
                restored.append(sub)
        return restored


# ---------------------------------------------------------------- 探索

DiscoveryResult = namedtuple('DiscoveryResult', 'connections ambiguous unresponsive')
DiscoveryResult.__doc__ = """discover() の結果。

connections   確定した接続（Connection）のリスト。output_index / input_index を持つ
ambiguous     確定できなかった組 (出力ポートの番号, [入力ポートの番号, ...]) のリスト
unresponsive  応答がなかった出力ポートの番号のリスト
"""


def discover(outputs, inputs, clock=None, *, attempts=HELLO_ATTEMPTS,
             hello_timeout=HELLO_TIMEOUT, tid_allocator=None, existing=(),
             tick_interval=0.1, **connection_options):
    """HELLO を送って、MIDI 出力ポートと入力ポートを対応付ける（5.4、箇条 9 の 5・20）。

    すべての出力ポートから、探索全体で異なる transaction_id を付けて HELLO を送り、
    すべての入力ポートで hello_timeout 秒待つ。応答のない出力ポートには、合わせて
    attempts 回まで送る。応答の transaction_id から出力ポートを特定し、応答を
    受け取った入力ポートと対応付ける。同じ HELLO への応答が複数の入力ポートに
    届いた場合や、1 つの入力ポートに複数の出力ポートへの応答が届いた場合は、
    接続を確定しない。

    探索中の番号と、再利用待ち（探索の終わりから 1 秒）の番号は、別の探索にも
    使わない。そのために、番号の採番は discover() の呼び出しをまたいで共有する。
    tid_allocator に TransactionIdAllocator を渡すと、共有のものの代わりにそれを使う
    （同じものを渡した探索どうしで、番号が重ならない）。

    すでに接続があるとき（機器の追加など）は、existing にその Connection のリストを
    渡す（5.4.1「ほかの接続は継続する」）。existing の接続が使っている出力ポートと
    入力ポートは、outputs / inputs に入っていても探索の対象にしない（HELLO を送らず、
    入力ポートの受け口にも触らない）。待っている間は、tick_interval 秒ごとに existing の
    接続の tick() を呼ぶので、維持送信と期限の判定が止まらない。結果に入るのは新しい
    接続だけで、ポートの番号は、渡された outputs / inputs での番号のまま。
    existing を渡さずに、使用中の入力ポートを inputs に入れてはいけない（探索が
    受け口を取り、終わりに外すので、その接続は何も受け取れなくなる）。
    """
    clock = clock if clock is not None else SystemClock()
    allocator = tid_allocator if tid_allocator is not None else _DISCOVERY_TIDS
    existing = list(existing)
    busy_outputs = [c.output for c in existing]
    busy_inputs = [c.input for c in existing if c.input is not None]
    # 探索の対象にする番号（同じものかどうかは is で比べる）
    output_indexes = [i for i, port in enumerate(outputs)
                      if not any(port is busy for busy in busy_outputs)]
    input_indexes = [i for i, port in enumerate(inputs)
                     if not any(port is busy for busy in busy_inputs)]

    def wait(seconds):
        if not existing:
            clock.sleep(seconds)
            return
        deadline = clock.now() + seconds
        while True:
            for connection in existing:
                connection.tick()
            remaining = deadline - clock.now()
            if remaining <= 0:
                break
            clock.sleep(min(tick_interval, remaining))

    tid_to_output = {}
    hits = [dict() for _ in outputs]      # 出力ポートごとの {入力ポートの番号: HelloInfo}
    lock = threading.Lock()

    def make_callback(input_index):
        reassembler = SysExReassembler()

        def callback(data):
            with lock:
                for received in reassembler.feed(data):
                    if not received.ok or received.command != Command.HELLO:
                        continue
                    try:
                        message = m.parse_response(
                            m.Frame(received.command, received.payload))
                    except m.ProtocolError:
                        continue
                    output_index = tid_to_output.get(message.transaction_id)
                    if output_index is not None:
                        hits[output_index][input_index] = HelloInfo(
                            message.version_minor, message.function_table_revision)
        return callback

    try:
        for index in input_indexes:
            inputs[index].set_callback(make_callback(index))

        for _ in range(attempts):
            with lock:
                targets = [i for i in output_indexes if not hits[i]]
                sends = []
                for output_index in targets:
                    tid = allocator.allocate(clock.now())
                    tid_to_output[tid] = output_index
                    sends.append((output_index, tid))
            if not sends:
                break
            for output_index, tid in sends:
                outputs[output_index].send(m.build_hello(tid))
            wait(hello_timeout)
    finally:
        for index in input_indexes:
            inputs[index].set_callback(None)
        # 探索で使った番号は、探索の終わりから 1 秒が過ぎるまで再利用しない。
        # 送信が例外で止まったときも同じ（次の探索が、同じ番号を使わないように）
        reuse_at = clock.now() + TRANSACTION_REUSE_DELAY
        with lock:
            used = list(tid_to_output)
        for tid in used:
            allocator.quarantine(tid, reuse_at)

    claims = {}
    for output_index, found in enumerate(hits):
        for input_index in found:
            claims.setdefault(input_index, set()).add(output_index)

    connections, ambiguous, unresponsive = [], [], []
    for output_index in output_indexes:
        found = hits[output_index]
        if not found:
            unresponsive.append(output_index)
        elif len(found) == 1 and len(claims[next(iter(found))]) == 1:
            input_index = next(iter(found))
            connection = Connection(outputs[output_index], inputs[input_index], clock,
                                    tid_allocator=allocator._successor(used, reuse_at),
                                    **connection_options)
            connection.output_index = output_index
            connection.input_index = input_index
            connection._set_hello(found[input_index])
            connections.append(connection)
        else:
            ambiguous.append((output_index, sorted(found)))
    return DiscoveryResult(connections, ambiguous, unresponsive)
