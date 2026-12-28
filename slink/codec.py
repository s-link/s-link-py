"""データ型の符号化と復元（規格書 4.3）。

整数は下位から 7 bit ずつに分け、各 7 bit を 1 byte として送る。
符号付きの型は 2 の補数で表す。
"""

# 型名 → (byte 数, 符号付きか)
_INT_TYPES = {
    'U7': (1, False),
    'S7': (1, True),
    'U14': (2, False),
    'U28': (4, False),
    'S28': (4, True),
    'S35': (5, True),
    'U42': (6, False),
}

INT_TYPE_NAMES = tuple(_INT_TYPES)


class CodecError(ValueError):
    """符号化できない値、または復元できないバイト列。"""


def _spec(type_name):
    try:
        return _INT_TYPES[type_name]
    except KeyError:
        raise CodecError('知らない型: %r' % (type_name,)) from None


def int_size(type_name):
    """型の符号化後の byte 数を返す。"""
    return _spec(type_name)[0]


def int_range(type_name):
    """型で表せる (最小値, 最大値) を返す。"""
    size, signed = _spec(type_name)
    bits = 7 * size
    if signed:
        return -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    return 0, (1 << bits) - 1


def is_signed(type_name):
    """符号付きの型なら True。"""
    return _spec(type_name)[1]


def encode_int(type_name, value):
    """整数を、型に従ってバイト列にする。"""
    size, signed = _spec(type_name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CodecError('%s には整数を指定する: %r' % (type_name, value))
    low, high = int_range(type_name)
    if not low <= value <= high:
        raise CodecError('%s の範囲（%d〜%d）の外: %d' % (type_name, low, high, value))
    if value < 0:
        value += 1 << (7 * size)
    return bytes((value >> (7 * i)) & 0x7F for i in range(size))


def decode_int(type_name, data, offset=0):
    """バイト列の offset から、型に従って整数を復元する。"""
    size, signed = _spec(type_name)
    chunk = bytes(data[offset:offset + size])
    if len(chunk) != size:
        raise CodecError('%s には %d byte が要る（%d byte しかない）'
                         % (type_name, size, len(chunk)))
    value = 0
    for i, byte in enumerate(chunk):
        if byte > 0x7F:
            raise CodecError('データバイトの最上位ビットが 1: 0x%02X' % byte)
        value |= byte << (7 * i)
    if signed and value >= 1 << (7 * size - 1):
        value -= 1 << (7 * size)
    return value


def encode_ascii(text):
    """ASCII 型。表示可能な ASCII 文字（0x20–0x7E）を 1 文字 1 byte で送る。"""
    if not isinstance(text, str):
        raise CodecError('ASCII には文字列を指定する: %r' % (text,))
    out = bytearray()
    for ch in text:
        code = ord(ch)
        if not 0x20 <= code <= 0x7E:
            raise CodecError('ASCII 型で送れない文字: %r' % ch)
        out.append(code)
    return bytes(out)


def decode_ascii(data):
    """ASCII 型のバイト列を文字列に戻す。"""
    data = bytes(data)
    for byte in data:
        if not 0x20 <= byte <= 0x7E:
            raise CodecError('ASCII 型の範囲（0x20–0x7E）の外: 0x%02X' % byte)
    return data.decode('ascii')


def encode_text(text):
    """TEXT 型。UTF-8 の各 byte を、下位 4 bit、上位 4 bit の順に 2 byte で送る。"""
    if not isinstance(text, str):
        raise CodecError('TEXT には文字列を指定する: %r' % (text,))
    try:
        raw = text.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise CodecError('UTF-8 にできない文字列: %r' % (text,)) from exc
    out = bytearray()
    for byte in raw:
        out.append(byte & 0x0F)
        out.append((byte >> 4) & 0x0F)
    return bytes(out)


def decode_text(data):
    """TEXT 型のバイト列を文字列に戻す。"""
    data = bytes(data)
    if len(data) % 2:
        raise CodecError('TEXT 型の長さが奇数: %d byte' % len(data))
    raw = bytearray()
    for i in range(0, len(data), 2):
        low, high = data[i], data[i + 1]
        if low > 0x0F or high > 0x0F:
            raise CodecError('TEXT 型の各 byte は 0x00–0x0F: %02X %02X' % (low, high))
        raw.append(low | (high << 4))
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise CodecError('TEXT 型の中身が UTF-8 として不正') from exc


def to_hex(data):
    """バイト列を「F0 00 40」の形の文字列にする（表示・試験用）。"""
    return ' '.join('%02X' % b for b in bytes(data))


def from_hex(text):
    """「F0 00 40」の形の文字列をバイト列にする。区切りの「|」は無視する。"""
    return bytes(int(token, 16) for token in text.replace('|', ' ').split())
