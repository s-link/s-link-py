"""機能表（S-LiNK 2.0 機能表 版 0.6、function_table_revision 1）と、値の型・単位の変換。

- FunctionDef    機能 1 件の定義。値のバイト列 ⇔ 整数 ⇔ 物理量の変換を持つ
- FUNCTIONS      function_id → FunctionDef
- by_name(name)  識別子（'TEMP' など）から FunctionDef を得る
"""

from collections import namedtuple
from fractions import Fraction

from . import codec
from .codec import CodecError
from .constants import (FLAG_NON_NEGATIVE, FLAG_ZERO_OR_MAX, MAX_VALUE_BYTES,
                        UNOFFICIAL_FUNCTION_FIRST, UNOFFICIAL_FUNCTION_LAST)

FUNCTION_TABLE_VERSION = '0.6'

Field = namedtuple('Field', 'name type scaled')
Field.__doc__ = """payload の欄 1 つ。scaled が True の欄に exponent を適用する。"""


class ValueRangeError(ValueError):
    """WRITE の値が、その機能・そのチャンネルで受け付けられる範囲の外。"""


def parse_payload_spec(spec):
    """機能表の payload 列（'x / y / z S28' など）を [(名前, 型), ...] にする。

    複数の名前の後に型を 1 つだけ書いた場合は、その型を各欄に適用する（規格書 6.3）。
    """
    fields = []
    waiting = []
    for part in spec.split('/'):
        tokens = part.split()
        if len(tokens) == 1:
            waiting.append(tokens[0])
        elif len(tokens) == 2:
            codec.int_size(tokens[1])
            for name in waiting + [tokens[0]]:
                fields.append((name, tokens[1]))
            waiting = []
        else:
            raise ValueError('payload の書き方が不正: %r' % spec)
    if waiting or not fields:
        raise ValueError('payload の最後の欄に型がない: %r' % spec)
    return fields


def _scale(exponent):
    return Fraction(10) ** exponent


class FunctionDef:
    """機能 1 件の定義。

    function_id  機能番号
    name         識別子（'TEMP' など）
    label_ja / label_en  表示名
    access       'read'（入力機能）か 'write'（出力機能）
    kind         'adc' / 'quantity' / 'boolean' / 'color'
    unit         kind が quantity のときの単位。それ以外は None
    fields       payload の欄（Field）の並び
    example_exponent  機能表の「指数（例）」。参考値。実際の指数は CAPABILITY で得る
    write_range  説明欄が定める有効範囲 (最小, 最大)。物理量の単位。なければ None
    """

    def __init__(self, function_id, name, label_ja, label_en, access, kind, unit,
                 payload, example_exponent=0, unscaled=(), write_range=None):
        if access not in ('read', 'write'):
            raise ValueError('access は read か write')
        if kind not in ('adc', 'quantity', 'boolean', 'color'):
            raise ValueError('知らない kind: %r' % (kind,))
        self.function_id = function_id
        self.name = name
        self.label_ja = label_ja
        self.label_en = label_en
        self.access = access
        self.kind = kind
        self.unit = unit if kind == 'quantity' else None
        self.payload = payload
        self.example_exponent = example_exponent
        self.write_range = write_range
        self.fields = tuple(
            Field(n, t, kind == 'quantity' and n not in unscaled)
            for n, t in parse_payload_spec(payload))
        self.value_size = sum(codec.int_size(f.type) for f in self.fields)
        if self.value_size > MAX_VALUE_BYTES:
            raise ValueError('値が %d byte を超える' % MAX_VALUE_BYTES)

    def __repr__(self):
        return 'FunctionDef(0x%04X %s)' % (self.function_id, self.name)

    @property
    def is_output(self):
        return self.access == 'write'

    @property
    def is_unofficial(self):
        return UNOFFICIAL_FUNCTION_FIRST <= self.function_id <= UNOFFICIAL_FUNCTION_LAST

    @property
    def subscribable(self):
        """入力値の変化通知の対象か（kind が boolean で access が read、規格書 5.17）。"""
        return self.kind == 'boolean' and self.access == 'read'

    # ---- バイト列 ⇔ 整数

    def _as_mapping(self, values):
        """1 つの値、並び、辞書のどれで渡されても、欄の名前 → 値の辞書にする。"""
        names = [f.name for f in self.fields]
        if isinstance(values, dict):
            if set(values) != set(names):
                raise ValueError('%s の欄は %s' % (self.name, ' / '.join(names)))
            return dict(values)
        if isinstance(values, (list, tuple)):
            if len(values) != len(names):
                raise ValueError('%s の欄は %s' % (self.name, ' / '.join(names)))
            return dict(zip(names, values))
        if len(names) != 1:
            raise ValueError('%s には %s を指定する' % (self.name, ' / '.join(names)))
        return {names[0]: values}

    def encode_raw(self, values):
        """送受信する整数（欄ごと）を、値のバイト列にする。"""
        mapping = self._as_mapping(values)
        return b''.join(codec.encode_int(f.type, mapping[f.name]) for f in self.fields)

    def decode_raw(self, data):
        """値のバイト列を、欄の名前 → 整数の辞書にする。

        既知の欄の後ろの余分な byte は読み飛ばす。足りなければ CodecError。
        """
        data = bytes(data)
        if len(data) < self.value_size:
            raise CodecError('%s の値は %d byte（%d byte しかない）'
                             % (self.name, self.value_size, len(data)))
        out = {}
        pos = 0
        for f in self.fields:
            out[f.name] = codec.decode_int(f.type, data, pos)
            pos += codec.int_size(f.type)
        return out

    # ---- 整数 ⇔ 物理量

    def to_physical(self, raw, exponent=0):
        """整数の辞書を物理量にする。exponent を適用する欄は 値 × 10^exponent（float）。

        exponent を適用しない欄（count、speed、boolean、adc、color）は整数のまま。
        """
        mapping = self._as_mapping(raw)
        scale = _scale(exponent)
        return {f.name: float(mapping[f.name] * scale) if f.scaled else mapping[f.name]
                for f in self.fields}

    def from_physical(self, values, exponent=0):
        """物理量を、送受信する整数の辞書にする。exponent を適用する欄は 値 ÷ 10^exponent。

        割り切れないときは、最も近い整数に丸める（ちょうど中間なら偶数へ）。
        """
        mapping = self._as_mapping(values)
        scale = _scale(exponent)
        out = {}
        for f in self.fields:
            value = mapping[f.name]
            if isinstance(value, bool):
                value = int(value)
            if f.scaled:
                if isinstance(value, float):
                    value = Fraction(repr(value))
                out[f.name] = round(Fraction(value) / scale)
            else:
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                if not isinstance(value, int):
                    raise ValueError('%s の %s には整数を指定する' % (self.name, f.name))
                out[f.name] = value
        return out

    # ---- WRITE の値の検査（規格書 5.18）

    def check_write(self, raw, flags=0, exponent=0):
        """WRITE で送る整数が受け付けられる値かを確かめる。だめなら ValueRangeError。

        確かめるのは、型の範囲、説明欄が定める有効範囲、boolean の 0 / 1、
        flags の bit2（0 と最大値だけ）と bit5（符号付きの欄は 0 以上だけ）。
        """
        mapping = self._as_mapping(raw)
        scale = _scale(exponent)
        for f in self.fields:
            value = mapping[f.name]
            try:
                codec.encode_int(f.type, value)
            except CodecError as exc:
                raise ValueRangeError(str(exc)) from exc
            if self.kind == 'boolean' and value not in (0, 1):
                raise ValueRangeError('%s は 0 か 1' % self.name)
            if flags & FLAG_NON_NEGATIVE and codec.is_signed(f.type) and value < 0:
                raise ValueRangeError('このチャンネルの %s は 0 以上だけ（flags bit5）'
                                      % f.name)
            if f.scaled and self.write_range is not None:
                low, high = self.write_range
                physical = value * scale
                if not low <= physical <= high:
                    raise ValueRangeError('%s の有効範囲は %s〜%s %s'
                                          % (self.name, low, high, self.unit))
                if flags & FLAG_ZERO_OR_MAX and physical not in (0, high):
                    raise ValueRangeError('このチャンネルの %s は 0 か %s だけ（flags bit2）'
                                          % (self.name, high))
        return mapping


def adc_to_millivolts(value, bits, reference_mv):
    """A/D 値を ADC 入力の電圧（mV）に直す（規格書 5.16.1）。

    bits か reference_mv が 0 のときは換算できないので None。
    """
    if not bits or not reference_mv:
        return None
    return value * reference_mv / ((1 << bits) - 1)


def elapsed_device_time(earlier, later):
    """2 つの device_time（µs）の差を求める。U42 の周回をまたいでもよい（規格書 5.17）。"""
    return (later - earlier) % (1 << 42)


# function_id, name, 表示名, English, access, kind, 単位, payload, 指数（例）
_TABLE = (
    # 生の値
    (0x0100, 'DIGITAL_IN', 'デジタル入力', 'Digital input', 'read', 'boolean', None, 'value U7', 0),
    (0x0101, 'DIGITAL_IN_PU', 'デジタル入力（プルアップ）', 'Digital input, pull-up', 'read', 'boolean', None, 'value U7', 0),
    (0x0102, 'ANALOG_IN', 'アナログ入力', 'Analog input', 'read', 'adc', None, 'value U28', 0),
    # 電気・磁気・時間
    (0x0200, 'VOLT', '電圧', 'Voltage', 'read', 'quantity', 'V', 'value S28', -3),
    (0x0201, 'VOLT_RMS', '電圧（実効値）', 'Root mean square voltage', 'read', 'quantity', 'V', 'value U28', -3),
    (0x0202, 'CURRENT', '電流', 'Current', 'read', 'quantity', 'A', 'value S28', -6),
    (0x0203, 'CURRENT_RMS', '電流（実効値）', 'Root mean square current', 'read', 'quantity', 'A', 'value U28', -6),
    (0x0204, 'RESIST', '抵抗', 'Resistance', 'read', 'quantity', 'ohm', 'value U28', -2),
    (0x0205, 'CAP', '静電容量', 'Capacitance', 'read', 'quantity', 'F', 'value U28', -10),
    (0x0206, 'IND', 'インダクタンス', 'Inductance', 'read', 'quantity', 'H', 'value U28', -7),
    (0x0207, 'POWER', '電力', 'Power', 'read', 'quantity', 'W', 'value S28', -3),
    (0x0208, 'ENERGY', '電力量', 'Energy', 'read', 'quantity', 'J', 'value S28', -1),
    (0x0209, 'EFIELD', '電界', 'Electric field', 'read', 'quantity', 'V/m', 'value S28', -1),
    (0x020A, 'MAG', '磁束密度', 'Magnetic flux density', 'read', 'quantity', 'T', 'x / y / z S28', -8),
    (0x020B, 'FREQ', '周波数', 'Frequency', 'read', 'quantity', 'Hz', 'value U28', -2),
    (0x020C, 'GATE_TIME', '通過時間', 'Gate time', 'read', 'quantity', 's', 'duration U28 / count U14', -6),
    # 環境
    (0x0300, 'ILLUM', '明るさ', 'Illuminance', 'read', 'quantity', 'lx', 'value U28', -2),
    (0x0301, 'UV', '紫外線', 'Ultraviolet index', 'read', 'quantity', '1', 'value U14', -1),
    (0x0302, 'WAVELENGTH', '波長', 'Wavelength', 'read', 'quantity', 'nm', 'value U14', -1),
    (0x0303, 'REFRACT', '屈折率', 'Refractive index', 'read', 'quantity', '1', 'value U28', -5),
    (0x0304, 'TEMP', '温度', 'Temperature', 'read', 'quantity', 'degC', 'value S28', -2),
    (0x0305, 'HUMID', '湿度', 'Humidity', 'read', 'quantity', 'percentRH', 'value U14', -2),
    (0x0306, 'PRESS', '気圧', 'Pressure', 'read', 'quantity', 'hPa', 'value U28', -2),
    (0x0307, 'DIFF_PRESS', '差圧', 'Differential pressure', 'read', 'quantity', 'hPa', 'value S28', -4),
    (0x0308, 'CO2', '二酸化炭素', 'Carbon dioxide', 'read', 'quantity', 'ppm', 'value U28', 0),
    (0x0309, 'O2', '酸素', 'Oxygen', 'read', 'quantity', 'percent', 'value U14', -2),
    (0x030A, 'PH', 'pH', 'pH', 'read', 'quantity', '1', 'value U14', -2),
    (0x030B, 'ORP', '酸化還元電位', 'Redox potential', 'read', 'quantity', 'V', 'value S28', -4),
    (0x030C, 'DO', '溶存酸素', 'Dissolved oxygen', 'read', 'quantity', 'mg/L', 'value U14', -2),
    (0x030D, 'TURB', '濁度', 'Turbidity', 'read', 'quantity', 'FNU', 'value U14', -1),
    (0x030E, 'EC', '導電率', 'Conductivity', 'read', 'quantity', 'S/m', 'value U28', -4),
    # 力学・運動
    (0x0400, 'DIST', '距離', 'Distance', 'read', 'quantity', 'mm', 'value U28', -1),
    (0x0401, 'DISP', '変位', 'Displacement', 'read', 'quantity', 'mm', 'value S28', -2),
    (0x0402, 'SPEED', '速度', 'Velocity', 'read', 'quantity', 'm/s', 'value S28', -3),
    (0x0403, 'ACCEL', '加速度', 'Acceleration', 'read', 'quantity', 'm/s2', 'x / y / z S28', -4),
    (0x0404, 'GYRO', '角速度', 'Angular rate', 'read', 'quantity', 'deg/s', 'x / y / z S28', -2),
    (0x0405, 'ANG_ACCEL', '角加速度', 'Angular acceleration', 'read', 'quantity', 'deg/s2', 'x / y / z S28', -1),
    (0x0406, 'FORCE', '力', 'Force', 'read', 'quantity', 'N', 'value S28', -3),
    (0x0407, 'TORQUE', 'トルク', 'Torque', 'read', 'quantity', 'N·m', 'value S28', -4),
    (0x0408, 'STRAIN', 'ひずみ', 'Strain', 'read', 'quantity', '1', 'value S28', -7),
    (0x0409, 'MASS', '質量', 'Mass', 'read', 'quantity', 'kg', 'value S28', -6),
    (0x040A, 'ENCODER', '回転量', 'Rotation', 'read', 'quantity', 'deg', 'value S28', -1),
    (0x040B, 'POSITION', '位置', 'Position', 'read', 'quantity', 'mm', 'x / y / z S28', 0),
    (0x040C, 'GEO_POSITION', '緯度・経度', 'Geographic position', 'read', 'quantity', 'deg', 'latitude / longitude S35', -7),
    # 検知・操作・生体
    (0x0500, 'BUTTON', 'ボタン', 'Button', 'read', 'boolean', None, 'value U7', 0),
    (0x0501, 'POT', 'つまみの位置', 'Potentiometer', 'read', 'quantity', 'percent', 'value U14', -2),
    (0x0502, 'PIR', '人の検知', 'Passive infrared motion detection', 'read', 'boolean', None, 'value U7', 0),
    (0x0503, 'PROXIMITY', '近接', 'Proximity', 'read', 'boolean', None, 'value U7', 0),
    (0x0504, 'MAGNET_NEAR', '磁気近接', 'Magnet proximity', 'read', 'boolean', None, 'value U7', 0),
    (0x0505, 'HEART', '心拍', 'Heart rate', 'read', 'quantity', 'bpm', 'value U14', 0),
    # 出力機能
    (0x1000, 'LEVEL', '出力の強さ', 'Output level', 'write', 'quantity', 'percent', 'value U14', -2),
    (0x1001, 'SERVO', 'サーボモーター', 'Servo motor', 'write', 'quantity', 'deg', 'angle U14', -1),
    (0x1002, 'VOLT_OUT', '電圧を出す', 'Voltage output', 'write', 'quantity', 'V', 'value S28', -3),
    (0x1003, 'RELAY', '制御スイッチ（リレー）', 'Relay', 'write', 'boolean', None, 'value U7', 0),
    (0x1004, 'MOTOR', 'モーター', 'Motor', 'write', 'quantity', 'percent', 'value S28', -2),
    (0x1005, 'PUMP', 'ポンプ', 'Pump', 'write', 'quantity', 'percent', 'value U14', -2),
    (0x1006, 'FAN', '送風', 'Fan', 'write', 'quantity', 'percent', 'value U14', -2),
    (0x1007, 'VIBRATOR', '振動', 'Vibration', 'write', 'quantity', 'percent', 'value U14', -2),
    (0x1008, 'ELECTROMAG', '電磁石', 'Electromagnet', 'write', 'quantity', 'percent', 'value U14', -2),
    (0x1009, 'SOLENOID', '押し出し', 'Solenoid', 'write', 'boolean', None, 'value U7', 0),
    (0x100A, 'STEPPER', 'ステッピングモーター', 'Stepper', 'write', 'quantity', 'deg', 'angle S28 / speed U14', -1),
    (0x100B, 'RGB', 'フルカラー LED', 'RGB LED', 'write', 'color', None, 'index U14 / r / g / b U7', 0),
    (0x100C, 'HEATER', '加熱・冷却', 'Heater / cooler', 'write', 'quantity', 'percent', 'value S28', -2),
)

# 単位が違うので exponent を適用しない欄（機能表の説明欄）
_UNSCALED = {'GATE_TIME': ('count',), 'STEPPER': ('speed',)}

# 説明欄が定める有効範囲（物理量）
_WRITE_RANGE = {
    'LEVEL': (0, 100), 'SERVO': (0, 180), 'MOTOR': (-100, 100), 'PUMP': (0, 100),
    'FAN': (0, 100), 'VIBRATOR': (0, 100), 'ELECTROMAG': (0, 100),
    'HEATER': (-100, 100),
}

#: boolean の値の意味（機能表）。name → (0 の意味, 1 の意味)
BOOLEAN_MEANINGS = {
    'DIGITAL_IN': ('Low', 'High'),
    'DIGITAL_IN_PU': ('Low', 'High'),
    'BUTTON': ('離している', '押している'),
    'PIR': ('検知なし', '検知あり'),
    'PROXIMITY': ('物なし', '物あり'),
    'MAGNET_NEAR': ('磁石なし', '磁石あり'),
    'RELAY': ('開く', '閉じる'),
    'SOLENOID': ('戻す', '押す'),
}

FUNCTIONS = {}
_BY_NAME = {}
for _row in _TABLE:
    _def = FunctionDef(*_row, unscaled=_UNSCALED.get(_row[1], ()),
                       write_range=_WRITE_RANGE.get(_row[1]))
    FUNCTIONS[_def.function_id] = _def
    _BY_NAME[_def.name] = _def
del _row, _def


def by_name(name):
    """識別子（'TEMP' など）から FunctionDef を得る。なければ KeyError。"""
    return _BY_NAME[name]


def get(function):
    """機能番号、識別子、FunctionDef のどれからでも FunctionDef を得る。なければ None。"""
    if isinstance(function, FunctionDef):
        return function
    if isinstance(function, str):
        return _BY_NAME.get(function)
    return FUNCTIONS.get(function)


def function_id_of(function):
    """機能番号、識別子、FunctionDef のどれからでも機能番号を得る。"""
    if isinstance(function, FunctionDef):
        return function.function_id
    if isinstance(function, str):
        return _BY_NAME[function].function_id
    return int(function)
