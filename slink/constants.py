"""S-LiNK 2.0 の定数（規格書 4.1、5.1、5.3、5.14）。"""

from enum import IntEnum

SYSEX_START = 0xF0
SYSEX_END = 0xF7
MANUFACTURER_ID = bytes([0x00, 0x40, 0x08])
PROTOCOL_ID = 0x02
HEADER = bytes([SYSEX_START]) + MANUFACTURER_ID + bytes([PROTOCOL_ID])

MAX_PAYLOAD = 66          # ペイロードの上限（4.1）
MAX_VALUE_BYTES = 61      # 機能の値の上限（6.3）
MAX_STRING_BYTES = 64     # model_id などの上限（5.5〜5.7）
MAX_PORT_NAME_BYTES = 30  # PORT_NAME の名前の上限（UTF-8 の byte 数、5.11）

NO_FUNCTION = 0x3FFF      # function_id の「該当なし」
NO_PORT = 0x7F            # port の「該当なし」
MAX_TRANSACTION_ID = 0x3FFF

VERSION_MINOR = 2             # この実装が対応するマイナー版
FUNCTION_TABLE_REVISION = 1   # この実装が持つ機能表の改訂番号
DESCRIPTOR_BYTES = 8          # この版のチャンネルディスクリプターの長さ（5.8）

UNOFFICIAL_FUNCTION_FIRST = 0x3E00   # 非公式の機能番号（6.4）
UNOFFICIAL_FUNCTION_LAST = 0x3EFF

# 時間（箇条 8、箇条 9 の 20・29〜32）。単位は秒
DEVICE_RESPONSE_LIMIT = 0.1      # デバイスが最初の応答を返すまでの上限
HOST_SEND_INTERVAL_LIMIT = 1.0   # 維持中にホストが空けてよい送信間隔の上限
DEVICE_LINK_TIMEOUT = 2.0        # デバイスが通信途絶とみなすまでの時間
TRANSACTION_REUSE_DELAY = 1.0    # 期限切れの transaction_id を再利用するまでの時間
HELLO_TIMEOUT = 1.0              # HELLO の応答を待つ時間
HELLO_ATTEMPTS = 3               # HELLO の送信回数（最初の 1 回 + 再送 2 回）


class Command(IntEnum):
    """コマンド番号（5.1）。"""

    HELLO = 0x00
    MODEL_ID = 0x01
    DEVICE_ID = 0x02
    FIRMWARE_VERSION = 0x03
    CAPABILITY = 0x04
    CHANNEL_STATUS = 0x05
    CHANNEL_ELECTRICAL = 0x06
    PORT_NAME = 0x07
    KEEPALIVE = 0x08
    ACK = 0x09
    ERROR = 0x0A
    PENDING = 0x0B
    READ = 0x10
    INPUT_SUBSCRIBE = 0x11
    INPUT_UNSUBSCRIBE = 0x12
    INPUT_EVENT = 0x13
    WRITE = 0x20
    PORT_RELEASE = 0x21


#: デバイスだけが送るコマンド（5.14.2 の判定順 1）
DEVICE_ONLY_COMMANDS = frozenset(
    [Command.ACK, Command.ERROR, Command.PENDING, Command.INPUT_EVENT])

#: ホストが送るリクエスト
REQUEST_COMMANDS = frozenset(c for c in Command if c not in DEVICE_ONLY_COMMANDS)

#: 成功時に ACK が返るリクエスト（5.1.1）
ACK_COMMANDS = frozenset([Command.WRITE, Command.PORT_RELEASE])

#: リクエストの off 9–10 に function_id、off 11 に port があるコマンド
FUNCTION_PORT_COMMANDS = frozenset([
    Command.CHANNEL_ELECTRICAL, Command.READ, Command.INPUT_SUBSCRIBE,
    Command.INPUT_UNSUBSCRIBE, Command.WRITE])

#: リクエストの off 9 に port があるコマンド
PORT_ONLY_COMMANDS = frozenset([Command.PORT_NAME, Command.PORT_RELEASE])


class ErrorCode(IntEnum):
    """エラーコード（5.14）。"""

    BAD_REQUEST = 0x01
    UNSUPPORTED_FUNCTION_ID = 0x02
    BAD_PORT = 0x03
    NOT_PRESENT = 0x04
    MEASURE_FAILED = 0x05
    ROLE_CONFLICT = 0x06
    BUSY = 0x07
    DEVICE_RESET = 0x08
    UNSUPPORTED_COMMAND = 0x09
    CANCELLED = 0x0A
    CHANNEL_DISABLED = 0x0B


class ChannelStatus(IntEnum):
    """チャンネルの利用状況（5.9）。"""

    UNKNOWN = 0
    AVAILABLE = 1
    NOT_CONNECTED = 2
    DISABLED = 3


# flags のビット（5.8）
FLAG_OUTPUT = 0x01
FLAG_ZERO_OR_MAX = 0x04
FLAG_INTERNAL = 0x08
FLAG_EXTERNAL = 0x10
FLAG_PLACEMENT_MASK = 0x18
FLAG_NON_NEGATIVE = 0x20


def command_name(number):
    """コマンド番号を名前にする。知らない番号は 16 進数の文字列で返す。"""
    try:
        return Command(number).name
    except ValueError:
        return '0x%02X' % number


def error_name(code):
    """エラーコードを名前にする。知らないコードは 16 進数の文字列で返す。"""
    try:
        return ErrorCode(code).name
    except ValueError:
        return '0x%02X' % code
