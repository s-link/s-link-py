"""受信ストリームから S-LiNK のメッセージを取り出す（規格書 4.4、5.14.1）。

USB-MIDI Event Packet と MIDI バイト列の相互変換も、ここに置く。
"""

from collections import namedtuple

from .constants import (HEADER, MANUFACTURER_ID, MAX_PAYLOAD, PROTOCOL_ID,
                        SYSEX_END, SYSEX_START)


class Received(namedtuple('Received',
                          'command payload ok declared_length actual_length')):
    """F7 まで受信した S-LiNK メッセージ 1 件。

    command          コマンド番号（off 5）
    payload          受信したペイロード。ok が False のときは、先頭の一部だけのことがある
    ok               payload_length が 66 以下で、実際の長さと一致したら True
    declared_length  payload_length の値。長さフィールドがなければ None
    actual_length    実際に受信したペイロードの byte 数
    """

    __slots__ = ()

    @property
    def message(self):
        """F0 〜 F7 のバイト列（ok のときだけ）。System Real Time は含まない。"""
        if not self.ok:
            raise ValueError('長さが不正なメッセージ')
        return (HEADER + bytes([self.command, len(self.payload)])
                + self.payload + bytes([SYSEX_END]))


_IDLE, _HEADER, _PAYLOAD, _SKIP = range(4)
_EXPECTED_PREFIX = MANUFACTURER_ID + bytes([PROTOCOL_ID])


class SysExReassembler:
    """接続ごとに 1 つ持つ、SysEx の組み立て器。

    feed() に、受信したバイト列を届いた順に渡す。区切りはどこでもよい。
    F7 まで届いた S-LiNK メッセージを Received のリストで返す。

    - System Real Time（0xF8–0xFF）は切り分け、位置と長さに数えない
    - Manufacturer ID か Protocol ID が違う SysEx は、終端まで読み飛ばす
    - System Real Time 以外のステータスが F7 より先に来たら、途中の SysEx を捨てる
    - 宣言した長さや上限を超えた分は蓄積しない
    """

    def __init__(self):
        self.stats = {'realtime': 0, 'foreign': 0, 'interrupted': 0,
                      'incomplete_header': 0}
        self._state = _IDLE
        self._header = bytearray()
        self._payload = bytearray()
        self._count = 0

    def reset(self):
        """組み立て途中のデータを捨てる（切断時など）。"""
        self._state = _IDLE
        self._header = bytearray()
        self._payload = bytearray()
        self._count = 0

    def feed(self, data):
        out = []
        for byte in bytes(data):
            if byte >= 0xF8:
                self.stats['realtime'] += 1
                continue
            if byte == SYSEX_START:
                if self._state != _IDLE:
                    self.stats['interrupted'] += 1
                self.reset()
                self._state = _HEADER
            elif byte == SYSEX_END:
                received = self._finish()
                if received is not None:
                    out.append(received)
                self.reset()
            elif byte >= 0x80:
                if self._state != _IDLE:
                    self.stats['interrupted'] += 1
                self.reset()
            elif self._state == _HEADER:
                self._header.append(byte)
                index = len(self._header) - 1
                if index < 4 and byte != _EXPECTED_PREFIX[index]:
                    self._state = _SKIP
                    self.stats['foreign'] += 1
                elif len(self._header) == 6:
                    self._state = _PAYLOAD
            elif self._state == _PAYLOAD:
                self._count += 1
                limit = min(self._header[5], MAX_PAYLOAD)
                if self._count <= limit or len(self._payload) < 2:
                    self._payload.append(byte)
            # _IDLE と _SKIP のデータバイトは捨てる
        return out

    def _finish(self):
        if self._state == _PAYLOAD:
            declared = self._header[5]
            ok = declared <= MAX_PAYLOAD and self._count == declared
            return Received(self._header[4], bytes(self._payload), ok,
                            declared, self._count)
        if self._state == _HEADER:
            if len(self._header) == 5:
                # 長さフィールドがない
                return Received(self._header[4], b'', False, None, 0)
            self.stats['incomplete_header'] += 1
        return None


def strip_realtime(data):
    """バイト列から System Real Time（0xF8–0xFF）を取り除く。"""
    return bytes(b for b in bytes(data) if b < 0xF8)


def to_usb_midi_packets(message, cable=0):
    """SysEx メッセージ 1 件を USB-MIDI Event Packet（4 byte ずつ）にする。

    途中のパケットは CIN 0x4、最後のパケットは入る byte 数（1〜3）に応じて
    CIN 0x5 / 0x6 / 0x7。未使用の byte は 0。
    """
    message = bytes(message)
    if len(message) < 2 or message[0] != SYSEX_START or message[-1] != SYSEX_END:
        raise ValueError('F0 で始まり F7 で終わる SysEx を渡す')
    if not 0 <= cable <= 15:
        raise ValueError('Cable Number は 0〜15')
    out = bytearray()
    pos = 0
    while len(message) - pos > 3:
        out.append((cable << 4) | 0x4)
        out += message[pos:pos + 3]
        pos += 3
    rest = message[pos:]
    out.append((cable << 4) | (0x4 + len(rest)))
    out += rest + bytes(3 - len(rest))
    return bytes(out)


# CIN → そのパケットに入っている MIDI の byte 数。0x0 と 0x1 は予約
_CIN_LENGTH = {0x2: 2, 0x3: 3, 0x4: 3, 0x5: 1, 0x6: 2, 0x7: 3, 0x8: 3, 0x9: 3,
               0xA: 3, 0xB: 3, 0xC: 2, 0xD: 2, 0xE: 3, 0xF: 1}


def from_usb_midi_packets(packets, cable=0):
    """USB-MIDI Event Packet の列から、指定した Cable Number の MIDI バイトを取り出す。

    ヘッダー（Cable Number / CIN）と未使用の byte を除く。
    """
    packets = bytes(packets)
    if len(packets) % 4:
        raise ValueError('USB-MIDI Event Packet は 4 byte の倍数')
    out = bytearray()
    for i in range(0, len(packets), 4):
        head = packets[i]
        if head >> 4 != cable:
            continue
        length = _CIN_LENGTH.get(head & 0x0F, 0)
        out += packets[i + 1:i + 1 + length]
    return bytes(out)
