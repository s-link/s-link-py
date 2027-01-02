"""ホスト側の義務（規格書 5.4、5.8、5.9、5.15、5.17、箇条 8、箇条 9）。

時間に関わる動作は、手で進める時計（ManualClock）で確かめる。実時間では待たない。
"""

import unittest

from slink import messages as m
from slink.codec import encode_int
from slink.constants import Command, ErrorCode
from slink.functions import FunctionDef, ValueRangeError
from slink.host import (ChannelListChanged, Connection, DeviceError, NotSentError,
                        RequestTimeout, SLinkError, TransactionIdAllocator,
                        UnsupportedDescriptorError, UnsupportedVersionError,
                        discover)
from slink.simulator import SimChannel, SimulatedDevice, loopback
from slink.transport import ManualClock, MidiInput, MidiOutput

from .support import Rig

TEMP, BUTTON, MOTOR, SERVO = 0x0304, 0x0500, 0x1004, 0x1001


def standard_channels():
    return [
        SimChannel('TEMP', 0, exponent=-2, value=2350),
        SimChannel('BUTTON', 1, value=0),
        SimChannel('DIGITAL_IN', 2, value=1),
        SimChannel('SERVO', 2, exponent=-1),
        SimChannel('MOTOR', 3, exponent=-2),
    ]


class SilentOutput(MidiOutput):
    """送ったものを記録するだけで、どこにも届けない出力ポート。"""

    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(bytes(data))


class Bare:
    """応答を試験が手で作る構成。デバイスはいない。"""

    def __init__(self, **options):
        self.clock = ManualClock()
        self.output = SilentOutput()
        self.connection = Connection(self.output, None, self.clock, **options)
        self.clock.add_listener(self.connection.tick)

    def last_tid(self):
        return m.parse_request(self.output.sent[-1]).transaction_id


def tids_of(sent):
    return [m.parse_request(data).transaction_id for data in sent]


class TransactionIds(unittest.TestCase):

    def test_allocator_starts_after_the_previous_value_and_wraps(self):
        allocator = TransactionIdAllocator(first=16382)
        got = []
        for _ in range(4):
            tid = allocator.allocate(0.0)
            got.append(tid)
            allocator.release(tid)
        self.assertEqual(got, [16382, 16383, 0, 1])

    def test_allocator_skips_waiting_and_quarantined_numbers(self):
        allocator = TransactionIdAllocator(first=16383)
        self.assertEqual(allocator.allocate(0.0), 16383)     # 応答待ち
        zero = allocator.allocate(0.0)
        allocator.quarantine(zero, until=5.0)                # 再利用待ち
        allocator._next = 16383
        self.assertEqual(allocator.allocate(4.999), 1)
        allocator._next = 16383
        self.assertEqual(allocator.allocate(5.0), 0)

    def test_requests_in_flight_never_share_a_number(self):
        bare = Bare()
        for _ in range(50):
            bare.connection.request_read(TEMP, 0)
        tids = tids_of(bare.output.sent)
        self.assertEqual(tids, list(range(1, 51)))
        self.assertEqual(len(bare.connection.pending_requests), 50)

    def test_timed_out_number_waits_one_second_after_the_deadline(self):
        bare = Bare(response_timeout=0.5)
        connection = bare.connection
        connection._tids._next = 7
        request = connection.request_read(TEMP, 0)
        bare.clock.advance(0.6)
        self.assertIsInstance(request.error, RequestTimeout)
        # 期限（0.5 秒）から 1 秒が過ぎるまでは、7 を飛ばす
        for now, expected in ((1.4, 8), (1.5, 7)):
            bare.clock.advance(now - bare.clock.now())
            connection._tids._next = 7
            handle = connection.request_read(TEMP, 0)
            self.assertEqual(handle.transaction_id, expected, now)

    def test_running_out_of_numbers_is_an_error(self):
        allocator = TransactionIdAllocator()
        for _ in range(16384):
            allocator.allocate(0.0)
        with self.assertRaises(SLinkError):
            allocator.allocate(0.0)


class Deadlines(unittest.TestCase):

    def test_request_fails_only_after_the_deadline(self):
        bare = Bare(response_timeout=0.5)
        request = bare.connection.request_hello()
        bare.clock.advance(0.499)
        self.assertFalse(request.done)
        bare.clock.advance(0.002)
        self.assertTrue(request.done)
        with self.assertRaises(RequestTimeout):
            request.result()
        self.assertEqual(bare.connection.stats['timeouts'], 1)

    def test_late_response_is_ignored(self):
        bare = Bare(response_timeout=0.5)
        request = bare.connection.request_hello()
        bare.clock.advance(0.6)
        bare.connection.feed(m.build_hello_response(request.transaction_id, 2, 1))
        self.assertIsInstance(request.error, RequestTimeout)
        self.assertIsNone(bare.connection.hello_info)
        self.assertEqual(bare.connection.stats['discarded'], 1)

    def test_pending_restarts_the_wait_from_its_arrival(self):
        bare = Bare(response_timeout=0.5, pending_margin=0.0)
        request = bare.connection.request_read(TEMP, 0)
        tid = request.transaction_id
        bare.clock.advance(0.4)
        bare.connection.feed(m.build_pending(tid, Command.READ, TEMP, 0, 2000))
        bare.clock.advance(1.9)
        self.assertFalse(request.done)
        # もう一度 PENDING。その時点から数え直す
        bare.connection.feed(m.build_pending(tid, Command.READ, TEMP, 0, 300))
        self.assertEqual(request.pending_count, 2)
        bare.clock.advance(0.299)
        self.assertFalse(request.done)
        bare.clock.advance(0.002)
        self.assertIsInstance(request.error, RequestTimeout)

    def test_response_after_pending_completes_the_request(self):
        bare = Bare(response_timeout=0.5)
        request = bare.connection.request_read(TEMP, 0)
        tid = request.transaction_id
        bare.connection.feed(m.build_pending(tid, Command.READ, TEMP, 0, 3000))
        bare.clock.advance(2.9)
        bare.connection.feed(m.build_read_response(tid, TEMP, 0, encode_int('S28', 2350)))
        self.assertEqual(request.result().value, encode_int('S28', 2350))

    def test_wait_returns_the_response_or_raises(self):
        rig = Rig([SimChannel('TEMP', 0, exponent=-2, value=2350, delay=0.8)])
        start = rig.clock.now()
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)
        self.assertAlmostEqual(rig.clock.now() - start, 0.8, places=2)
        rig.device.connect(None)      # 応答が届かなくなる
        with self.assertRaises(RequestTimeout):
            rig.connection.read('TEMP', 0)

    def test_invalid_responses_are_discarded_and_the_wait_continues(self):
        bare = Bare()
        connection = bare.connection
        request = connection.request_read(TEMP, 0)
        tid = request.transaction_id
        wrong = [
            m.build_read_response(tid + 1, TEMP, 0, bytes(4)),            # 別の番号
            m.build_read_response(tid, TEMP, 1, bytes(4)),                # port が違う
            m.build_read_response(tid, 0x0305, 0, bytes(2)),              # 機能が違う
            m.build_read_response(tid, TEMP, 0, bytes(3)),                # 値が短い
            m.build_ack(tid, Command.WRITE, TEMP, 0),                     # ACK は来ないはず
            m.build_keepalive_response(tid),                              # コマンドが違う
            m.build_error(tid, Command.WRITE, TEMP, 0, 1),                # 別のリクエストの ERROR
            m.build_pending(tid, Command.WRITE, TEMP, 0, 5000),
            m.encode_frame(Command.READ, encode_int('U14', tid)),         # 欄が足りない
            m.build_read_response(tid, TEMP, 0, bytes(4))[:-2] + b'\xF7',  # 長さが合わない
            m.encode_frame(0x33, encode_int('U14', tid)),                 # 知らないコマンド
            bytes([0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7]),                  # 他社の SysEx
        ]
        for data in wrong:
            connection.feed(data)
            self.assertFalse(request.done, data)
        self.assertEqual(connection.stats['discarded'], len(wrong) - 1)
        self.assertEqual(bare.output.sent, bare.output.sent[:1])   # 何も返信しない
        connection.feed(m.build_read_response(tid, TEMP, 0, bytes(4)))
        self.assertTrue(request.done)

    def test_error_response_carries_the_code(self):
        bare = Bare()
        request = bare.connection.request_read(TEMP, 0)
        bare.connection.feed(m.build_error(request.transaction_id, Command.READ, TEMP, 0,
                                           ErrorCode.NOT_PRESENT))
        with self.assertRaises(DeviceError) as caught:
            request.result()
        self.assertEqual(caught.exception.code, ErrorCode.NOT_PRESENT)
        self.assertEqual(caught.exception.name, 'NOT_PRESENT')

    def test_responses_match_by_transaction_id_in_any_order(self):
        bare = Bare()
        first = bare.connection.request_write(MOTOR, 3, encode_int('S28', 100))
        second = bare.connection.request_write(MOTOR, 3, encode_int('S28', 200))
        bare.connection.feed(m.build_ack(second.transaction_id, Command.WRITE, MOTOR, 3))
        self.assertTrue(second.done)
        self.assertFalse(first.done)
        bare.connection.feed(m.build_ack(first.transaction_id, Command.WRITE, MOTOR, 3))
        self.assertTrue(first.done)

    def test_fragmented_input_with_realtime_bytes(self):
        bare = Bare()
        request = bare.connection.request_hello()
        data = m.build_hello_response(request.transaction_id, 2, 1)
        for byte in data:
            bare.connection.feed(bytes([0xF8, byte, 0xFE]))
        self.assertEqual(request.result().version_minor, 2)

    def test_done_callback(self):
        bare = Bare()
        seen = []
        request = bare.connection.request_keepalive()
        request.add_done_callback(seen.append)
        bare.connection.feed(m.build_keepalive_response(request.transaction_id))
        request.add_done_callback(seen.append)
        self.assertEqual(seen, [request, request])


class Keepalive(unittest.TestCase):

    def max_gap(self, rig, start_index, start_time):
        """ホストの送信間隔の最大値を、模擬デバイスの受信記録から求める。"""
        return max(b - a for a, b in zip(self.times[start_index:],
                                         self.times[start_index + 1:]))

    def make_rig(self, channels=None, **options):
        rig = Rig(standard_channels() if channels is None else channels, **options)
        self.times = []
        original = rig.output.send

        def send(data):
            self.times.append(rig.clock.now())
            original(data)

        rig.output.send = send
        return rig

    def test_failed_send_does_not_count_as_a_send(self):
        # 箇条 8、箇条 9 の 30。送れなかったリクエストで「前回の送信時刻」を進めない
        rig = Rig(standard_channels())
        rig.connection.write('MOTOR', 3, 50)
        times = []
        failing = [False]
        original = rig.output.send

        def send(data):
            if failing[0]:
                raise OSError('送れない')
            times.append(rig.clock.now())
            original(data)

        rig.output.send = send
        start = rig.clock.now()
        times.append(start)
        for _ in range(2):
            rig.clock.advance(0.45)
            failing[0] = True
            with self.assertRaises(OSError):
                rig.connection.request_read(TEMP, 0)
            failing[0] = False
        rig.clock.advance(1.0)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLessEqual(max(gaps), 1.0)
        self.assertEqual(rig.device.port_state(3), 'output')
        # 送れなかったリクエストは、応答待ちに残らない
        self.assertEqual([r for r in rig.connection.pending_requests
                          if r.command == Command.READ], [])

    def test_keepalive_is_retried_when_its_send_fails(self):
        # 箇条 9 の 30。KEEPALIVE そのものが送れなかったときも、次の tick() で送りなおす
        rig = Rig(standard_channels())
        rig.connection.write('MOTOR', 3, 50)
        start = rig.clock.now()
        times = []
        original = rig.output.send

        def send(data):
            if abs(rig.clock.now() - start - 0.5) < 1e-9:
                raise OSError('送れない')
            times.append(rig.clock.now())
            original(data)

        rig.output.send = send
        rig.clock.advance(0.499)
        with self.assertRaises(OSError):
            rig.clock.advance(0.001)
        rig.clock.advance(0.5)
        self.assertAlmostEqual(times[0] - start, 0.501, places=6)

    def test_nothing_is_sent_when_nothing_is_maintained(self):
        rig = self.make_rig()
        rig.connection.read('TEMP', 0)
        count = len(rig.output.sent)
        rig.clock.advance(5.0)
        self.assertEqual(len(rig.output.sent), count)

    def test_output_is_kept_alive(self):
        rig = self.make_rig()
        rig.connection.write('MOTOR', 3, 50)
        start = len(rig.output.sent)
        rig.clock.advance(10.0)
        self.assertEqual(rig.device.port_state(3), 'output')
        self.assertEqual(set(rig.sent_commands(start)), {Command.KEEPALIVE})
        self.assertEqual(len(rig.output.sent) - start, 20)       # 0.5 秒ごと
        self.assertLessEqual(self.max_gap(rig, 0, 0), 1.0)
        self.assertEqual(rig.connection.stats['keepalive_failures'], 0)
        # 解放したら止まる
        rig.connection.release(3)
        count = len(rig.output.sent)
        rig.clock.advance(5.0)
        self.assertEqual(len(rig.output.sent), count)

    def test_other_requests_count_as_traffic(self):
        rig = self.make_rig()
        rig.connection.write('MOTOR', 3, 50)
        start = len(rig.output.sent)
        for _ in range(20):
            rig.clock.advance(0.3)
            rig.connection.read('TEMP', 0)
        self.assertEqual(set(rig.sent_commands(start)), {Command.READ})
        self.assertEqual(rig.device.port_state(3), 'output')

    def test_subscription_is_kept_alive(self):
        rig = self.make_rig()
        events = []
        rig.connection.subscribe('BUTTON', 1, events.append)
        rig.clock.advance(6.0)
        rig.device.set_value(BUTTON, 1, 1)
        self.assertEqual([e.value for e in events], [1])
        self.assertLessEqual(self.max_gap(rig, 0, 0), 1.0)

    def test_keepalive_continues_while_waiting_after_pending(self):
        rig = self.make_rig([SimChannel('TEMP', 0, exponent=-2, value=2350, delay=5.0)])
        start = len(rig.output.sent)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)
        commands = rig.sent_commands(start)
        self.assertEqual(commands[0], Command.READ)
        self.assertEqual(set(commands[1:]), {Command.KEEPALIVE})
        self.assertGreaterEqual(len(commands), 9)
        # 読み終えたら、維持するものはない
        count = len(rig.output.sent)
        rig.clock.advance(3.0)
        self.assertEqual(len(rig.output.sent), count)

    def test_interval_must_be_shorter_than_one_second(self):
        with self.assertRaises(ValueError):
            Connection(SilentOutput(), None, ManualClock(), keepalive_interval=1.0)

    def test_host_notices_when_it_was_silent_for_too_long(self):
        clock = ManualClock()
        device = SimulatedDevice(clock, standard_channels())
        output, input_port = loopback(device)
        connection = Connection(output, input_port, clock, first_subscription_id=1)
        clock.add_listener(device.tick)       # ホストの tick は呼ばれない
        connection.initialize()
        lost = []
        connection.on_link_lost = lambda: lost.append(True)
        connection.write('MOTOR', 3, 50)
        subscription = connection.subscribe('BUTTON', 1)
        clock.advance(2.5)
        self.assertEqual(device.port_state(3), 'released')
        connection.tick()
        self.assertEqual(lost, [True])
        self.assertEqual(connection.output_ports, frozenset())
        self.assertFalse(subscription.active)
        self.assertEqual(subscription.end_reason, 'link_lost')
        self.assertFalse(connection.maintaining)


class Versions(unittest.TestCase):

    def test_older_minor_version_gets_no_more_requests(self):
        rig = Rig(standard_channels(), connect=False,
                  device_options={'version_minor': 1})
        with self.assertRaises(UnsupportedVersionError):
            rig.connection.hello()
        count = len(rig.output.sent)
        with self.assertRaises(UnsupportedVersionError):
            rig.connection.request_capability(0)
        with self.assertRaises(UnsupportedVersionError):
            rig.connection.request_read(TEMP, 0)
        self.assertEqual(len(rig.output.sent), count)

    def test_newer_minor_version_is_used_with_known_commands(self):
        rig = Rig(standard_channels(), device_options={'version_minor': 3})
        self.assertEqual(rig.connection.hello_info.version_minor, 3)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)

    def test_hello_reports_the_function_table_revision(self):
        rig = Rig(standard_channels(), device_options={'function_table_revision': 7})
        self.assertEqual(rig.connection.hello_info, (2, 7))


class ChannelLists(unittest.TestCase):

    def capability_indexes(self, rig, start=0):
        return [m.parse_request(d).index for d in rig.output.sent[start:]
                if d[5] == Command.CAPABILITY]

    def test_procedure_with_channel_status(self):
        channels = [SimChannel('TEMP', port, exponent=-2, value=port) for port in range(15)]
        channels[4].present = False
        rig = Rig(channels, connect=False)
        result = rig.connection.refresh_channels()
        self.assertEqual(rig.sent_commands(), [
            Command.CAPABILITY, Command.CHANNEL_STATUS, Command.CAPABILITY,
            Command.CAPABILITY, Command.CAPABILITY, Command.CHANNEL_STATUS])
        self.assertEqual(self.capability_indexes(rig), [0, 0, 7, 14])
        self.assertEqual([c.port for c in result], list(range(15)))
        self.assertEqual([c.status.name for c in result[3:6]],
                         ['AVAILABLE', 'NOT_CONNECTED', 'AVAILABLE'])
        self.assertEqual(rig.connection.capability_revision, 0)

    def test_procedure_without_channel_status(self):
        channels = [SimChannel('TEMP', port, exponent=-2) for port in range(15)]
        rig = Rig(channels, connect=False,
                  device_options={'unimplemented': ['CHANNEL_STATUS']})
        result = rig.connection.refresh_channels()
        self.assertEqual(rig.sent_commands(), [
            Command.CAPABILITY, Command.CHANNEL_STATUS, Command.CAPABILITY,
            Command.CAPABILITY])
        self.assertEqual(self.capability_indexes(rig), [0, 7, 14])
        self.assertEqual(len(result), 15)
        self.assertTrue(all(c.status is None for c in result))
        self.assertIsNone(rig.connection.capability_revision)
        self.assertIsNone(rig.connection.poll_channel_status())

    def test_index_advances_by_the_number_returned(self):
        channels = [SimChannel('TEMP', port, exponent=-2) for port in range(8)]
        rig = Rig(channels, connect=False,
                  device_options={'max_descriptors': 3,
                                  'unimplemented': ['CHANNEL_STATUS']})
        self.assertEqual(len(rig.connection.refresh_channels()), 8)
        self.assertEqual(self.capability_indexes(rig), [0, 3, 6])

    def test_device_without_channels(self):
        rig = Rig([], connect=False)
        self.assertEqual(rig.connection.refresh_channels(), [])
        self.assertEqual(self.capability_indexes(rig), [0, 0])

    def test_list_changing_midway_is_read_again(self):
        channels = [SimChannel('TEMP', port, exponent=-2) for port in range(15)]
        rig = Rig(channels, connect=False)
        original = rig.output.send
        seen = []

        def send(data):
            if data[5] == Command.CAPABILITY:
                seen.append(data)
                if len(seen) == 3:      # 2 回目の一覧取得の途中で、一覧が短くなる
                    rig.device.set_channels(channels[:5])
            original(data)

        rig.output.send = send
        result = rig.connection.refresh_channels()
        self.assertEqual(len(result), 5)
        self.assertEqual(rig.connection.capability_revision, 1)
        self.assertEqual(self.capability_indexes(rig), [0, 0, 7, 0, 0])

    def test_gives_up_when_the_list_keeps_changing(self):
        channels = [SimChannel('TEMP', port, exponent=-2) for port in range(3)]
        rig = Rig(channels, connect=False)
        original = rig.output.send

        def send(data):
            if data[5] == Command.CHANNEL_STATUS:
                rig.device.set_channels(rig.device.channels)
            original(data)

        rig.output.send = send
        start = rig.clock.now()
        with self.assertRaises(ChannelListChanged):
            rig.connection.refresh_channels(max_attempts=3, retry_interval=0.2)
        self.assertAlmostEqual(rig.clock.now() - start, 0.4, places=2)   # 間隔を空けた

    def test_poll_updates_status_or_reads_the_list_again(self):
        channels = [SimChannel('TEMP', 0, exponent=-2, value=1),
                    SimChannel('TEMP', 1, exponent=-2, present=False)]
        rig = Rig(channels)
        connection = rig.connection
        self.assertEqual([c.status for c in connection.channels], [1, 2])
        channels[0].disabled, channels[1].present = True, True
        start = len(rig.output.sent)
        self.assertIs(connection.poll_channel_status(), False)
        self.assertEqual(rig.sent_commands(start), [Command.CHANNEL_STATUS])
        self.assertEqual([c.status for c in connection.channels], [3, 1])
        rig.device.set_channels(channels + [SimChannel('BUTTON', 2, value=0)])
        self.assertIs(connection.poll_channel_status(), True)
        self.assertEqual(len(connection.channels), 3)
        self.assertEqual(connection.capability_revision, 1)

    def test_unknown_functions_keep_their_position(self):
        channels = [SimChannel(0x3E05, 0, value=b'\x01\x02\x03'),
                    SimChannel(0x2222, 1, value=b'\x05', present=False),
                    SimChannel('TEMP', 2, exponent=-2, value=2350)]
        rig = Rig(channels)
        result = rig.connection.channels
        self.assertEqual([c.function for c in result[:2]], [None, None])
        self.assertEqual([c.status for c in result], [1, 2, 1])
        self.assertEqual(result[2].function.name, 'TEMP')
        reading = rig.connection.read(0x3E05, 0)
        self.assertEqual(reading.data, b'\x01\x02\x03')
        self.assertIsNone(reading.values)
        with self.assertRaises(SLinkError):
            reading.value

    def test_function_table_access_wins_over_flags_bit0(self):
        rig = Rig([SimChannel('TEMP', 0, flags=0x01, exponent=-2, value=1),
                   SimChannel('MOTOR', 3, flags=0x00, exponent=-2)])
        self.assertFalse(rig.connection.channel('TEMP', 0).is_output)
        self.assertTrue(rig.connection.channel('MOTOR', 3).is_output)

    def test_other_descriptor_size_blocks_channel_operations(self):
        bare = Bare()
        connection = bare.connection

        def answer():
            tid = bare.last_tid()
            connection.feed(m.encode_frame(
                Command.CAPABILITY, encode_int('U14', tid) + bytes([1, 0, 10]) + bytes(10)))

        original = bare.output.send
        bare.output.send = lambda data: (original(data), answer())
        with self.assertRaises(UnsupportedDescriptorError):
            connection.refresh_channels()
        self.assertIsNone(connection.channels)
        with self.assertRaises(SLinkError):
            connection.read('TEMP', 0)

    def test_invalid_capability_response_is_discarded(self):
        bare = Bare(response_timeout=0.5)
        request = bare.connection.request_capability(0)
        tid = request.transaction_id
        descriptor = m.ChannelDescriptor(TEMP, 0, 0, 0, 0, -2)
        # index がリクエストと違う応答、個数が total を超える応答
        bare.connection.feed(m.build_capability_response(tid, 9, 7, [descriptor]))
        bare.connection.feed(m.encode_frame(
            Command.CAPABILITY, encode_int('U14', tid) + bytes([1, 0, 8])
            + descriptor.encode() * 2))
        self.assertFalse(request.done)
        self.assertEqual(bare.connection.stats['discarded'], 2)
        bare.clock.advance(0.6)
        self.assertIsInstance(request.error, RequestTimeout)

    def test_lookup_requires_a_fetched_list(self):
        rig = Rig(standard_channels(), connect=False)
        with self.assertRaises(SLinkError):
            rig.connection.read('TEMP', 0)
        rig.connection.initialize()
        with self.assertRaises(LookupError):
            rig.connection.read('TEMP', 5)
        self.assertEqual([c.name for c in rig.connection.find_channels(port=2)],
                         ['DIGITAL_IN', 'SERVO'])


class ReadWrite(unittest.TestCase):

    def test_initialize_collects_the_identity(self):
        rig = Rig(standard_channels(), device_options={
            'model_id': 'com.example.board', 'device_id': 'ABC', 'firmware_version': '1.2'})
        connection = rig.connection
        self.assertEqual((connection.model_id, connection.device_id,
                          connection.firmware_version), ('com.example.board', 'ABC', '1.2'))

    def test_optional_commands_may_be_missing(self):
        rig = Rig(standard_channels(), device_options={
            'unimplemented': ['MODEL_ID', 'DEVICE_ID', 'FIRMWARE_VERSION', 'PORT_NAME',
                              'CHANNEL_ELECTRICAL', 'CHANNEL_STATUS']})
        connection = rig.connection
        self.assertEqual((connection.model_id, connection.device_id,
                          connection.firmware_version), (None, None, None))
        self.assertIsNone(connection.channel_electrical('TEMP', 0))
        self.assertEqual(connection.port_label(3), '3')
        self.assertEqual(connection.read('TEMP', 0).value, 23.5)

    def test_write_converts_units(self):
        rig = Rig([SimChannel('SERVO', 4, exponent=-1),
                   SimChannel('STEPPER', 5, exponent=-1),
                   SimChannel('RGB', 6, led_count=4),
                   SimChannel('RELAY', 7),
                   SimChannel('LEVEL', 8, exponent=0)])
        connection, device = rig.connection, rig.device
        connection.write('SERVO', 4, 90)
        self.assertEqual(device.output_value(4), (SERVO, {'angle': 900}))
        connection.write('STEPPER', 5, angle=-720.5, speed=30)
        self.assertEqual(device.output_value(5)[1], {'angle': -7205, 'speed': 30})
        connection.write('RGB', 6, (3, 127, 0, 64))
        self.assertEqual(device.output_value(6)[1], {'index': 3, 'r': 127, 'g': 0, 'b': 64})
        connection.write('RELAY', 7, True)
        self.assertEqual(device.output_value(7)[1], {'value': 1})
        connection.write('LEVEL', 8, 100)
        self.assertEqual(device.output_value(8)[1], {'value': 100})
        connection.write('SERVO', 4, 1800, raw=True)
        self.assertEqual(device.output_value(4)[1], {'angle': 1800})
        self.assertEqual(connection.output_ports, frozenset([4, 5, 6, 7, 8]))

    def test_unacceptable_values_are_stopped_before_sending(self):
        rig = Rig([SimChannel('MOTOR', 3, flags=0x21, exponent=-2),
                   SimChannel('LEVEL', 4, flags=0x05, exponent=-2)])
        connection = rig.connection
        count = len(rig.output.sent)
        for function, port, value in (('MOTOR', 3, 100.01), ('MOTOR', 3, -1),
                                      ('LEVEL', 4, 99), ('LEVEL', 4, 200)):
            with self.assertRaises(ValueRangeError):
                connection.write(function, port, value)
        self.assertEqual(len(rig.output.sent), count)
        self.assertEqual(connection.output_ports, frozenset())
        # 確認を外すと、デバイスが BAD_REQUEST で拒否する。丸めて受理はしない
        with self.assertRaises(DeviceError) as caught:
            connection.write('LEVEL', 4, 99, validate=False)
        self.assertEqual(caught.exception.code, ErrorCode.BAD_REQUEST)
        self.assertEqual(rig.device.port_state(4), 'released')
        self.assertEqual(connection.output_ports, frozenset())

    def test_output_is_tracked_from_pending_but_not_from_a_timeout(self):
        # SPEC-QUESTIONS の 27
        bare = Bare(response_timeout=0.5)
        connection = bare.connection
        first = connection.request_write(MOTOR, 3, encode_int('S28', 100))
        bare.clock.advance(0.6)                      # 応答なし
        self.assertIsInstance(first.error, RequestTimeout)
        self.assertEqual(connection.output_ports, frozenset())
        second = connection.request_write(MOTOR, 3, encode_int('S28', 100))
        tid = second.transaction_id
        connection.feed(m.build_error(tid + 1, Command.WRITE, MOTOR, 3, 1))
        self.assertEqual(connection.output_ports, frozenset())
        connection.feed(m.build_pending(tid, Command.WRITE, MOTOR, 3, 200))
        self.assertEqual(connection.output_ports, frozenset([3]))
        connection.feed(m.build_error(tid, Command.WRITE, MOTOR, 3, ErrorCode.BUSY))
        self.assertEqual(connection.output_ports, frozenset([3]))   # 切り替わったまま
        third = connection.request_write(SERVO, 2, encode_int('U14', 100))
        connection.feed(m.build_error(third.transaction_id, Command.WRITE, SERVO, 2, 1))
        self.assertEqual(connection.output_ports, frozenset([3]))   # PENDING なしの ERROR

    def test_release_and_release_outputs(self):
        rig = Rig(standard_channels())
        connection = rig.connection
        connection.write('MOTOR', 3, 10)
        connection.write('SERVO', 2, 10)
        connection.release(3)
        self.assertEqual(connection.output_ports, frozenset([2]))
        start = len(rig.output.sent)
        connection.release_outputs()
        self.assertEqual([m.parse_request(d).port for d in rig.output.sent[start:]], [2, 3])
        self.assertEqual(rig.device.port_state(2), 'released')
        self.assertEqual(connection.output_ports, frozenset())

    def test_port_name_is_asked_once_per_port(self):
        rig = Rig(standard_channels(), device_options={'port_names': {2: '左端子'}})
        connection = rig.connection
        start = len(rig.output.sent)
        self.assertEqual(connection.port_label(2), '左端子')
        self.assertEqual(connection.port_label(2), '左端子')
        self.assertEqual(connection.port_label(0), '0')       # 名前が空なら番号
        self.assertEqual(connection.port_label(0), '0')
        self.assertEqual(rig.sent_commands(start), [Command.PORT_NAME, Command.PORT_NAME])

    def test_channel_electrical(self):
        rig = Rig([SimChannel('ANALOG_IN', 2, bits=12, reference_mv=3300, value=2048,
                              electrical={'pull_mv': 2500, 'pull_ohm': 235000})])
        self.assertEqual(rig.connection.channel_electrical('ANALOG_IN', 2),
                         {'pull_mv': 2500, 'pull_ohm': 235000})

    def test_unofficial_functions_need_the_model_id_of_this_connection(self):
        blink = FunctionDef(0x3E00, 'BLINK_RATE', '点滅', 'Blink rate', 'write',
                            'quantity', 'Hz', 'value U14')
        official = FunctionDef(0x0999, 'X', 'x', 'x', 'read', 'adc', None, 'value U7')
        channels = [SimChannel(blink, 0, exponent=-1)]
        rig = Rig(channels, connect=False, device_options={'model_id': 'com.example.a'})
        connection = rig.connection
        connection.hello()
        connection.refresh_channels()
        with self.assertRaises(SLinkError):          # model_id をまだ確かめていない
            connection.register_functions('com.example.a', [blink])
        connection.get_model_id()
        with self.assertRaises(SLinkError):          # 別の機種の定義
            connection.register_functions('com.example.b', [blink])
        with self.assertRaises(ValueError):          # 非公式番号帯の外
            connection.register_functions('com.example.a', [official])
        self.assertIsNone(connection.channel(0x3E00, 0).function)
        connection.register_functions('com.example.a', [blink])
        connection.write('BLINK_RATE', 0, 2.5)
        self.assertEqual(rig.device.output_value(0), (0x3E00, {'value': 25}))


class Subscriptions(unittest.TestCase):

    def setUp(self):
        self.rig = Rig(standard_channels())
        self.connection = self.rig.connection
        self.device = self.rig.device
        self.events = []

    def press(self, value, after=0.01):
        self.rig.clock.advance(after)
        self.device.set_value(BUTTON, 1, value)

    def test_baseline_then_events_with_elapsed_time(self):
        subscription = self.connection.subscribe('BUTTON', 1, self.events.append)
        self.assertTrue(subscription.active)
        self.assertEqual((subscription.value, subscription.event_number), (0, 0))
        self.press(1, after=0.25)
        self.press(0, after=0.125)
        self.assertEqual([(e.value, e.event_number, e.gap, e.resync) for e in self.events],
                         [(1, 1, False, False), (0, 2, False, False)])
        self.assertEqual([e.elapsed_us for e in self.events], [250000, 125000])
        self.assertEqual(subscription.value, 0)

    def test_every_registration_gets_a_new_subscription_id(self):
        first = self.connection.subscribe('BUTTON', 1)
        first_id = first.subscription_id
        second = self.connection.subscribe('DIGITAL_IN', 2)
        third = self.connection.subscribe('BUTTON', 1)       # 同じチャンネルの再登録
        self.assertEqual(len({first_id, second.subscription_id, third.subscription_id}), 3)
        self.assertFalse(first.active)
        self.assertEqual(first.end_reason, 'replaced')
        self.assertEqual(self.device.subscription_ids()[(BUTTON, 1)], third.subscription_id)

    def test_default_first_subscription_id_is_random(self):
        ids = {Connection(SilentOutput(), None, ManualClock())._next_subscription_id
               for _ in range(4)}
        self.assertGreater(len(ids), 1)
        self.assertTrue(all(0 <= i < 2 ** 42 for i in ids))

    def test_events_of_other_registrations_are_skipped(self):
        subscription = self.connection.subscribe('BUTTON', 1, self.events.append)
        time = subscription.device_time
        stale = subscription.subscription_id - 1
        self.connection.feed(m.build_input_event(stale, 1, BUTTON, 1, time + 5, 1))
        self.connection.feed(m.build_input_event(subscription.subscription_id, 1,
                                                 0x0100, 2, time + 5, 1))
        self.assertEqual(self.events, [])
        self.assertEqual(self.connection.stats['events_ignored'], 2)
        self.assertEqual(subscription.event_number, 0)

    def test_gap_triggers_a_new_registration(self):
        subscription = self.connection.subscribe('BUTTON', 1, self.events.append)
        old_id = subscription.subscription_id
        self.press(1)
        self.device.drop_events(2)
        self.press(0)
        self.press(1)
        start = len(self.rig.output.sent)
        self.press(0)                          # 番号 4 が届く。2 と 3 が欠落
        self.assertEqual(self.rig.sent_commands(start), [Command.INPUT_SUBSCRIBE])
        self.assertNotEqual(subscription.subscription_id, old_id)
        self.assertEqual(self.device.subscription_ids()[(BUTTON, 1)],
                         subscription.subscription_id)
        self.assertEqual([(e.value, e.event_number, e.gap, e.resync) for e in self.events],
                         [(1, 1, False, False), (0, 4, True, False), (0, 0, False, True)])
        self.assertIsNone(self.events[-1].elapsed_us)
        self.assertEqual(subscription.missed_count, 1)
        # 新しい基準から、また 1 から数える。古い ID の通知は読み飛ばす
        self.connection.feed(m.build_input_event(old_id, 5, BUTTON, 1, 0, 1))
        self.press(1)
        self.assertEqual((self.events[-1].event_number, self.events[-1].gap), (1, False))
        self.assertEqual(len(self.events), 4)

    def test_event_number_wraps_without_a_gap(self):
        subscription = self.connection.subscribe('BUTTON', 1, self.events.append)
        subscription.event_number = 268435455
        self.device._subscriptions[(BUTTON, 1)][1] = 268435455
        self.press(1)
        self.assertEqual((self.events[0].event_number, self.events[0].gap), (0, False))

    def test_unsubscribe(self):
        subscription = self.connection.subscribe('BUTTON', 1, self.events.append)
        self.connection.unsubscribe(subscription)
        self.assertFalse(subscription.active)
        self.assertEqual(self.connection.subscriptions, [])
        self.assertEqual(self.device.subscription_ids(), {})
        self.press(1)
        self.assertEqual(self.events, [])
        self.assertFalse(self.connection.maintaining)

    def test_only_boolean_inputs(self):
        count = len(self.rig.output.sent)
        with self.assertRaises(NotSentError):
            self.connection.subscribe('TEMP', 0)
        with self.assertRaises(NotSentError):
            self.connection.subscribe('MOTOR', 3)
        self.assertEqual(len(self.rig.output.sent), count)

    def test_failed_registration_is_not_active(self):
        self.device.channel(BUTTON, 1).present = False
        with self.assertRaises(DeviceError) as caught:
            self.connection.subscribe('BUTTON', 1)
        self.assertEqual(caught.exception.code, ErrorCode.NOT_PRESENT)
        self.assertEqual(self.connection.subscriptions, [])

    def test_write_or_release_on_the_port_ends_the_registration(self):
        on_two = self.connection.subscribe('DIGITAL_IN', 2)
        on_one = self.connection.subscribe('BUTTON', 1)
        self.connection.write('SERVO', 2, 90)
        self.assertEqual((on_two.active, on_two.end_reason), (False, 'write'))
        self.assertTrue(on_one.active)
        self.connection.release(1)
        self.assertEqual((on_one.active, on_one.end_reason), (False, 'port_release'))

    def test_unsupported_device_reports_unsupported_command(self):
        rig = Rig(standard_channels(), device_options={
            'unimplemented': ['INPUT_SUBSCRIBE', 'INPUT_UNSUBSCRIBE']})
        with self.assertRaises(DeviceError) as caught:
            rig.connection.subscribe('BUTTON', 1)
        self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED_COMMAND)


class DeviceReset(unittest.TestCase):

    def test_reset_is_detected_and_recovered(self):
        rig = Rig(standard_channels())
        connection, device = rig.connection, rig.device
        events, resets = [], []
        connection.on_device_reset = lambda: resets.append(True)
        subscription = connection.subscribe('BUTTON', 1, events.append)
        old_id = subscription.subscription_id
        connection.write('MOTOR', 3, 50)

        device.reboot()
        with self.assertRaises(DeviceError) as caught:
            connection.read('TEMP', 0)
        self.assertEqual(caught.exception.code, ErrorCode.DEVICE_RESET)
        self.assertEqual(resets, [True])
        self.assertTrue(connection.reset_detected)
        self.assertFalse(subscription.active)
        self.assertEqual(subscription.end_reason, 'device_reset')
        self.assertEqual(connection.output_ports, frozenset())

        start = len(rig.output.sent)
        restored = connection.recover()
        commands = rig.sent_commands(start)
        self.assertEqual(commands[0], Command.HELLO)             # HELLO からやり直す
        self.assertEqual(commands[1], Command.CAPABILITY)
        self.assertEqual(commands[-1], Command.INPUT_SUBSCRIBE)
        self.assertNotIn(Command.WRITE, commands)                # 出力は自動で再開しない
        self.assertEqual(restored, [subscription])
        self.assertFalse(connection.reset_detected)
        self.assertTrue(subscription.active)
        self.assertNotEqual(subscription.subscription_id, old_id)
        self.assertEqual([(e.resync, e.value) for e in events], [(True, 0)])
        rig.clock.advance(0.01)
        device.set_value(BUTTON, 1, 1)
        self.assertEqual((events[-1].value, events[-1].event_number), (1, 1))
        self.assertEqual(device.port_state(3), 'released')

    def test_close_ends_everything(self):
        rig = Rig(standard_channels())
        connection = rig.connection
        subscription = connection.subscribe('BUTTON', 1)
        connection.write('MOTOR', 3, 50)
        rig.device.connect(None)
        waiting = connection.request_read(TEMP, 0)
        connection.close()
        self.assertTrue(waiting.done)
        self.assertIsNotNone(waiting.error)
        self.assertFalse(subscription.active)
        self.assertFalse(connection.maintaining)


class DuplicatingInput(MidiInput):
    """別の入力ポートに届いたものが、こちらにも届く（合流・複製する経路）。"""

    def __init__(self):
        self.callback = None

    def set_callback(self, callback):
        self.callback = callback


class Discovery(unittest.TestCase):

    def build(self, device_count, **device_options):
        clock = ManualClock()
        devices, outputs, inputs = [], [], []
        for number in range(device_count):
            device = SimulatedDevice(clock, standard_channels(),
                                     device_id='DEV%d' % number, **device_options)
            output, input_port = loopback(device)
            devices.append(device)
            outputs.append(output)
            inputs.append(input_port)
            clock.add_listener(device.tick)
        return clock, devices, outputs, inputs

    def test_pairs_outputs_with_the_inputs_that_answered(self):
        clock, devices, outputs, inputs = self.build(2)
        dead_output = SilentOutput()
        quiet_input = DuplicatingInput()
        # 入力ポートの並びは、出力ポートの並びと合っていない
        all_outputs = [outputs[0], dead_output, outputs[1]]
        all_inputs = [inputs[1], quiet_input, inputs[0]]
        result = discover(all_outputs, all_inputs, clock, first_subscription_id=1)

        pairs = sorted((c.output_index, c.input_index) for c in result.connections)
        self.assertEqual(pairs, [(0, 2), (2, 0)])
        self.assertEqual(result.unresponsive, [1])
        self.assertEqual(result.ambiguous, [])
        # 探索全体で異なる transaction_id
        tids = tids_of(outputs[0].sent + dead_output.sent + outputs[1].sent)
        self.assertEqual(len(tids), len(set(tids)))
        # 応答した出力には 1 回、応答のない出力には 3 回（1 秒ごと）
        self.assertEqual((len(outputs[0].sent), len(outputs[1].sent)), (1, 1))
        self.assertEqual(len(dead_output.sent), 3)
        self.assertAlmostEqual(clock.now(), 3.0, places=2)

        for connection in result.connections:
            clock.add_listener(connection.tick)
            self.assertEqual(connection.hello_info, (2, 1))
            connection.refresh_channels()
            expected = 'DEV0' if connection.output_index == 0 else 'DEV1'
            self.assertEqual(connection.get_device_id(), expected)
            # 探索で使った番号は、まだ再利用しない
            used = tids_of(connection.output.sent[1:])
            self.assertFalse(set(used) & set(tids))

    def test_resends_after_one_second(self):
        clock, devices, outputs, inputs = self.build(1)
        times = []
        original = outputs[0].send
        dropped = []

        def send(data):
            times.append(clock.now())
            if len(dropped) < 2:        # 最初の 2 回は届かない
                dropped.append(data)
                return
            original(data)

        outputs[0].send = send
        result = discover(outputs, inputs, clock)
        self.assertEqual(len(result.connections), 1)
        self.assertEqual(times, [0.0, 1.0, 2.0])
        self.assertEqual(len(set(tids_of(dropped))), 2)

    def test_gives_up_after_three_attempts(self):
        clock = ManualClock()
        output = SilentOutput()
        result = discover([output], [DuplicatingInput()], clock)
        self.assertEqual(result.connections, [])
        self.assertEqual(result.unresponsive, [0])
        self.assertEqual(len(output.sent), 3)

    def test_same_answer_on_two_inputs_is_not_confirmed(self):
        clock, devices, outputs, inputs = self.build(1)
        copy = DuplicatingInput()
        real_connect = devices[0].connect

        def connect(callback):
            def both(data):
                if callback is not None:
                    callback(data)
                if copy.callback is not None:
                    copy.callback(data)
            real_connect(both)

        devices[0].connect = connect
        result = discover(outputs, [inputs[0], copy], clock)
        self.assertEqual(result.connections, [])
        self.assertEqual(result.ambiguous, [(0, [0, 1])])

    def test_two_outputs_answered_on_one_input_are_not_confirmed(self):
        clock, devices, outputs, inputs = self.build(2)
        merged = DuplicatingInput()
        for device in devices:
            device.connect(lambda data: merged.callback and merged.callback(data))
            device.connect = lambda callback: None
        result = discover(outputs, [merged], clock)
        self.assertEqual(result.connections, [])
        self.assertEqual(result.ambiguous, [(0, [0]), (1, [0])])

    def test_next_discovery_does_not_reuse_numbers_waiting_for_reuse(self):
        # 5.4 手順 1「探索中または再利用待ちの番号は、別の探索にも使いません」、箇条 9 の 32
        clock = ManualClock()
        first_output, second_output = SilentOutput(), SilentOutput()
        discover([first_output], [DuplicatingInput()], clock)
        first = set(tids_of(first_output.sent))
        self.assertEqual(len(first), 3)
        # 前の探索が終わった直後（最後の HELLO の期限から 1 秒たっていない）に、次を始める
        discover([second_output], [DuplicatingInput()], clock)
        second = set(tids_of(second_output.sent))
        self.assertEqual(len(second), 3)
        self.assertFalse(first & second)

    def test_late_answer_to_an_earlier_discovery_is_not_taken(self):
        # 5.4 手順 1。前の探索の HELLO への遅れた応答を、次の探索の応答と取りちがえない
        clock = ManualClock()
        old_output = SilentOutput()
        discover([old_output], [DuplicatingInput()], clock)
        old_tid = tids_of(old_output.sent)[0]

        late_input = DuplicatingInput()

        class Trigger(SilentOutput):
            """HELLO を送ったすぐ後に、前の探索への遅れた応答が入力ポートに届く。"""

            def send(self, data):
                SilentOutput.send(self, data)
                late_input.callback(m.build_hello_response(old_tid, 2, 1))

        new_output = Trigger()
        result = discover([new_output], [late_input], clock)
        self.assertNotIn(old_tid, tids_of(new_output.sent))
        self.assertEqual(result.connections, [])
        self.assertEqual(result.unresponsive, [0])

    def test_numbers_can_be_reused_one_second_after_the_discovery(self):
        # 箇条 9 の 32。再利用待ちは 1 秒で終わる（番号を使い切らない）
        clock = ManualClock()
        allocator = TransactionIdAllocator(first=5)
        output = SilentOutput()
        discover([output], [DuplicatingInput()], clock, tid_allocator=allocator)
        self.assertEqual(tids_of(output.sent), [5, 6, 7])
        allocator._next = 5
        again = SilentOutput()
        discover([again], [DuplicatingInput()], clock, attempts=1,
                 tid_allocator=allocator)
        self.assertEqual(tids_of(again.sent), [8])      # まだ再利用待ち
        clock.advance(1.0)
        allocator._next = 5
        later = SilentOutput()
        discover([later], [DuplicatingInput()], clock, attempts=1,
                 tid_allocator=allocator)
        self.assertEqual(tids_of(later.sent), [5])

    def test_failed_send_does_not_leave_numbers_in_use(self):
        # 送信が例外で止まっても、使った番号は再利用待ちになり、入力ポートの受け口を外す
        clock = ManualClock()
        allocator = TransactionIdAllocator()

        class Broken(SilentOutput):
            def send(self, data):
                raise OSError('送れない')

        listener = DuplicatingInput()
        with self.assertRaises(OSError):
            discover([Broken()], [listener], clock, tid_allocator=allocator)
        self.assertIsNone(listener.callback)
        self.assertEqual(allocator._busy, set())
        self.assertEqual(set(allocator._quarantine), {1})

    def test_old_device_is_found_but_not_used(self):
        clock, devices, outputs, inputs = self.build(1, version_minor=1)
        result = discover(outputs, inputs, clock)
        connection = result.connections[0]
        self.assertEqual(connection.hello_info.version_minor, 1)
        with self.assertRaises(UnsupportedVersionError):
            connection.request_capability(0)

    # 5.4.1「機器の追加時は、新しい接続で探索と初期化を行う。ほかの接続は継続する」

    def build_with_one_connected(self):
        """2 台のうち 1 台めだけを先に接続し、出力と通知登録を維持させる。

        実時間の時計と同じように、時計が進んでも既存の接続の tick() は呼ばれない
        （clock.add_listener に入れない）。呼ぶのは discover() の役目。
        """
        clock, devices, outputs, inputs = self.build(2)
        first = discover(outputs[:1], inputs[:1], clock,
                         first_subscription_id=1).connections[0]
        first.refresh_channels()
        first.write('MOTOR', 3, 50)
        events = []
        first.subscribe('BUTTON', 1, events.append)
        return clock, devices, outputs, inputs, first, events

    def test_existing_connections_continue_during_a_discovery(self):
        clock, devices, outputs, inputs, first, events = self.build_with_one_connected()
        dead_output, quiet_input = SilentOutput(), DuplicatingInput()
        sends = []
        original = outputs[0].send

        def send(data):
            sends.append(clock.now())
            original(data)

        outputs[0].send = send

        def hello_count():
            return [m.parse_request(d).command
                    for d in outputs[0].sent].count(Command.HELLO)

        hellos_before = hello_count()
        started = clock.now()
        # 既存の接続のポートも含めて、すべてのポートを渡す。応答のない出力があるので 3 秒かかる
        result = discover([dead_output, outputs[0], outputs[1]],
                          [quiet_input, inputs[1], inputs[0]], clock,
                          existing=[first], first_subscription_id=1)
        self.assertAlmostEqual(clock.now() - started, 3.0, places=2)

        # 結果は新しい接続だけ。番号は、渡した元のリストでの番号
        self.assertEqual([(c.output_index, c.input_index) for c in result.connections],
                         [(2, 1)])
        self.assertEqual(result.unresponsive, [0])
        self.assertEqual(result.ambiguous, [])
        # 既存の接続の出力ポートには HELLO を送らない（2 つめの接続を作らない）
        self.assertEqual(hello_count(), hellos_before)
        # 探索の間も、既存の接続に 1 秒以内の間隔で送り続けている（箇条 9 の 30）
        self.assertGreaterEqual(len(sends), 3)
        gaps = [b - a for a, b in zip([started] + sends, sends + [clock.now()])]
        self.assertLess(max(gaps), 1.0)
        self.assertEqual(devices[0].port_state(3), 'output')
        self.assertEqual(devices[0].subscription_ids(), {(BUTTON, 1): 1})
        self.assertEqual(first.output_ports, frozenset([3]))
        # 既存の接続の入力ポートの受け口は、そのまま（応答も通知も届く）
        before = len(events)
        devices[0].set_value('BUTTON', 1, 1)
        self.assertEqual(len(events), before + 1)
        self.assertEqual(first.read('TEMP', 0).value, 23.5)
        # 新しい接続も使える
        second = result.connections[0]
        second.refresh_channels()
        self.assertEqual(second.get_device_id(), 'DEV1')

    def test_ports_of_existing_connections_are_left_out_even_when_all_are_in_use(self):
        clock, devices, outputs, inputs, first, events = self.build_with_one_connected()
        started = clock.now()
        result = discover(outputs[:1], inputs[:1], clock, existing=[first])
        self.assertEqual(result, ([], [], []))
        self.assertEqual(clock.now(), started)       # 送る先がなければ待たない
        before = len(events)
        devices[0].set_value('BUTTON', 1, 1)
        self.assertEqual(len(events), before + 1)

    def test_discovery_without_existing_waits_as_before(self):
        # existing を渡さない呼び方の動作は、前と同じ（待ちは hello_timeout を 1 回ずつ）
        clock = ManualClock()
        sleeps = []
        original = clock.sleep

        def sleep(seconds):
            sleeps.append(seconds)
            original(seconds)

        clock.sleep = sleep
        discover([SilentOutput()], [DuplicatingInput()], clock)
        self.assertEqual(sleeps, [1.0, 1.0, 1.0])

    def test_two_connections_are_managed_independently(self):
        clock, devices, outputs, inputs = self.build(2)
        result = discover(outputs, inputs, clock, first_subscription_id=1)
        first, second = result.connections
        for connection in result.connections:
            clock.add_listener(connection.tick)
            connection.refresh_channels()
        first.write('MOTOR', 3, 50)
        before = len(second.output.sent)
        clock.advance(5.0)
        # 維持送信は、出力のある接続にだけ送る
        self.assertEqual(devices[0].port_state(3), 'output')
        self.assertEqual(len(second.output.sent), before)
        # 同じ transaction_id の応答でも、入力ポートで接続を区別する
        a = first.request_read(TEMP, 0)
        second._tids._next = a.transaction_id
        b = second.request_read(TEMP, 0)
        self.assertEqual(a.transaction_id, b.transaction_id)
        self.assertTrue(a.done and b.done)


if __name__ == '__main__':
    unittest.main()
