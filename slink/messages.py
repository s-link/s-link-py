"""メッセージの組み立てと解釈（規格書 4.1、箇条 5）。

build_* はバイト列（F0 〜 F7）を返す。
parse_request() はホスト → デバイス、parse_response() はデバイス → ホストの
メッセージを Message にする。
"""

from collections import namedtuple

from . import codec
from .codec import CodecError, decode_int, encode_int
from .constants import (DESCRIPTOR_BYTES, FUNCTION_PORT_COMMANDS,
                        PORT_ONLY_COMMANDS, FLAG_EXTERNAL, FLAG_INTERNAL,
                        FLAG_NON_NEGATIVE, FLAG_OUTPUT, FLAG_PLACEMENT_MASK,
                        FLAG_ZERO_OR_MAX, HEADER, MAX_PAYLOAD,
                        MAX_PORT_NAME_BYTES, MAX_STRING_BYTES, NO_FUNCTION,
                        NO_PORT, SYSEX_END, Command, command_name)


class ProtocolError(ValueError):
    """S-LiNK のメッセージとして不正。"""


class NotSLinkError(ProtocolError):
    """Manufacturer ID か Protocol ID が違う（S-LiNK 2.0 のメッセージではない）。"""


Frame = namedtuple('Frame', 'command payload')


class Message:
    """解釈したメッセージ。command はコマンド番号、fields は欄の名前 → 値。

    欄は属性としても読める（msg.transaction_id など）。
    """

    __slots__ = ('command', 'fields')

    def __init__(self, command, **fields):
        self.command = command
        self.fields = fields

    def __getattr__(self, name):
        try:
            return self.fields[name]
        except KeyError:
            raise AttributeError(name) from None

    def __eq__(self, other):
        return (isinstance(other, Message) and self.command == other.command
                and self.fields == other.fields)

    def __repr__(self):
        body = ', '.join('%s=%r' % item for item in self.fields.items())
        return 'Message(%s, %s)' % (command_name(self.command), body)


# ---------------------------------------------------------------- 枠（4.1）

def encode_frame(command, payload=b''):
    """コマンド番号とペイロードから、F0 〜 F7 のバイト列を作る。"""
    payload = bytes(payload)
    if not 0 <= command <= 0x7F:
        raise ProtocolError('コマンド番号は 0〜127: %r' % (command,))
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError('ペイロードが %d byte を超える: %d byte'
                            % (MAX_PAYLOAD, len(payload)))
    if any(b > 0x7F for b in payload):
        raise ProtocolError('ペイロードに最上位ビットが 1 の byte がある')
    return HEADER + bytes([command, len(payload)]) + payload + bytes([SYSEX_END])


def decode_frame(message):
    """F0 〜 F7 のバイト列 1 件を Frame（command, payload）にする。

    System Real Time は、あらかじめ取り除いておく（framing.strip_realtime）。
    """
    message = bytes(message)
    if len(message) < 2 or message[0] != 0xF0 or message[-1] != SYSEX_END:
        raise ProtocolError('F0 で始まり F7 で終わっていない')
    if message[:len(HEADER)] != HEADER:
        raise NotSLinkError('Manufacturer ID または Protocol ID が違う')
    if len(message) < 8:
        raise ProtocolError('コマンド番号または payload_length がない')
    command, declared = message[5], message[6]
    payload = message[7:-1]
    if any(b > 0x7F for b in message[1:-1]):
        raise ProtocolError('データバイトの最上位ビットが 1')
    if declared > MAX_PAYLOAD:
        raise ProtocolError('payload_length が %d を超える: %d' % (MAX_PAYLOAD, declared))
    if declared != len(payload):
        raise ProtocolError('payload_length（%d）と実際の長さ（%d）が合わない'
                            % (declared, len(payload)))
    return Frame(command, payload)


# ------------------------------------------- チャンネルディスクリプター（5.8）

class ChannelDescriptor(namedtuple(
        'ChannelDescriptor', 'function_id port flags bits reference_mv exponent')):
    """CAPABILITY が返す 1 チャンネル分の情報（8 byte）。"""

    __slots__ = ()

    def encode(self):
        return (encode_int('U14', self.function_id) + encode_int('U7', self.port)
                + encode_int('U7', self.flags) + encode_int('U7', self.bits)
                + encode_int('U14', self.reference_mv)
                + encode_int('S7', self.exponent))

    @classmethod
    def decode(cls, data):
        data = bytes(data)
        if len(data) != DESCRIPTOR_BYTES:
            raise ProtocolError('チャンネルディスクリプターは %d byte' % DESCRIPTOR_BYTES)
        return cls(decode_int('U14', data, 0), data[2], data[3], data[4],
                   decode_int('U14', data, 5), decode_int('S7', data, 7))

    @property
    def is_output(self):
        """flags の bit0。機能表に載っている機能では、機能表の access を正とする。"""
        return bool(self.flags & FLAG_OUTPUT)

    @property
    def zero_or_max_only(self):
        """flags の bit2。0 と最大値だけを受け付ける。"""
        return bool(self.flags & FLAG_ZERO_OR_MAX)

    @property
    def non_negative_only(self):
        """flags の bit5。符号付きの欄に 0 以上だけを指定できる。"""
        return bool(self.flags & FLAG_NON_NEGATIVE)

    @property
    def placement(self):
        """flags の bit4–3。'unknown' / 'internal' / 'external' / 'reserved'。"""
        value = self.flags & FLAG_PLACEMENT_MASK
        if value == FLAG_INTERNAL:
            return 'internal'
        if value == FLAG_EXTERNAL:
            return 'external'
        return 'reserved' if value else 'unknown'


def max_descriptors(descriptor_bytes=DESCRIPTOR_BYTES):
    """CAPABILITY の 1 回の応答に入るディスクリプターの最大数。"""
    return (MAX_PAYLOAD - 5) // descriptor_bytes


# ------------------------------------------- 電気特性（5.10）

# field_mask のビット番号 → その項目の (名前, 型) の並び
ELECTRICAL_ITEMS = (
    (0, (('input_min_mv', 'S28'), ('input_max_mv', 'S28'))),
    (1, (('output_min_mv', 'S28'), ('output_max_mv', 'S28'))),
    (2, (('source_max_ma', 'U28'),)),
    (3, (('sink_max_ma', 'U28'),)),
    (4, (('pull_mv', 'U14'), ('pull_ohm', 'U28'))),
)
_KNOWN_ELECTRICAL_MASK = 0x1F


def encode_electrical(values):
    """電気特性の辞書から (field_mask, バイト列) を作る。

    同じビットの項目（input_min_mv と input_max_mv など）は、そろえて指定する。
    """
    values = dict(values or {})
    mask = 0
    body = b''
    for bit, items in ELECTRICAL_ITEMS:
        present = [name in values for name, _ in items]
        if not any(present):
            continue
        if not all(present):
            raise ProtocolError('%s はそろえて指定する'
                                % ' と '.join(name for name, _ in items))
        mask |= 1 << bit
        for name, type_name in items:
            body += encode_int(type_name, values.pop(name))
    if values:
        raise ProtocolError('知らない電気特性: %s' % ', '.join(sorted(values)))
    return mask, body


def decode_electrical(mask, data):
    """field_mask とバイト列から、電気特性の辞書を作る。

    field_mask が示す既知の項目がすべて入っていなければ ProtocolError。
    予約ビット（5–6）の項目は既知の項目の後ろに来るので、読み飛ばす。
    """
    values = {}
    pos = 0
    for bit, items in ELECTRICAL_ITEMS:
        if not mask & (1 << bit):
            continue
        for name, type_name in items:
            try:
                values[name] = decode_int(type_name, data, pos)
            except CodecError as exc:
                raise ProtocolError('field_mask が示す %s が入っていない' % name) from exc
            pos += codec.int_size(type_name)
    return values


def pull_resistance_ohm(pull_mv, pull_ohm, terminal_mv):
    """端子と GND の間につないだ抵抗の値（Ω）を、端子電圧から求める（5.10.2）。

    式を使える条件（pull_ohm > 0 かつ 0 < V < pull_mv）を満たさなければ None。
    """
    if pull_ohm > 0 and 0 < terminal_mv < pull_mv:
        return pull_ohm * terminal_mv / (pull_mv - terminal_mv)
    return None


# ------------------------------------------- リクエスト（ホスト → デバイス）

def _u14(value):
    return encode_int('U14', value)


def _u7(value):
    return encode_int('U7', value)


def build_request(command, transaction_id, body=b''):
    """transaction_id の後ろに body を続けたリクエストを作る（汎用）。"""
    return encode_frame(command, _u14(transaction_id) + bytes(body))


def build_hello(transaction_id):
    return build_request(Command.HELLO, transaction_id)


def build_model_id(transaction_id):
    return build_request(Command.MODEL_ID, transaction_id)


def build_device_id(transaction_id):
    return build_request(Command.DEVICE_ID, transaction_id)


def build_firmware_version(transaction_id):
    return build_request(Command.FIRMWARE_VERSION, transaction_id)


def build_capability(transaction_id, index=0):
    return build_request(Command.CAPABILITY, transaction_id, _u7(index))


def build_channel_status(transaction_id):
    return build_request(Command.CHANNEL_STATUS, transaction_id)


def build_channel_electrical(transaction_id, function_id, port):
    return build_request(Command.CHANNEL_ELECTRICAL, transaction_id,
                         _u14(function_id) + _u7(port))


def build_port_name(transaction_id, port):
    return build_request(Command.PORT_NAME, transaction_id, _u7(port))


def build_keepalive(transaction_id):
    return build_request(Command.KEEPALIVE, transaction_id)


def build_read(transaction_id, function_id, port):
    return build_request(Command.READ, transaction_id, _u14(function_id) + _u7(port))


def build_input_subscribe(transaction_id, function_id, port, subscription_id):
    return build_request(Command.INPUT_SUBSCRIBE, transaction_id,
                         _u14(function_id) + _u7(port)
                         + encode_int('U42', subscription_id))


def build_input_unsubscribe(transaction_id, function_id, port, subscription_id):
    return build_request(Command.INPUT_UNSUBSCRIBE, transaction_id,
                         _u14(function_id) + _u7(port)
                         + encode_int('U42', subscription_id))


def build_write(transaction_id, function_id, port, value):
    """value は、機能表の payload に従って符号化したバイト列。"""
    return build_request(Command.WRITE, transaction_id,
                         _u14(function_id) + _u7(port) + bytes(value))


def build_port_release(transaction_id, port):
    return build_request(Command.PORT_RELEASE, transaction_id, _u7(port))


# ------------------------------------------- レスポンスと通知（デバイス → ホスト）

def build_hello_response(transaction_id, version_minor, function_table_revision):
    return encode_frame(Command.HELLO, _u14(transaction_id) + _u7(version_minor)
                        + _u14(function_table_revision))


def build_string_response(command, transaction_id, text):
    """MODEL_ID / DEVICE_ID / FIRMWARE_VERSION のレスポンス（ASCII、1〜64 byte）。"""
    data = codec.encode_ascii(text)
    if not 1 <= len(data) <= MAX_STRING_BYTES:
        raise ProtocolError('文字列は 1〜%d byte' % MAX_STRING_BYTES)
    return encode_frame(command, _u14(transaction_id) + data)


def build_capability_response(transaction_id, total, index, descriptors):
    body = b''.join(d.encode() for d in descriptors)
    return encode_frame(Command.CAPABILITY, _u14(transaction_id) + _u7(total)
                        + _u7(index) + _u7(DESCRIPTOR_BYTES) + body)


def pack_channel_status(statuses):
    """利用状況（0〜3）の列を、3 チャンネルずつ 1 byte に詰める（5.9）。"""
    statuses = list(statuses)
    out = bytearray()
    for i in range(0, len(statuses), 3):
        byte = 0
        for j, status in enumerate(statuses[i:i + 3]):
            if not 0 <= status <= 3:
                raise ProtocolError('利用状況は 0〜3')
            byte |= status << (2 * j)
        out.append(byte)
    return bytes(out)


def unpack_channel_status(data, total):
    """pack_channel_status の逆。total 個の利用状況を返す。"""
    return [(data[i // 3] >> (2 * (i % 3))) & 0x03 for i in range(total)]


def build_channel_status_response(transaction_id, capability_revision, statuses):
    statuses = list(statuses)
    return encode_frame(Command.CHANNEL_STATUS, _u14(transaction_id)
                        + _u14(capability_revision) + _u7(len(statuses))
                        + pack_channel_status(statuses))


def build_channel_electrical_response(transaction_id, function_id, port, electrical):
    mask, body = encode_electrical(electrical)
    return encode_frame(Command.CHANNEL_ELECTRICAL, _u14(transaction_id)
                        + _u14(function_id) + _u7(port) + _u7(mask) + body)


def build_port_name_response(transaction_id, port, name):
    if len(name.encode('utf-8')) > MAX_PORT_NAME_BYTES:
        raise ProtocolError('名前は UTF-8 で %d byte 以内' % MAX_PORT_NAME_BYTES)
    return encode_frame(Command.PORT_NAME, _u14(transaction_id) + _u7(port)
                        + codec.encode_text(name))


def build_keepalive_response(transaction_id):
    return encode_frame(Command.KEEPALIVE, _u14(transaction_id))


def build_ack(transaction_id, request_command, function_id, port):
    return encode_frame(Command.ACK, _u14(transaction_id) + _u7(request_command)
                        + _u14(function_id) + _u7(port))


def build_error(transaction_id, request_command, function_id, port, error_code):
    return encode_frame(Command.ERROR, _u14(transaction_id) + _u7(request_command)
                        + _u14(function_id) + _u7(port) + _u7(error_code))


def build_pending(transaction_id, request_command, function_id, port, wait_ms):
    return encode_frame(Command.PENDING, _u14(transaction_id) + _u7(request_command)
                        + _u14(function_id) + _u7(port) + _u14(wait_ms))


def build_read_response(transaction_id, function_id, port, value):
    return encode_frame(Command.READ, _u14(transaction_id) + _u14(function_id)
                        + _u7(port) + bytes(value))


def build_input_subscribe_response(transaction_id, function_id, port,
                                   subscription_id, event_number, device_time, value):
    return encode_frame(Command.INPUT_SUBSCRIBE, _u14(transaction_id)
                        + _u14(function_id) + _u7(port)
                        + encode_int('U42', subscription_id)
                        + encode_int('U28', event_number)
                        + encode_int('U42', device_time) + _u7(value))


def build_input_unsubscribe_response(transaction_id, function_id, port,
                                     subscription_id):
    return encode_frame(Command.INPUT_UNSUBSCRIBE, _u14(transaction_id)
                        + _u14(function_id) + _u7(port)
                        + encode_int('U42', subscription_id))


def build_input_event(subscription_id, event_number, function_id, port,
                      device_time, value):
    return encode_frame(Command.INPUT_EVENT, encode_int('U42', subscription_id)
                        + encode_int('U28', event_number) + _u14(function_id)
                        + _u7(port) + encode_int('U42', device_time) + _u7(value))


# ------------------------------------------- 解釈

def _fields(payload, layout, exact):
    """layout（(名前, 型) の並び）に従って payload の先頭を読む。残りも返す。"""
    values = {}
    pos = 0
    for name, type_name in layout:
        try:
            values[name] = decode_int(type_name, payload, pos)
        except CodecError as exc:
            raise ProtocolError('%s が欠けている' % name) from exc
        pos += codec.int_size(type_name)
    rest = payload[pos:]
    if exact and rest:
        raise ProtocolError('余分な %d byte がある' % len(rest))
    return values, rest


_TID = ('transaction_id', 'U14')
_FID = ('function_id', 'U14')
_PORT = ('port', 'U7')
_SUB = ('subscription_id', 'U42')

_REQUEST_LAYOUTS = {
    Command.HELLO: (_TID,),
    Command.MODEL_ID: (_TID,),
    Command.DEVICE_ID: (_TID,),
    Command.FIRMWARE_VERSION: (_TID,),
    Command.CAPABILITY: (_TID, ('index', 'U7')),
    Command.CHANNEL_STATUS: (_TID,),
    Command.CHANNEL_ELECTRICAL: (_TID, _FID, _PORT),
    Command.PORT_NAME: (_TID, _PORT),
    Command.KEEPALIVE: (_TID,),
    Command.READ: (_TID, _FID, _PORT),
    Command.INPUT_SUBSCRIBE: (_TID, _FID, _PORT, _SUB),
    Command.INPUT_UNSUBSCRIBE: (_TID, _FID, _PORT, _SUB),
    Command.WRITE: (_TID, _FID, _PORT),
    Command.PORT_RELEASE: (_TID, _PORT),
}

#: リクエストのペイロード長（WRITE は最小値）
REQUEST_PAYLOAD_LENGTH = {
    command: sum(codec.int_size(t) for _, t in layout)
    for command, layout in _REQUEST_LAYOUTS.items()
}


def parse_request(frame):
    """ホスト → デバイスのメッセージを Message にする。

    frame は Frame か、F0 〜 F7 のバイト列。WRITE の値は fields['value']（bytes）。
    WRITE 以外で、定義されたフィールドの後ろに続く byte は読み飛ばす（5.14.2）。
    """
    if not isinstance(frame, Frame):
        frame = decode_frame(frame)
    layout = _REQUEST_LAYOUTS.get(frame.command)
    if layout is None:
        raise ProtocolError('リクエストではないコマンド: %s' % command_name(frame.command))
    is_write = frame.command == Command.WRITE
    values, rest = _fields(frame.payload, layout, exact=False)
    if is_write:
        values['value'] = bytes(rest)
    return Message(Command(frame.command), **values)


_ECHO = (_TID, ('request_command', 'U7'), _FID, _PORT)

_RESPONSE_LAYOUTS = {
    Command.HELLO: (_TID, ('version_minor', 'U7'), ('function_table_revision', 'U14')),
    Command.KEEPALIVE: (_TID,),
    Command.ACK: _ECHO,
    Command.ERROR: _ECHO + (('error_code', 'U7'),),
    Command.PENDING: _ECHO + (('wait', 'U14'),),
    Command.INPUT_SUBSCRIBE: (_TID, _FID, _PORT, _SUB, ('event_number', 'U28'),
                              ('device_time', 'U42'), ('value', 'U7')),
    Command.INPUT_UNSUBSCRIBE: (_TID, _FID, _PORT, _SUB),
    Command.INPUT_EVENT: (_SUB, ('event_number', 'U28'), _FID, _PORT,
                          ('device_time', 'U42'), ('value', 'U7')),
}

_STRING_FIELD = {
    Command.MODEL_ID: 'model_id',
    Command.DEVICE_ID: 'device_id',
    Command.FIRMWARE_VERSION: 'firmware_version',
}


def parse_response(frame):
    """デバイス → ホストのメッセージ（レスポンスと通知）を Message にする。

    既知の欄の後ろに付いた未知の末尾フィールドは読み飛ばす（5.4）。
    欄が足りない、値が規定に合わないなどの不正は ProtocolError。
    """
    if not isinstance(frame, Frame):
        frame = decode_frame(frame)
    command, payload = frame.command, frame.payload
    try:
        command = Command(command)
    except ValueError:
        raise ProtocolError('知らないコマンド: 0x%02X' % command) from None

    if command in _RESPONSE_LAYOUTS:
        values, _ = _fields(payload, _RESPONSE_LAYOUTS[command], exact=False)
        return Message(command, **values)

    if command in _STRING_FIELD:
        values, rest = _fields(payload, (_TID,), exact=False)
        if not 1 <= len(rest) <= MAX_STRING_BYTES:
            raise ProtocolError('文字列は 1〜%d byte' % MAX_STRING_BYTES)
        try:
            values[_STRING_FIELD[command]] = codec.decode_ascii(rest)
        except CodecError as exc:
            raise ProtocolError(str(exc)) from exc
        return Message(command, **values)

    if command == Command.CAPABILITY:
        values, rest = _fields(payload, (_TID, ('total', 'U7'), ('index', 'U7'),
                                         ('descriptor_bytes', 'U7')), exact=False)
        size = values['descriptor_bytes']
        total, index = values['total'], values['index']
        if size == 0 or len(rest) % size:
            raise ProtocolError('ディスクリプター部分が descriptor_bytes の整数倍でない')
        count = len(rest) // size
        if total == 0:
            valid = index == 0 and count == 0
        else:
            valid = index < total and 1 <= count <= min(total - index,
                                                        max_descriptors(size))
        if not valid:
            raise ProtocolError('ディスクリプターの個数が total と index に合わない')
        values['raw_descriptors'] = [bytes(rest[i:i + size])
                                     for i in range(0, len(rest), size)]
        # この版の長さ（8 byte）でなければ、中身は解釈しない
        values['descriptors'] = (
            [ChannelDescriptor.decode(raw) for raw in values['raw_descriptors']]
            if size == DESCRIPTOR_BYTES else None)
        return Message(command, **values)

    if command == Command.CHANNEL_STATUS:
        values, rest = _fields(payload, (_TID, ('capability_revision', 'U14'),
                                         ('total', 'U7')), exact=False)
        total = values['total']
        if len(rest) < (total + 2) // 3:
            raise ProtocolError('利用状況の byte 数が total に足りない')
        values['statuses'] = unpack_channel_status(rest, total)
        return Message(command, **values)

    if command == Command.CHANNEL_ELECTRICAL:
        values, rest = _fields(payload, (_TID, _FID, _PORT, ('field_mask', 'U7')),
                               exact=False)
        values['electrical'] = decode_electrical(values['field_mask'], rest)
        return Message(command, **values)

    if command == Command.PORT_NAME:
        values, rest = _fields(payload, (_TID, _PORT), exact=False)
        if len(rest) > 2 * MAX_PORT_NAME_BYTES:
            raise ProtocolError('名前が UTF-8 で %d byte を超える' % MAX_PORT_NAME_BYTES)
        try:
            values['name'] = codec.decode_text(rest)
        except CodecError as exc:
            raise ProtocolError(str(exc)) from exc
        return Message(command, **values)

    if command == Command.READ:
        values, rest = _fields(payload, (_TID, _FID, _PORT), exact=False)
        values['value'] = bytes(rest)
        return Message(command, **values)

    raise ProtocolError('デバイスが送らないコマンド: %s' % command_name(command))


def error_fields_from_request(command, payload):
    """ERROR / PENDING に入れる (function_id, port) を、受信したペイロードから決める。

    その欄がないコマンド、欄が届いていない場合は 0x3FFF / 0x7F（5.14）。
    """
    function_id, port = NO_FUNCTION, NO_PORT
    if command in FUNCTION_PORT_COMMANDS:
        if len(payload) >= 4:
            function_id = decode_int('U14', payload, 2)
        if len(payload) >= 5:
            port = payload[4]
    elif command in PORT_ONLY_COMMANDS:
        if len(payload) >= 3:
            port = payload[2]
    return function_id, port
