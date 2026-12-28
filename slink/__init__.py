"""s-link-py: S-LiNK 2.0 のホスト側ライブラリ（Python の標準ライブラリだけで動く）。

    slink.codec       データ型の符号化と復元（規格書 4.3）
    slink.framing     受信ストリームの組み立て、USB-MIDI Event Packet（4.4）
    slink.messages    メッセージの組み立てと解釈（箇条 5）
    slink.functions   機能表と、値の型・単位の変換（機能表、箇条 6）
    slink.host        接続、リクエストと応答の対応付け、期限、維持送信、探索
    slink.transport   MIDI の入出力と時計の差しかえ口
    slink.simulator   試験用の模擬デバイス
"""

from .constants import ChannelStatus, Command, ErrorCode
from .functions import FUNCTIONS, FunctionDef, ValueRangeError
from .host import (ChannelListChanged, Connection, DeviceError, DiscoveryResult,
                   InputEvent, NotSentError, RequestTimeout, SLinkError,
                   TransactionIdAllocator, UnsupportedDescriptorError,
                   UnsupportedVersionError, discover)
from .messages import ChannelDescriptor, Message, ProtocolError
from .transport import ManualClock, MidiInput, MidiOutput, SystemClock

__version__ = '0.1.0'

__all__ = [
    'ChannelDescriptor', 'ChannelListChanged', 'ChannelStatus', 'Command',
    'Connection', 'DeviceError', 'DiscoveryResult', 'ErrorCode', 'FUNCTIONS',
    'FunctionDef', 'InputEvent', 'ManualClock', 'Message', 'MidiInput',
    'MidiOutput', 'NotSentError', 'ProtocolError', 'RequestTimeout', 'SLinkError',
    'SystemClock', 'TransactionIdAllocator', 'UnsupportedDescriptorError',
    'UnsupportedVersionError', 'ValueRangeError', 'discover',
]
