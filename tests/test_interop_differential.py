"""同じリクエストを、s-link-py の模擬デバイスと s-link-js のシミュレーターに送り、
応答のバイト列を比べる。

2 つは、同じ規格書から別々に作られた。応答が食いちがう箇所は、規格の読み方が
分かれた箇所である。食いちがいは KNOWN_DIFFERENCES に理由つきで書いておき、
一覧が変わったら（減っても増えても）試験が落ちるようにしてある。

食いちがいの中身を見るには、s-link-py の直下で次を実行する。

    python3 -m tests.test_interop_differential
"""

import unittest

from slink import functions as ftable
from slink.constants import HEADER, Command as C
from slink.simulator import SimChannel, SimulatedDevice
from slink.transport import ManualClock

from . import interop_support as js

TEMP, ACCEL, ANALOG_IN, MOTOR = 0x0304, 0x0403, 0x0102, 0x1004
BUTTON = ftable.function_id_of('BUTTON')
SERVO = ftable.function_id_of('SERVO')

# ---------------------------------------------------------------- 機器の構成
# test-vectors.json の例の機器に、ボタン・サーボ・時間のかかる温度センサーを足したもの。


def make_py_device(clock):
    return SimulatedDevice(clock, [
        SimChannel('TEMP', 0, flags=8, exponent=-2, value=2350),
        SimChannel('ACCEL', 1, flags=8, exponent=-4, value=(1234, -567, 98066)),
        SimChannel('ANALOG_IN', 2, flags=16, bits=12, reference_mv=3300, value=2048),
        SimChannel('TEMP', 2, flags=16, exponent=-2, present=False),
        SimChannel('MOTOR', 3, flags=17, exponent=-2),
        SimChannel('BUTTON', 4, flags=16, value=0),
        SimChannel('SERVO', 5, flags=17, exponent=-1),
        SimChannel('TEMP', 6, flags=16, exponent=-2, value=2000, delay=0.3),
    ], model_id='org.example.simulator', device_id='A1', firmware_version='1.0.0',
        unimplemented=['PORT_NAME'])


JS_CONFIG = {
    'modelId': 'org.example.simulator', 'deviceId': 'A1', 'firmwareVersion': '1.0.0',
    'portNames': None,
    'channels': [
        {'function': 'TEMP', 'port': 0, 'placement': 'builtin', 'exponent': -2, 'value': 23.5},
        {'function': 'ACCEL', 'port': 1, 'placement': 'builtin', 'exponent': -4,
         'value': {'x': 0.1234, 'y': -0.0567, 'z': 9.8066}},
        {'function': 'ANALOG_IN', 'port': 2, 'placement': 'external', 'exponent': 0,
         'bits': 12, 'referenceMv': 3300, 'value': 2048},
        {'function': 'TEMP', 'port': 2, 'placement': 'external', 'exponent': -2,
         'status': 'absent'},
        {'function': 'MOTOR', 'port': 3, 'placement': 'external', 'exponent': -2},
        {'function': 'BUTTON', 'port': 4, 'placement': 'external', 'exponent': 0, 'value': 0},
        {'function': 'SERVO', 'port': 5, 'placement': 'external', 'exponent': -1},
        {'function': 'TEMP', 'port': 6, 'placement': 'external', 'exponent': -2,
         'value': 20, 'delayMs': 300},
    ],
}

# ---------------------------------------------------------------- バイト列の組み立て


def u14(n):
    return [n & 0x7F, (n >> 7) & 0x7F]


def u42(n):
    return [(n >> (7 * i)) & 0x7F for i in range(6)]


def frame(command, payload, declared=None):
    """メッセージ 1 件。declared を渡すと、payload_length に実際と違う値を入れる。"""
    length = len(payload) if declared is None else declared
    return bytes(HEADER) + bytes([command, length]) + bytes(payload) + b'\xF7'


def value_bytes(name, value):
    function = ftable.get(name)
    return list(function.encode_raw(function._as_mapping(value)))


def tx(label, command, payload, declared=None):
    return ('tx', label, frame(command, payload, declared))


def read(tid, fid, port):
    return tx('READ', C.READ, u14(tid) + u14(fid) + [port])


def write(tid, fid, port, value):
    return tx('WRITE', C.WRITE, u14(tid) + u14(fid) + [port] + value)


def subscribe(tid, fid, port, sub_id, command=C.INPUT_SUBSCRIBE):
    return tx(C(command).name, command, u14(tid) + u14(fid) + [port] + u42(sub_id))


PREPARE = [
    tx('HELLO', C.HELLO, u14(1)),
    tx('CAPABILITY 0', C.CAPABILITY, u14(2) + [0]),
]

# ---------------------------------------------------------------- 送る手順
# 名前 → (最初に一覧を取得しておくか, 手順)。手順は ('tx', ラベル, バイト列)、
# ('advance', ms)、('button', 値) の並び。

SCENARIOS = {
    # --- 正常系
    'information': (False, [
        tx('HELLO', C.HELLO, u14(1)),
        tx('MODEL_ID', C.MODEL_ID, u14(2)),
        tx('DEVICE_ID', C.DEVICE_ID, u14(3)),
        tx('FIRMWARE_VERSION', C.FIRMWARE_VERSION, u14(4)),
        tx('PORT_NAME（未実装）', C.PORT_NAME, u14(5) + [3]),
        tx('KEEPALIVE', C.KEEPALIVE, u14(6)),
    ]),
    'capability': (False, [
        tx('CAPABILITY 0', C.CAPABILITY, u14(1) + [0]),
        tx('CAPABILITY 7', C.CAPABILITY, u14(2) + [7]),
        tx('CAPABILITY 8（総数と同じ）', C.CAPABILITY, u14(3) + [8]),
        tx('CAPABILITY 9（総数を超える）', C.CAPABILITY, u14(4) + [9]),
        tx('CHANNEL_STATUS', C.CHANNEL_STATUS, u14(5)),
    ]),
    'read': (True, [
        read(10, TEMP, 0), read(11, ACCEL, 1), read(12, ANALOG_IN, 2),
        read(13, BUTTON, 4),
    ]),
    'write and release': (True, [
        write(10, MOTOR, 3, value_bytes('MOTOR', 5000)),
        write(11, SERVO, 5, value_bytes('SERVO', 900)),
        tx('PORT_RELEASE 3', C.PORT_RELEASE, u14(12) + [3]),
        tx('PORT_RELEASE 3（2 回目）', C.PORT_RELEASE, u14(13) + [3]),
        tx('PORT_RELEASE 0（入力だけの割り当て先）', C.PORT_RELEASE, u14(14) + [0]),
    ]),
    'subscribe and events': (True, [
        subscribe(10, BUTTON, 4, 1000),
        ('advance', 10), ('button', 1), ('advance', 10), ('button', 0),
        subscribe(11, BUTTON, 4, 1000, C.INPUT_UNSUBSCRIBE),
        ('button', 1),
    ]),
    # --- 5.14.2 のエラー
    'before capability': (False, [
        read(1, TEMP, 0),
        write(2, MOTOR, 3, value_bytes('MOTOR', 0)),
        tx('PORT_RELEASE', C.PORT_RELEASE, u14(3) + [3]),
        subscribe(4, BUTTON, 4, 1000),
        subscribe(5, BUTTON, 4, 1000, C.INPUT_UNSUBSCRIBE),
        tx('CHANNEL_STATUS', C.CHANNEL_STATUS, u14(6)),
        tx('CHANNEL_ELECTRICAL', C.CHANNEL_ELECTRICAL, u14(7) + u14(TEMP) + [0]),
        tx('KEEPALIVE', C.KEEPALIVE, u14(8)),
    ]),
    'read errors': (True, [
        ('tx', 'READ 知らない機能番号', read(10, 0x0F7F, 0)[2]),
        ('tx', 'READ 機能はあるが割り当て先が違う', read(11, TEMP, 9)[2]),
        ('tx', 'READ 未接続のセンサー', read(12, TEMP, 2)[2]),
        ('tx', 'READ 出力チャンネル', read(13, MOTOR, 3)[2]),
        ('tx', 'READ ほかの機能はある割り当て先', read(14, TEMP, 1)[2]),
    ]),
    'write errors': (True, [
        ('tx', 'WRITE 入力チャンネル', write(10, TEMP, 0, value_bytes('TEMP', 0))[2]),
        ('tx', 'WRITE 値が短い', write(11, MOTOR, 3, value_bytes('MOTOR', 0)[:-1])[2]),
        ('tx', 'WRITE 値が長い', write(12, MOTOR, 3, value_bytes('MOTOR', 0) + [0])[2]),
        ('tx', 'WRITE 値がない', write(13, MOTOR, 3, [])[2]),
        ('tx', 'WRITE 範囲外（MOTOR 200 %）', write(14, MOTOR, 3, value_bytes('MOTOR', 20000))[2]),
        ('tx', 'WRITE 範囲外（SERVO 200 度）', write(15, SERVO, 5, value_bytes('SERVO', 2000))[2]),
        ('tx', 'WRITE 知らない機能番号', write(16, 0x0F7F, 3, [0])[2]),
    ]),
    'subscribe errors': (True, [
        ('tx', 'INPUT_SUBSCRIBE 数量の入力（TEMP）', subscribe(10, TEMP, 0, 1000)[2]),
        ('tx', 'INPUT_SUBSCRIBE 出力チャンネル', subscribe(11, MOTOR, 3, 1000)[2]),
        ('tx', 'INPUT_UNSUBSCRIBE 登録がない', subscribe(12, BUTTON, 4, 1000, C.INPUT_UNSUBSCRIBE)[2]),
        subscribe(13, BUTTON, 4, 1000),
        ('tx', 'INPUT_SUBSCRIBE 同じチャンネルに別の番号', subscribe(14, BUTTON, 4, 2000)[2]),
        ('tx', 'INPUT_UNSUBSCRIBE 古い番号', subscribe(15, BUTTON, 4, 1000, C.INPUT_UNSUBSCRIBE)[2]),
        ('tx', 'INPUT_UNSUBSCRIBE 今の番号', subscribe(16, BUTTON, 4, 2000, C.INPUT_UNSUBSCRIBE)[2]),
    ]),
    # --- 長さの不正（5.14.1）
    'short requests': (True, [
        tx('READ port がない', C.READ, u14(10) + u14(TEMP)),
        tx('READ function_id が半分', C.READ, u14(11) + [4]),
        tx('READ transaction_id だけ', C.READ, u14(12)),
        tx('CAPABILITY index がない', C.CAPABILITY, u14(13)),
        tx('PORT_RELEASE port がない', C.PORT_RELEASE, u14(14)),
        tx('INPUT_SUBSCRIBE 番号が短い', C.INPUT_SUBSCRIBE, u14(15) + u14(BUTTON) + [4, 1, 2, 3]),
        tx('HELLO transaction_id が 1 byte', C.HELLO, [1]),
        tx('HELLO ペイロードなし', C.HELLO, []),
    ]),
    'long requests': (True, [
        tx('READ 1 byte 長い', C.READ, u14(10) + u14(TEMP) + [0, 0]),
        tx('HELLO 1 byte 長い', C.HELLO, u14(11) + [0]),
        tx('KEEPALIVE 1 byte 長い', C.KEEPALIVE, u14(12) + [0]),
        tx('CAPABILITY 1 byte 長い', C.CAPABILITY, u14(13) + [0, 0]),
        tx('PORT_RELEASE 1 byte 長い', C.PORT_RELEASE, u14(14) + [3, 0]),
        tx('CHANNEL_STATUS 1 byte 長い', C.CHANNEL_STATUS, u14(15) + [0]),
        tx('INPUT_SUBSCRIBE 1 byte 長い', C.INPUT_SUBSCRIBE,
           u14(16) + u14(BUTTON) + [4] + u42(1000) + [0]),
    ]),
    'length field mismatch': (True, [
        tx('READ 宣言 5・実際 6', C.READ, u14(10) + u14(TEMP) + [0, 0], declared=5),
        tx('READ 宣言 5・実際 4', C.READ, u14(11) + u14(TEMP), declared=5),
        tx('READ 宣言 6・実際 5', C.READ, u14(12) + u14(TEMP) + [0], declared=6),
        tx('READ 宣言 0・実際 5', C.READ, u14(13) + u14(TEMP) + [0], declared=0),
        tx('READ 宣言 1・実際 5', C.READ, u14(14) + u14(TEMP) + [0], declared=1),
        tx('READ 宣言 5・実際 1', C.READ, [15], declared=5),
        tx('READ 宣言 67（上限を超える）', C.READ, u14(16) + u14(TEMP) + [0], declared=67),
        ('tx', 'そのあとの正しい READ', read(17, TEMP, 0)[2]),
    ]),
    'unknown and device-only commands': (True, [
        tx('未割り当てのコマンド 0x30', 0x30, u14(10)),
        tx('未割り当てのコマンド 0x30（長さ不正）', 0x30, u14(11) + [0], declared=5),
        tx('未割り当てのコマンド 0x30（1 byte）', 0x30, [1]),
        tx('ACK をデバイスに送る', C.ACK, u14(12) + [C.WRITE] + u14(MOTOR) + [3]),
        tx('ERROR をデバイスに送る', C.ERROR, u14(13) + [C.READ] + u14(TEMP) + [0, 1]),
        tx('INPUT_EVENT をデバイスに送る', C.INPUT_EVENT,
           u42(1) + [0, 0, 0, 0] + u14(BUTTON) + [4] + u42(0) + [1]),
    ]),
    # --- 受信ストリーム（4.4）
    'stream': (True, [
        ('tx', 'System Real Time が混ざる',
         read(10, TEMP, 0)[2][:7] + b'\xF8' + read(10, TEMP, 0)[2][7:]),
        ('tx', '他社の SysEx', bytes([0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7])),
        ('tx', 'プロトコル番号が違う', bytes([0xF0, 0x00, 0x40, 0x08, 0x01, 0x10, 0x02, 0x0B, 0x00, 0xF7])),
        ('tx', '途中で切れたメッセージのあとに、正しいメッセージ',
         read(11, TEMP, 0)[2][:9] + read(12, TEMP, 0)[2]),
        ('tx', '2 件が続けて届く', read(13, TEMP, 0)[2] + read(14, ANALOG_IN, 2)[2]),
        ('tx', 'F7 が来ないまま、ほかのステータスバイト',
         read(15, TEMP, 0)[2][:-1] + bytes([0x90, 0x40, 0x7F]) + read(16, TEMP, 0)[2]),
    ]),
    # --- 時間（箇条 8、5.15）
    'pending': (True, [
        ('tx', 'READ（300 ms かかる）', read(10, TEMP, 6)[2]),
        ('advance', 150), ('advance', 200),
    ]),
    'pending cancelled by write': (True, [
        ('tx', 'READ（300 ms かかる）', read(10, TEMP, 6)[2]),
        ('advance', 50),
        tx('PORT_RELEASE 6', C.PORT_RELEASE, u14(11) + [6]),
        ('advance', 400),
    ]),
    'watchdog': (True, [
        write(10, MOTOR, 3, value_bytes('MOTOR', 5000)),
        subscribe(11, BUTTON, 4, 1000),
        ('advance', 1900),
        tx('KEEPALIVE', C.KEEPALIVE, u14(12)),
        ('advance', 1900),
        ('button', 1),
        ('advance', 300),
        ('button', 0),
        ('tx', 'INPUT_UNSUBSCRIBE（途絶のあと）', subscribe(13, BUTTON, 4, 1000, C.INPUT_UNSUBSCRIBE)[2]),
    ]),
    'subscribe ended by write': (True, [
        subscribe(10, ftable.function_id_of('DIGITAL_IN'), 5, 1000),
        subscribe(11, BUTTON, 4, 1000),
        write(12, SERVO, 5, value_bytes('SERVO', 900)),
        ('button', 1),
        tx('PORT_RELEASE 4', C.PORT_RELEASE, u14(13) + [4]),
        ('button', 0),
    ]),
}

# 応答が食いちがう手順と、その理由。値は (ラベルの並び, 理由)。
_PENDING_WAIT = ('PENDING の wait の値。py は処理にかかる時間そのまま（300 ms）、'
                 'js は 20 ms の余裕を足す（320 ms）。規格は wait を「見込み」としていて、'
                 'どちらも規格に合う。食いちがいではなく、実装の自由。')
KNOWN_DIFFERENCES = {
    'long requests': ([
        'READ 1 byte 長い', 'HELLO 1 byte 長い', 'KEEPALIVE 1 byte 長い',
        'CAPABILITY 1 byte 長い', 'PORT_RELEASE 1 byte 長い',
        'CHANNEL_STATUS 1 byte 長い', 'INPUT_SUBSCRIBE 1 byte 長い',
    ], '定義より長いリクエスト（payload_length は実際と合っている）。py は '
       'ERROR(BAD_REQUEST) を返し、js は末尾を読み飛ばして正常に応答する。'
       'SPEC-QUESTIONS.md の 1。'),
    'length field mismatch': ([
        'READ 宣言 5・実際 6', 'READ 宣言 5・実際 4', 'READ 宣言 6・実際 5',
        'READ 宣言 67（上限を超える）',
    ], 'payload_length が実際と合わないリクエストへの ERROR(BAD_REQUEST)。'
       'py は届いた byte から function_id と port を読んで入れ、js は「該当なし」'
       '（0x3FFF、0x7F）を入れる。SPEC-QUESTIONS.md の 2。'),
    'pending': (['READ（300 ms かかる）'], _PENDING_WAIT),
    'pending cancelled by write': (['READ（300 ms かかる）'], _PENDING_WAIT),
}


# ---------------------------------------------------------------- 実行


def _run_py(prepare, steps):
    clock = ManualClock()
    device = make_py_device(clock)
    clock.add_listener(device.tick)
    out = []
    for step in (PREPARE if prepare else []) + list(steps):
        before = len(device.sent)
        if step[0] == 'tx':
            device.receive(step[2])
            device.tick()
        elif step[0] == 'advance':
            clock.advance(step[1] / 1000.0)
        elif step[0] == 'button':
            device.set_value('BUTTON', 4, step[1])
        out.append([js.to_hex(data) for data in device.sent[before:]])
    return out


def _run_js(prepare, steps):
    sim = js.JsSimulator(JS_CONFIG)
    try:
        out = []
        for step in (PREPARE if prepare else []) + list(steps):
            if step[0] == 'tx':
                sim.send(step[2])
            elif step[0] == 'advance':
                sim.advance_ms(step[1])
            elif step[0] == 'button':
                sim.call('setValue', 'BUTTON', 4, step[1])
            out.append([js.to_hex(data) for data in sim.take()])
        return out
    finally:
        sim.close()


def _label(step):
    if step[0] == 'tx':
        return step[1]
    return '%s %s' % (step[0], step[1])


def compare(name):
    """手順 1 つを両方に流し、食いちがった手順の (ラベル, py, js) を返す。"""
    prepare, steps = SCENARIOS[name]
    all_steps = (PREPARE if prepare else []) + list(steps)
    py, other = _run_py(prepare, steps), _run_js(prepare, steps)
    return [(_label(step), a, b) for step, a, b in zip(all_steps, py, other) if a != b]


@unittest.skipIf(js.unavailable_reason(), js.unavailable_reason())
class DifferentialTest(unittest.TestCase):
    """s-link-py の模擬デバイスと s-link-js のシミュレーターの応答を比べる。"""

    def test_scenarios(self):
        for name in SCENARIOS:
            with self.subTest(scenario=name):
                found = [label for label, _, _ in compare(name)]
                expected = list(KNOWN_DIFFERENCES.get(name, ([], ''))[0])
                self.assertEqual(found, expected)

    def test_known_differences_name_real_scenarios(self):
        self.assertLessEqual(set(KNOWN_DIFFERENCES), set(SCENARIOS))


def main():
    reason = js.unavailable_reason()
    if reason:
        print('飛ばした:', reason)
        return
    total = 0
    for name in SCENARIOS:
        differences = compare(name)
        steps = len(SCENARIOS[name][1])
        print('== %s: %d 手順のうち %d 件が食いちがう' % (name, steps, len(differences)))
        for label, py, other in differences:
            total += 1
            print('  - %s' % label)
            print('      py: %s' % (py or '（応答なし）'))
            print('      js: %s' % (other or '（応答なし）'))
    print('食いちがいの合計: %d 件' % total)


if __name__ == '__main__':
    main()
