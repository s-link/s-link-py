"""模擬デバイスが規格どおりに応答するか（規格書 5.14、5.17、箇条 7、箇条 8）。

ここでは Connection を通さず、バイト列を直接送って応答を確かめる。
"""

import unittest

from slink import messages as m
from slink.codec import encode_int, from_hex
from slink.constants import Command, ErrorCode
from slink.simulator import SimChannel, SimulatedDevice
from slink.transport import ManualClock

TEMP, BUTTON, DIGITAL_IN, ANALOG_IN = 0x0304, 0x0500, 0x0100, 0x0102
LEVEL, SERVO, MOTOR, RGB, RELAY = 0x1000, 0x1001, 0x1004, 0x100B, 0x1003


def default_channels():
    return [
        SimChannel('TEMP', 0, exponent=-2, value=2350),
        SimChannel('BUTTON', 1, value=0),
        SimChannel('DIGITAL_IN', 2, value=1),
        SimChannel('SERVO', 2, exponent=-1),
        SimChannel('LEVEL', 2, exponent=-2),
        SimChannel('MOTOR', 3, exponent=-2),
        SimChannel('RGB', 4, led_count=3),
        SimChannel('ANALOG_IN', 5, bits=12, reference_mv=3300, value=2048),
    ]


class Bench:
    """模擬デバイスにバイト列を送り、応答を Message で受け取る。"""

    def __init__(self, channels=None, ready=True, **options):
        self.clock = ManualClock()
        self.device = SimulatedDevice(
            self.clock, default_channels() if channels is None else channels, **options)
        self.clock.add_listener(self.device.tick)
        self.tid = 100
        if ready:
            self.ask(Command.CAPABILITY, b'\x00')

    def send(self, data):
        """バイト列を送り、その間にデバイスが送ったメッセージを返す。"""
        before = len(self.device.sent)
        self.device.receive(data)
        return [m.parse_response(d) for d in self.device.sent[before:]]

    def ask(self, command, body=b''):
        """リクエストを送り、応答を 1 件だけ返す。"""
        self.tid += 1
        answers = self.send(m.build_request(command, self.tid, body))
        assert len(answers) == 1, answers
        assert answers[0].transaction_id == self.tid
        return answers[0]

    def after(self, seconds):
        """時刻を進め、その間にデバイスが送ったメッセージを返す。"""
        before = len(self.device.sent)
        self.clock.advance(seconds)
        return [m.parse_response(d) for d in self.device.sent[before:]]

    def read(self, function_id, port):
        return self.ask(Command.READ, encode_int('U14', function_id) + bytes([port]))

    def write(self, function_id, port, value):
        data = self.device.channel(function_id, port).function.encode_raw(value) \
            if isinstance(value, (int, dict, tuple)) else value
        return self.ask(Command.WRITE, encode_int('U14', function_id) + bytes([port]) + data)

    def release(self, port):
        return self.ask(Command.PORT_RELEASE, bytes([port]))

    def subscribe(self, function_id, port, subscription_id):
        return self.ask(Command.INPUT_SUBSCRIBE, encode_int('U14', function_id)
                        + bytes([port]) + encode_int('U42', subscription_id))

    def unsubscribe(self, function_id, port, subscription_id):
        return self.ask(Command.INPUT_UNSUBSCRIBE, encode_int('U14', function_id)
                        + bytes([port]) + encode_int('U42', subscription_id))


class SimulatorTestCase(unittest.TestCase):

    def assertError(self, message, code, function_id=None, port=None):
        self.assertEqual(message.command, Command.ERROR, message)
        self.assertEqual(ErrorCode(message.error_code), code, message)
        if function_id is not None:
            self.assertEqual(message.function_id, function_id)
        if port is not None:
            self.assertEqual(message.port, port)


class MalformedMessages(SimulatorTestCase):
    """5.14.1"""

    def test_length_mismatch_gets_one_bad_request(self):
        bench = Bench()
        answers = bench.send(from_hex('F0 00 40 08 02 10 05 07 00 04 06 F7'))
        self.assertEqual(len(answers), 1)
        # 長さが不正なメッセージでは、function_id と port は「該当なし」（5.14.1）
        self.assertError(answers[0], ErrorCode.BAD_REQUEST, 0x3FFF, 0x7F)
        self.assertEqual(answers[0].transaction_id, 7)
        self.assertEqual(answers[0].request_command, Command.READ)

    def test_payload_over_66_bytes(self):
        bench = Bench()
        data = bytes([0xF0, 0, 0x40, 8, 2, 0x20, 67, 9, 0]) + bytes(65) + b'\xF7'
        answers = bench.send(data)
        self.assertEqual(len(answers), 1)
        self.assertError(answers[0], ErrorCode.BAD_REQUEST)
        self.assertEqual(answers[0].transaction_id, 9)

    def test_transaction_id_is_read_even_beyond_the_declared_length(self):
        # payload_length は 0 だが、実際には 2 byte 届いた（SPEC-QUESTIONS の 3）
        bench = Bench()
        answers = bench.send(from_hex('F0 00 40 08 02 00 00 21 00 F7'))
        self.assertEqual(len(answers), 1)
        self.assertError(answers[0], ErrorCode.BAD_REQUEST, 0x3FFF, 0x7F)
        self.assertEqual(answers[0].transaction_id, 0x21)

    def test_unknown_command_with_a_bad_length_is_bad_request(self):
        # SPEC-QUESTIONS の 4
        bench = Bench(unimplemented=['MODEL_ID'])
        for command in ('30', '01'):
            answers = bench.send(from_hex('F0 00 40 08 02 %s 03 22 00 F7' % command))
            self.assertEqual(len(answers), 1)
            self.assertError(answers[0], ErrorCode.BAD_REQUEST, 0x3FFF, 0x7F)

    def test_request_longer_than_defined_is_handled(self):
        # 定義されたフィールドの後ろの byte は読み飛ばす（5.14.2）
        bench = Bench()
        self.assertEqual(bench.ask(Command.HELLO, b'\x00').command, Command.HELLO)
        bench.ask(Command.CAPABILITY, b'\x00\x00')
        answer = bench.ask(Command.READ, from_hex('04 06 00 00'))
        self.assertEqual(answer.command, Command.READ)

    def test_write_with_a_longer_value_is_still_bad_request(self):
        bench = Bench()
        bench.ask(Command.CAPABILITY, b'\x00')
        answer = bench.ask(Command.WRITE, from_hex('04 20 03 00 00 00 00 00'))
        self.assertError(answer, ErrorCode.BAD_REQUEST, 0x1004, 3)

    def test_no_answer_when_the_conditions_are_not_met(self):
        bench = Bench()
        silent = [
            'F0 00 40 08 02 00 F7',                    # 長さフィールドがない
            'F0 00 40 08 02 00 02 01 F7',              # transaction_id が 1 byte
            'F0 00 40 08 03 00 02 01 00 00 F7',        # Protocol ID が違う
            'F0 00 40 09 02 00 02 01 00 00 F7',        # Manufacturer ID が違う
            'F0 00 40 08 02 0A 02 01 00 00 F7',        # リクエストではない（ERROR）
            'F0 00 40 08 02 00 02 01 00',              # F7 がない
            'F0 00 40 08 02 00 01 01 F7',              # 形式は整っているが短すぎる
            'F0 00 40 08 02 09 06 0A 00 20 04 20 03 F7',   # ACK
        ]
        for text in silent:
            with self.subTest(text=text):
                self.assertEqual(bench.send(from_hex(text)), [])
                bench.device._reassembler.reset()

    def test_interrupted_message_is_dropped_and_the_next_is_handled(self):
        bench = Bench()
        answers = bench.send(from_hex('F0 00 40 08 02 00 02 01')
                             + m.build_hello(2))
        self.assertEqual([a.transaction_id for a in answers], [2])

    def test_malformed_messages_do_not_refresh_the_watchdog(self):
        bench = Bench()
        bench.write(MOTOR, 3, 5000)
        for _ in range(5):
            bench.clock.advance(0.5)
            bench.send(from_hex('F0 00 40 08 02 08 03 01 00 F7'))   # 長さが合わない
            bench.send(m.build_ack(1, 0x20, MOTOR, 3))              # 判定順 1 で破棄
        self.assertEqual(bench.device.port_state(3), 'released')


class ErrorOrder(SimulatorTestCase):
    """5.14.2"""

    def test_unknown_and_unimplemented_commands(self):
        bench = Bench(unimplemented=['MODEL_ID', 'INPUT_SUBSCRIBE', 'INPUT_UNSUBSCRIBE'])
        answer = bench.ask(0x30, from_hex('04 06 00'))
        self.assertError(answer, ErrorCode.UNSUPPORTED_COMMAND, 0x3FFF, 0x7F)
        self.assertEqual(answer.request_command, 0x30)
        self.assertError(bench.ask(Command.MODEL_ID), ErrorCode.UNSUPPORTED_COMMAND)
        self.assertError(bench.subscribe(BUTTON, 1, 5),
                         ErrorCode.UNSUPPORTED_COMMAND, 0x3FFF, 0x7F)
        self.assertError(bench.unsubscribe(BUTTON, 1, 5), ErrorCode.UNSUPPORTED_COMMAND)

    def test_unsupported_command_comes_before_device_reset(self):
        bench = Bench(ready=False, unimplemented=['INPUT_SUBSCRIBE'])
        self.assertError(bench.subscribe(BUTTON, 1, 5), ErrorCode.UNSUPPORTED_COMMAND)

    def test_bad_format_comes_before_device_reset(self):
        bench = Bench(ready=False)
        self.assertError(bench.ask(Command.READ, from_hex('04 06')),
                         ErrorCode.BAD_REQUEST, TEMP, 0x7F)
        self.assertError(bench.ask(Command.READ, from_hex('04')),
                         ErrorCode.BAD_REQUEST, 0x3FFF, 0x7F)

    def test_device_reset_before_capability(self):
        bench = Bench(ready=False)
        self.assertError(bench.read(TEMP, 0), ErrorCode.DEVICE_RESET, TEMP, 0)
        self.assertError(bench.read(0x0305, 9), ErrorCode.DEVICE_RESET)
        self.assertError(bench.write(MOTOR, 3, 0), ErrorCode.DEVICE_RESET)
        self.assertError(bench.release(3), ErrorCode.DEVICE_RESET, 0x3FFF, 3)
        self.assertError(bench.subscribe(BUTTON, 1, 5), ErrorCode.DEVICE_RESET)
        self.assertError(bench.ask(Command.CHANNEL_STATUS), ErrorCode.DEVICE_RESET)
        # 対象外のコマンドは、CAPABILITY の前でも応答する
        for command in (Command.HELLO, Command.MODEL_ID, Command.DEVICE_ID,
                        Command.FIRMWARE_VERSION, Command.KEEPALIVE):
            self.assertEqual(bench.ask(command).command, command)
        self.assertEqual(bench.unsubscribe(BUTTON, 1, 5).command,
                         Command.INPUT_UNSUBSCRIBE)
        self.assertEqual(bench.ask(Command.PORT_NAME, b'\x00').command, Command.PORT_NAME)
        # index が 0 でない CAPABILITY では解除されない
        self.assertEqual(bench.ask(Command.CAPABILITY, b'\x01').command,
                         Command.CAPABILITY)
        self.assertError(bench.read(TEMP, 0), ErrorCode.DEVICE_RESET)
        bench.ask(Command.CAPABILITY, b'\x00')
        self.assertEqual(bench.read(TEMP, 0).command, Command.READ)

    def test_function_then_port(self):
        bench = Bench()
        self.assertError(bench.read(0x0305, 0), ErrorCode.UNSUPPORTED_FUNCTION_ID)
        self.assertError(bench.read(0x0305, 0x7F), ErrorCode.UNSUPPORTED_FUNCTION_ID)
        self.assertError(bench.read(TEMP, 1), ErrorCode.BAD_PORT, TEMP, 1)
        self.assertError(bench.read(TEMP, 0x7F), ErrorCode.BAD_PORT)
        self.assertError(bench.write(0x1005, 3, bytes(2)),
                         ErrorCode.UNSUPPORTED_FUNCTION_ID)
        self.assertError(bench.write(MOTOR, 2, bytes(4)), ErrorCode.BAD_PORT)
        self.assertError(bench.ask(Command.CHANNEL_ELECTRICAL, from_hex('05 06 00')),
                         ErrorCode.UNSUPPORTED_FUNCTION_ID)
        self.assertError(bench.ask(Command.CHANNEL_ELECTRICAL, from_hex('04 06 01')),
                         ErrorCode.BAD_PORT)
        self.assertError(bench.ask(Command.PORT_NAME, b'\x09'), ErrorCode.BAD_PORT)
        self.assertError(bench.release(0x7F), ErrorCode.BAD_PORT, 0x3FFF, 0x7F)
        self.assertError(bench.release(9), ErrorCode.BAD_PORT)

    def test_wrong_direction_is_bad_request_and_keeps_the_state(self):
        bench = Bench()
        self.assertError(bench.read(MOTOR, 3), ErrorCode.BAD_REQUEST)
        self.assertError(bench.write(TEMP, 0, bytes(4)), ErrorCode.BAD_REQUEST)
        self.assertEqual(bench.device.port_state(3), 'released')
        self.assertEqual(bench.device.port_state(0), 'released')

    def test_write_value_length_and_range(self):
        bench = Bench()
        self.assertError(bench.write(MOTOR, 3, bytes(3)), ErrorCode.BAD_REQUEST)
        self.assertError(bench.write(MOTOR, 3, bytes(5)), ErrorCode.BAD_REQUEST)
        self.assertError(bench.write(MOTOR, 3, 10001), ErrorCode.BAD_REQUEST)
        self.assertError(bench.write(SERVO, 2, 1801), ErrorCode.BAD_REQUEST)
        self.assertEqual(bench.device.port_state(2), 'released')
        self.assertError(bench.write(RGB, 4, (3, 1, 2, 3)), ErrorCode.BAD_REQUEST)
        relay = Bench([SimChannel('RELAY', 0)])
        self.assertError(relay.write(RELAY, 0, 2), ErrorCode.BAD_REQUEST)
        self.assertEqual(relay.write(RELAY, 0, 1).command, Command.ACK)
        self.assertEqual(bench.write(RGB, 4, (2, 127, 0, 64)).command, Command.ACK)

    def test_role_conflict_then_disabled_then_busy_then_sensor(self):
        channels = default_channels()
        temp = channels[0]
        bench = Bench(channels)
        temp.present = False
        self.assertError(bench.read(TEMP, 0), ErrorCode.NOT_PRESENT)
        self.assertEqual(bench.device.port_state(0), 'released')   # 失敗では変えない
        temp.present, temp.measure_failed = True, True
        self.assertError(bench.read(TEMP, 0), ErrorCode.MEASURE_FAILED)
        temp.present = False
        temp.busy = True
        self.assertError(bench.read(TEMP, 0), ErrorCode.BUSY)
        temp.disabled = True
        self.assertError(bench.read(TEMP, 0), ErrorCode.CHANNEL_DISABLED)
        # 同じ port の出力機能を駆動すると、入力は ROLE_CONFLICT が先
        digital = bench.device.channel(DIGITAL_IN, 2)
        digital.disabled = True
        bench.write(SERVO, 2, 900)
        self.assertError(bench.read(DIGITAL_IN, 2), ErrorCode.ROLE_CONFLICT)


class InformationCommands(SimulatorTestCase):

    def test_identity(self):
        bench = Bench(model_id='com.example.board', device_id='0123ABCD',
                      firmware_version='1.2.3')
        self.assertEqual(bench.ask(Command.MODEL_ID).model_id, 'com.example.board')
        self.assertEqual(bench.ask(Command.DEVICE_ID).device_id, '0123ABCD')
        self.assertEqual(bench.ask(Command.FIRMWARE_VERSION).firmware_version, '1.2.3')
        hello = bench.ask(Command.HELLO)
        self.assertEqual((hello.version_minor, hello.function_table_revision), (2, 1))

    def test_capability_paging(self):
        channels = [SimChannel('TEMP', port, exponent=-2) for port in range(15)]
        bench = Bench(channels, ready=False)
        counts = []
        for index in (0, 7, 14):
            answer = bench.ask(Command.CAPABILITY, bytes([index]))
            self.assertEqual((answer.total, answer.index), (15, index))
            counts.append(len(answer.descriptors))
        self.assertEqual(counts, [7, 7, 1])
        self.assertError(bench.ask(Command.CAPABILITY, bytes([15])),
                         ErrorCode.BAD_REQUEST)

    def test_capability_with_no_channels(self):
        bench = Bench([], ready=False)
        answer = bench.ask(Command.CAPABILITY, b'\x00')
        self.assertEqual((answer.total, answer.descriptors), (0, []))
        self.assertError(bench.ask(Command.CAPABILITY, b'\x01'), ErrorCode.BAD_REQUEST)

    def test_channel_status_and_revision(self):
        channels = [SimChannel('TEMP', 0, exponent=-2, value=2000),
                    SimChannel('TEMP', 1, exponent=-2, present=False)]
        bench = Bench(channels)
        answer = bench.ask(Command.CHANNEL_STATUS)
        self.assertEqual((answer.capability_revision, answer.statuses), (0, [1, 2]))
        channels[0].disabled, channels[1].present = True, True
        answer = bench.ask(Command.CHANNEL_STATUS)
        self.assertEqual((answer.capability_revision, answer.statuses), (0, [3, 1]))
        bench.device.set_channels(channels[:1])
        answer = bench.ask(Command.CHANNEL_STATUS)
        self.assertEqual((answer.capability_revision, answer.total), (1, 1))

    def test_channel_electrical_and_port_name(self):
        channels = [SimChannel('ANALOG_IN', 2, electrical={'pull_mv': 2500,
                                                           'pull_ohm': 235000}),
                    SimChannel('TEMP', 0)]
        bench = Bench(channels, port_names={2: '左端子'})
        answer = bench.ask(Command.CHANNEL_ELECTRICAL, from_hex('02 02 02'))
        self.assertEqual(answer.electrical, {'pull_mv': 2500, 'pull_ohm': 235000})
        answer = bench.ask(Command.CHANNEL_ELECTRICAL, from_hex('04 06 00'))
        self.assertEqual((answer.field_mask, answer.electrical), (0, {}))
        self.assertEqual(bench.ask(Command.PORT_NAME, b'\x02').name, '左端子')
        self.assertEqual(bench.ask(Command.PORT_NAME, b'\x00').name, '')


class PortStates(SimulatorTestCase):
    """箇条 7"""

    def test_transitions(self):
        bench = Bench()
        device = bench.device
        self.assertEqual(device.port_state(2), 'released')
        self.assertEqual(bench.release(2).command, Command.ACK)       # 解放 → そのまま
        self.assertEqual(bench.read(DIGITAL_IN, 2).value, b'\x01')
        self.assertEqual(device.port_state(2), 'input')
        self.assertEqual(bench.write(SERVO, 2, 900).command, Command.ACK)
        self.assertEqual(device.port_state(2), 'output')
        self.assertError(bench.read(DIGITAL_IN, 2), ErrorCode.ROLE_CONFLICT)
        self.assertError(bench.subscribe(DIGITAL_IN, 2, 1), ErrorCode.ROLE_CONFLICT)
        self.assertEqual(bench.unsubscribe(DIGITAL_IN, 2, 1).command,
                         Command.INPUT_UNSUBSCRIBE)
        self.assertEqual(device.port_state(2), 'output')
        ack = bench.release(2)
        self.assertEqual((ack.request_command, ack.function_id, ack.port),
                         (Command.PORT_RELEASE, 0x3FFF, 2))
        self.assertEqual(device.port_state(2), 'released')
        self.assertEqual(bench.read(DIGITAL_IN, 2).command, Command.READ)

    def test_last_accepted_write_wins(self):
        bench = Bench()
        bench.write(LEVEL, 2, 5000)
        bench.write(SERVO, 2, 900)
        self.assertEqual(bench.device.output_value(2), (SERVO, {'angle': 900}))
        self.assertError(bench.write(SERVO, 2, 1801), ErrorCode.BAD_REQUEST)
        self.assertEqual(bench.device.output_value(2), (SERVO, {'angle': 900}))

    def test_hello_and_capability_do_not_change_anything(self):
        bench = Bench()
        bench.write(MOTOR, 3, 5000)
        bench.subscribe(BUTTON, 1, 77)
        bench.ask(Command.HELLO)
        bench.ask(Command.CAPABILITY, b'\x00')
        bench.ask(Command.KEEPALIVE)
        self.assertEqual(bench.device.port_state(3), 'output')
        self.assertEqual(bench.device.subscription_ids(), {(BUTTON, 1): 77})


class Watchdog(SimulatorTestCase):
    """箇条 8"""

    def test_outputs_and_subscriptions_end_after_two_seconds_of_silence(self):
        bench = Bench()
        bench.write(MOTOR, 3, 5000)
        bench.read(TEMP, 0)
        bench.subscribe(BUTTON, 1, 77)
        self.assertEqual(bench.after(2.0), [])
        self.assertEqual(bench.device.port_state(3), 'output')
        self.assertEqual(bench.after(0.001), [])            # ACK は送らない
        self.assertEqual(bench.device.port_state(3), 'released')
        self.assertIsNone(bench.device.output_value(3))
        self.assertEqual(bench.device.subscription_ids(), {})
        self.assertEqual(bench.device.port_state(0), 'input')
        bench.device.set_value(BUTTON, 1, 1)
        self.assertEqual(bench.after(0.1), [])              # 通知も来ない

    def test_any_well_formed_request_refreshes_the_watchdog(self):
        bench = Bench(unimplemented=['MODEL_ID'])
        bench.write(MOTOR, 3, 5000)
        requests = [
            lambda: bench.ask(Command.KEEPALIVE),
            lambda: bench.ask(Command.HELLO),
            lambda: bench.ask(Command.MODEL_ID),             # UNSUPPORTED_COMMAND
            lambda: bench.ask(0x30),                         # 知らないコマンド
            lambda: bench.read(0x0305, 0),                   # UNSUPPORTED_FUNCTION_ID
            lambda: bench.ask(Command.READ, b'\x04'),        # 必須フィールドの不足
            lambda: bench.write(MOTOR, 3, 10001),            # 値域違反
        ]
        for request in requests:
            bench.clock.advance(1.5)
            request()
            self.assertEqual(bench.device.port_state(3), 'output')
        self.assertEqual(bench.device.output_value(3), (MOTOR, {'value': 5000}))

    def test_silence_is_noticed_when_the_next_request_arrives(self):
        # 箇条 8、箇条 9 の 29。空白の間に tick() が呼ばれなくても、次のリクエストを
        # 受けたときに、2 秒を過ぎていれば先に途絶の処理をする
        clock = ManualClock()
        device = SimulatedDevice(clock, default_channels())      # tick() は呼ばない
        bench = Bench.__new__(Bench)
        bench.clock, bench.device, bench.tid = clock, device, 100
        bench.ask(Command.CAPABILITY, b'\x00')
        bench.write(MOTOR, 3, 5000)
        bench.read(TEMP, 0)
        bench.subscribe(BUTTON, 1, 77)
        clock.advance(2.5)
        self.assertEqual(bench.ask(Command.KEEPALIVE).command, Command.KEEPALIVE)
        self.assertEqual(device.port_state(3), 'released')
        self.assertIsNone(device.output_value(3))
        self.assertEqual(device.subscription_ids(), {})
        self.assertEqual(device.port_state(0), 'input')
        # 監視は、いま受けたリクエストから数えなおす
        bench.write(MOTOR, 3, 5000)
        clock.advance(1.5)
        bench.ask(Command.KEEPALIVE)
        self.assertEqual(device.port_state(3), 'output')

    def test_silence_noticed_on_a_request_cancels_requests_in_progress(self):
        # 箇条 8。処理中の READ は、次のリクエストの応答より先に CANCELLED にする
        clock = ManualClock()
        device = SimulatedDevice(
            clock, [SimChannel('TEMP', 0, exponent=-2, value=2350, delay=5.0)])
        bench = Bench.__new__(Bench)
        bench.clock, bench.device, bench.tid = clock, device, 100
        bench.ask(Command.CAPABILITY, b'\x00')
        pending = bench.read(TEMP, 0)
        self.assertEqual(pending.command, Command.PENDING)
        clock.advance(2.5)
        bench.tid += 1
        answers = bench.send(m.build_request(Command.KEEPALIVE, bench.tid))
        self.assertEqual([a.command for a in answers], [Command.ERROR, Command.KEEPALIVE])
        self.assertError(answers[0], ErrorCode.CANCELLED, TEMP, 0)
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)

    def test_two_seconds_exactly_is_not_yet_silence(self):
        # 箇条 8「2 秒が過ぎたら」。ちょうど 2 秒で届いたリクエストでは、途絶にしない
        clock = ManualClock()
        device = SimulatedDevice(clock, default_channels())
        bench = Bench.__new__(Bench)
        bench.clock, bench.device, bench.tid = clock, device, 100
        bench.ask(Command.CAPABILITY, b'\x00')
        bench.write(MOTOR, 3, 5000)
        clock.advance(2.0)
        bench.ask(Command.KEEPALIVE)
        self.assertEqual(device.port_state(3), 'output')


class SlowRequests(SimulatorTestCase):
    """5.15、7.1"""

    def slow_bench(self, **options):
        channels = [SimChannel('TEMP', 0, exponent=-2, value=2350, delay=0.5),
                    SimChannel('SERVO', 0, exponent=-1),
                    SimChannel('SERVO', 1, exponent=-1, delay=0.3),
                    SimChannel('BUTTON', 2, value=0, delay=0.4)]
        return Bench(channels, **options)

    def test_pending_then_response(self):
        bench = self.slow_bench()
        pending = bench.read(TEMP, 0)
        self.assertEqual(pending.command, Command.PENDING)
        self.assertEqual((pending.request_command, pending.function_id, pending.port,
                          pending.wait), (Command.READ, TEMP, 0, 500))
        self.assertEqual(bench.device.port_state(0), 'input')   # PENDING の時点で切り替え
        self.assertEqual(bench.after(0.499), [])
        answers = bench.after(0.001)
        self.assertEqual([a.command for a in answers], [Command.READ])
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)

    def test_pending_can_repeat(self):
        bench = self.slow_bench(pending_wait_ms=200)
        self.assertEqual(bench.read(TEMP, 0).wait, 200)
        answers = bench.after(0.5)
        self.assertEqual([a.command for a in answers],
                         [Command.PENDING, Command.PENDING, Command.READ])
        self.assertEqual([a.wait for a in answers[:2]], [200, 100])

    def test_error_after_pending_keeps_the_switched_state(self):
        bench = self.slow_bench()
        bench.device.channel(TEMP, 0).present = False
        self.assertEqual(bench.read(TEMP, 0).command, Command.PENDING)
        answers = bench.after(0.5)
        self.assertError(answers[0], ErrorCode.NOT_PRESENT)
        self.assertEqual(bench.device.port_state(0), 'input')

    def test_write_cancels_a_read_in_progress(self):
        bench = self.slow_bench()
        pending = bench.read(TEMP, 0)
        bench.tid += 1
        answers = bench.send(m.build_write(bench.tid, SERVO, 0, encode_int('U14', 900)))
        self.assertEqual([a.command for a in answers], [Command.ERROR, Command.ACK])
        self.assertError(answers[0], ErrorCode.CANCELLED, TEMP, 0)
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)
        self.assertEqual(answers[0].request_command, Command.READ)
        self.assertEqual(bench.after(1.0), [])

    def test_rejected_write_does_not_cancel(self):
        bench = self.slow_bench()
        bench.read(TEMP, 0)
        self.assertError(bench.write(SERVO, 0, 1801), ErrorCode.BAD_REQUEST)
        self.assertEqual([a.command for a in bench.after(0.5)], [Command.READ])

    def test_new_write_replaces_a_write_in_progress(self):
        bench = self.slow_bench()
        first = bench.write(SERVO, 1, 100)
        self.assertEqual(first.command, Command.PENDING)
        self.assertEqual(bench.device.port_state(1), 'output')
        bench.tid += 1
        answers = bench.send(m.build_write(bench.tid, SERVO, 1, encode_int('U14', 200)))
        self.assertEqual([a.command for a in answers], [Command.ERROR, Command.PENDING])
        self.assertError(answers[0], ErrorCode.CANCELLED)
        self.assertEqual(answers[0].transaction_id, first.transaction_id)
        done = bench.after(0.3)
        self.assertEqual([(a.command, a.transaction_id) for a in done],
                         [(Command.ACK, bench.tid)])

    def test_port_release_cancels_everything_on_the_port(self):
        bench = self.slow_bench()
        bench.subscribe(BUTTON, 2, 5)
        bench.tid += 1
        answers = bench.send(m.build_port_release(bench.tid, 2))
        self.assertEqual([a.command for a in answers], [Command.ERROR, Command.ACK])
        self.assertError(answers[0], ErrorCode.CANCELLED, BUTTON, 2)
        self.assertEqual(bench.after(1.0), [])
        self.assertEqual(bench.device.subscription_ids(), {})   # 後から登録が始まらない

    def test_silence_cancels_requests_in_progress(self):
        channels = [SimChannel('TEMP', 0, exponent=-2, value=2350, delay=3.0)]
        bench = Bench(channels)
        pending = bench.read(TEMP, 0)
        answers = bench.after(2.5)
        self.assertEqual(len(answers), 1)
        self.assertError(answers[0], ErrorCode.CANCELLED, TEMP, 0)
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)
        self.assertEqual(bench.after(1.0), [])

    def assert_answers_within_wait(self, bench, total):
        """PENDING のあと、その wait ms 以内に次の応答が出ていることを確かめる。"""
        log = []                      # (時刻, Message)
        original = bench.device._send

        def send(data):
            log.append((bench.clock.now(), m.parse_response(data)))
            original(data)

        bench.device._send = send
        bench.tid += 1
        bench.device.receive(m.build_read(bench.tid, TEMP, 0))
        bench.clock.advance(total)
        self.assertEqual(log[0][1].command, Command.PENDING)
        self.assertEqual(log[-1][1].command, Command.READ)
        for (sent_at, message), (next_at, _) in zip(log, log[1:]):
            self.assertEqual(message.command, Command.PENDING)
            self.assertLessEqual(round((next_at - sent_at) * 1000000),
                                 message.wait * 1000, (sent_at, next_at, message))
        return [message for _, message in log]

    def test_next_answer_comes_within_wait_when_time_is_not_whole_ms(self):
        # 5.15「PENDING を送信してから wait ms 以内に次の応答を送ります」、箇条 9 の 31
        bench = Bench([SimChannel('TEMP', 0, exponent=-2, value=2350, delay=0.3004)])
        answers = self.assert_answers_within_wait(bench, 0.5)
        self.assertEqual([a.wait for a in answers[:-1]], [301])

    def test_repeated_pending_keeps_within_wait_when_time_is_not_whole_ms(self):
        # 5.15、箇条 9 の 31。PENDING をくり返すときも、最後の端数を切り捨てない
        bench = Bench([SimChannel('TEMP', 0, exponent=-2, value=2350, delay=0.3004)],
                      pending_wait_ms=100)
        answers = self.assert_answers_within_wait(bench, 0.5)
        self.assertEqual([a.wait for a in answers[:-1]], [100, 100, 100, 1])

    def test_removing_a_channel_cancels_its_request_even_if_the_port_remains(self):
        # 7.1「取り外したモジュールの…処理中の要求には ERROR(CANCELLED) を返します」。
        # 同じ port にほかのチャンネルが残っていても、消えたチャンネルの要求は取り消す
        bench = self.slow_bench()
        pending = bench.read(TEMP, 0)
        self.assertEqual(pending.command, Command.PENDING)
        before = len(bench.device.sent)
        bench.device.set_channels(
            [c for c in bench.device.channels if c.function_id != TEMP])
        answers = [m.parse_response(d) for d in bench.device.sent[before:]]
        self.assertEqual(len(answers), 1)
        self.assertError(answers[0], ErrorCode.CANCELLED, TEMP, 0)
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)
        self.assertEqual(answers[0].request_command, Command.READ)
        self.assertEqual(bench.after(1.0), [])           # 後から値を返さない

    def test_removing_a_channel_keeps_requests_of_the_remaining_channels(self):
        # 7.1「ほかの割り当て先の操作は継続します」。残るチャンネルの要求は、
        # 同じ port でも取り消さない
        bench = self.slow_bench()
        pending = bench.read(TEMP, 0)
        bench.device.set_channels(
            [c for c in bench.device.channels if c.function_id != SERVO])
        answers = bench.after(0.5)
        self.assertEqual([(a.command, a.transaction_id) for a in answers],
                         [(Command.READ, pending.transaction_id)])

    def test_removing_a_whole_port_cancels_and_releases(self):
        # 7.1。port ごと外したときは、出力を解放し、処理中の要求を取り消す
        bench = self.slow_bench()
        first = bench.write(SERVO, 1, 100)
        self.assertEqual(first.command, Command.PENDING)
        before = len(bench.device.sent)
        bench.device.set_channels([c for c in bench.device.channels if c.port != 1])
        answers = [m.parse_response(d) for d in bench.device.sent[before:]]
        self.assertEqual(len(answers), 1)
        self.assertError(answers[0], ErrorCode.CANCELLED, SERVO, 1)
        self.assertEqual(bench.device.port_state(1), 'released')
        self.assertIsNone(bench.device.output_value(1))
        self.assertEqual(bench.after(1.0), [])

    # 5.17「同じチャンネルへの登録と解除は、受信順に処理します」

    def unsubscribe_request(self, bench, function_id, port, subscription_id):
        bench.tid += 1
        return m.build_request(
            Command.INPUT_UNSUBSCRIBE, bench.tid, encode_int('U14', function_id)
            + bytes([port]) + encode_int('U42', subscription_id))

    def test_unsubscribe_waits_for_a_subscribe_in_progress(self):
        bench = self.slow_bench()
        pending = bench.subscribe(BUTTON, 2, 10)
        self.assertEqual(pending.command, Command.PENDING)
        bench.clock.advance(0.1)
        # 登録の処理中に届いた解除は、登録が終わるまで待つ。100 ms を超えるので PENDING
        waiting = bench.unsubscribe(BUTTON, 2, 10)
        self.assertEqual(waiting.command, Command.PENDING)
        self.assertEqual((waiting.request_command, waiting.function_id, waiting.port,
                          waiting.wait), (Command.INPUT_UNSUBSCRIBE, BUTTON, 2, 300))
        self.assertEqual(bench.after(0.299), [])
        answers = bench.after(0.001)
        # 受信順: 登録の正常レスポンス、解除の正常レスポンス
        self.assertEqual([(a.command, a.transaction_id) for a in answers],
                         [(Command.INPUT_SUBSCRIBE, pending.transaction_id),
                          (Command.INPUT_UNSUBSCRIBE, waiting.transaction_id)])
        self.assertEqual(answers[1].subscription_id, 10)
        # 解除の応答の後に、登録は残らず、通知も出ない
        self.assertEqual(bench.device.subscription_ids(), {})
        bench.device.set_value(BUTTON, 2, 1)
        self.assertEqual(bench.after(1.0), [])
        self.assertEqual(bench.device.port_state(2), 'input')

    def test_unsubscribe_close_to_the_end_of_a_subscribe_needs_no_pending(self):
        bench = self.slow_bench()
        pending = bench.subscribe(BUTTON, 2, 10)
        bench.clock.advance(0.35)
        # 残りは 50 ms。100 ms 以内に最終の応答を返せるので、PENDING は要らない
        self.assertEqual(bench.send(self.unsubscribe_request(bench, BUTTON, 2, 10)), [])
        answers = bench.after(0.05)
        self.assertEqual([(a.command, a.transaction_id) for a in answers],
                         [(Command.INPUT_SUBSCRIBE, pending.transaction_id),
                          (Command.INPUT_UNSUBSCRIBE, bench.tid)])
        self.assertEqual(bench.device.subscription_ids(), {})

    def test_waiting_unsubscribe_with_another_id_keeps_the_registration(self):
        bench = self.slow_bench()
        bench.subscribe(BUTTON, 2, 10)
        self.assertEqual(bench.unsubscribe(BUTTON, 2, 99).command, Command.PENDING)
        answers = bench.after(0.4)
        self.assertEqual([a.command for a in answers],
                         [Command.INPUT_SUBSCRIBE, Command.INPUT_UNSUBSCRIBE])
        self.assertEqual(answers[1].subscription_id, 99)
        self.assertEqual(bench.device.subscription_ids(), {(BUTTON, 2): 10})

    def test_subscribe_after_a_waiting_unsubscribe_is_handled_last(self):
        bench = self.slow_bench()
        first = bench.subscribe(BUTTON, 2, 10)
        bench.clock.advance(0.05)
        waiting = bench.unsubscribe(BUTTON, 2, 10)
        bench.clock.advance(0.05)
        second = bench.subscribe(BUTTON, 2, 11)
        answers = bench.after(0.4)
        self.assertEqual([(a.command, a.transaction_id) for a in answers],
                         [(Command.INPUT_SUBSCRIBE, first.transaction_id),
                          (Command.INPUT_UNSUBSCRIBE, waiting.transaction_id),
                          (Command.INPUT_SUBSCRIBE, second.transaction_id)])
        self.assertEqual(bench.device.subscription_ids(), {(BUTTON, 2): 11})

    def test_unsubscribe_of_another_channel_does_not_wait(self):
        bench = self.slow_bench()
        bench.subscribe(BUTTON, 2, 10)
        self.assertEqual(bench.unsubscribe(BUTTON, 3, 10).command,
                         Command.INPUT_UNSUBSCRIBE)

    def test_waiting_unsubscribe_succeeds_when_the_subscribe_is_cancelled(self):
        bench = self.slow_bench()
        pending = bench.subscribe(BUTTON, 2, 10)
        waiting = bench.unsubscribe(BUTTON, 2, 10)
        self.assertEqual(waiting.command, Command.PENDING)
        bench.tid += 1
        answers = bench.send(m.build_request(Command.PORT_RELEASE, bench.tid, bytes([2])))
        # 取り消すのは登録だけ（7.1 の表）。解除は「一致する登録がない」成功で終わる
        self.assertEqual([a.command for a in answers], [Command.ERROR, Command.ACK])
        self.assertError(answers[0], ErrorCode.CANCELLED, BUTTON, 2)
        self.assertEqual(answers[0].transaction_id, pending.transaction_id)
        answers = bench.after(0.4)
        self.assertEqual([(a.command, a.transaction_id) for a in answers],
                         [(Command.INPUT_UNSUBSCRIBE, waiting.transaction_id)])
        self.assertEqual(bench.device.subscription_ids(), {})


class Notifications(SimulatorTestCase):
    """5.17"""

    def events(self, bench, changes):
        before = len(bench.device.sent)
        for value in changes:
            bench.clock.advance(0.01)
            bench.device.set_value(BUTTON, 1, value)
        return [m.parse_response(d) for d in bench.device.sent[before:]]

    def test_subscribe_returns_the_baseline_and_events_count_from_one(self):
        bench = Bench()
        bench.clock.advance(0.25)
        response = bench.subscribe(BUTTON, 1, 4398046511103)
        self.assertEqual((response.subscription_id, response.event_number,
                          response.value), (4398046511103, 0, 0))
        self.assertEqual(response.device_time, 250000)
        self.assertEqual(bench.device.port_state(1), 'input')
        events = self.events(bench, [1, 1, 0])        # 同じ値では通知しない
        self.assertEqual([(e.command, e.event_number, e.value) for e in events],
                         [(Command.INPUT_EVENT, 1, 1), (Command.INPUT_EVENT, 2, 0)])
        self.assertEqual(events[1].device_time - events[0].device_time, 20000)
        self.assertEqual({e.subscription_id for e in events}, {4398046511103})

    def test_only_boolean_inputs_can_be_subscribed(self):
        bench = Bench()
        self.assertError(bench.subscribe(TEMP, 0, 1), ErrorCode.BAD_REQUEST)
        self.assertError(bench.subscribe(RELAY, 0, 1), ErrorCode.UNSUPPORTED_FUNCTION_ID)
        self.assertError(bench.subscribe(MOTOR, 3, 1), ErrorCode.BAD_REQUEST)
        self.assertError(bench.subscribe(BUTTON, 0, 1), ErrorCode.BAD_PORT)

    def test_no_subscription_when_the_initial_value_is_unavailable(self):
        bench = Bench()
        bench.device.channel(BUTTON, 1).present = False
        self.assertError(bench.subscribe(BUTTON, 1, 1), ErrorCode.NOT_PRESENT)
        bench.device.channel(BUTTON, 1).present = True
        bench.device.channel(BUTTON, 1).measure_failed = True
        self.assertError(bench.subscribe(BUTTON, 1, 1), ErrorCode.MEASURE_FAILED)
        self.assertEqual(bench.device.subscription_ids(), {})

    def test_resubscribe_replaces_the_old_registration(self):
        bench = Bench()
        bench.subscribe(BUTTON, 1, 10)
        self.events(bench, [1])
        response = bench.subscribe(BUTTON, 1, 11)
        self.assertEqual((response.event_number, response.value), (0, 1))
        events = self.events(bench, [0])
        self.assertEqual([(e.subscription_id, e.event_number) for e in events], [(11, 1)])

    def test_unsubscribe_needs_all_three_to_match(self):
        bench = Bench()
        bench.subscribe(BUTTON, 1, 10)
        self.assertEqual(bench.unsubscribe(BUTTON, 1, 99).subscription_id, 99)
        self.assertEqual(bench.device.subscription_ids(), {(BUTTON, 1): 10})
        self.assertEqual(bench.unsubscribe(0x3E00, 0x7E, 10).command,
                         Command.INPUT_UNSUBSCRIBE)                  # 一覧にない組でも成功
        bench.unsubscribe(BUTTON, 1, 10)
        self.assertEqual(bench.device.subscription_ids(), {})
        self.assertEqual(self.events(bench, [1]), [])
        self.assertEqual(bench.device.port_state(1), 'input')        # 状態はそのまま

    def test_write_and_release_end_subscriptions_on_that_port(self):
        channels = [SimChannel('DIGITAL_IN', 2, value=0),
                    SimChannel('SERVO', 2, exponent=-1),
                    SimChannel('BUTTON', 1, value=0)]
        bench = Bench(channels)
        bench.subscribe(DIGITAL_IN, 2, 1)
        bench.subscribe(BUTTON, 1, 2)
        self.assertError(bench.write(SERVO, 2, 1801), ErrorCode.BAD_REQUEST)
        self.assertEqual(len(bench.device.subscription_ids()), 2)    # 拒否では維持
        self.assertEqual(bench.write(SERVO, 2, 900).command, Command.ACK)
        self.assertEqual(bench.device.subscription_ids(), {(BUTTON, 1): 2})
        bench.release(1)
        self.assertEqual(bench.device.subscription_ids(), {})

    def test_subscription_limit_is_busy(self):
        channels = [SimChannel('BUTTON', port, value=0) for port in range(3)]
        bench = Bench(channels, max_subscriptions=2)
        bench.subscribe(BUTTON, 0, 1)
        bench.subscribe(BUTTON, 1, 2)
        self.assertError(bench.subscribe(BUTTON, 2, 3), ErrorCode.BUSY)
        self.assertEqual(bench.subscribe(BUTTON, 1, 4).command, Command.INPUT_SUBSCRIBE)
        bench.unsubscribe(BUTTON, 0, 1)
        self.assertEqual(bench.subscribe(BUTTON, 2, 5).command, Command.INPUT_SUBSCRIBE)

    def test_event_number_and_device_time_wrap(self):
        bench = Bench()
        bench.device.time_offset_us = 2 ** 42 - 5000
        bench.subscribe(BUTTON, 1, 10)
        bench.device._subscriptions[(BUTTON, 1)][1] = 268435455
        events = self.events(bench, [1])
        self.assertEqual(events[0].event_number, 0)
        self.assertEqual(events[0].device_time, 5000)

    def test_reboot_clears_everything(self):
        bench = Bench()
        bench.write(MOTOR, 3, 5000)
        bench.subscribe(BUTTON, 1, 10)
        bench.device.reboot()
        self.assertEqual(bench.device.port_state(3), 'released')
        self.assertEqual(bench.device.subscription_ids(), {})
        self.assertError(bench.read(TEMP, 0), ErrorCode.DEVICE_RESET)


if __name__ == '__main__':
    unittest.main()
