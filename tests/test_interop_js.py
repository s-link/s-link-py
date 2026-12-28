"""s-link-py のホスト（Connection）を、s-link-js のシミュレーターにつないで動かす。

s-link-py の模擬デバイスは、s-link-py と同じ規格の読み方で作ってある。
別々に作られた s-link-js のシミュレーターを相手にして、読みちがいを見つける。
Node.js か s-link-js が無ければ、飛ばす。
"""

import unittest

from slink import (ChannelStatus, Connection, DeviceError, RequestTimeout,
                   ValueRangeError)
from slink.constants import Command

from . import interop_support as js

CHANNELS = [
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
]


class JsRig:
    """s-link-js のシミュレーター・いっしょに進む時計・Connection の一式。"""

    def __init__(self, test, connect=True, **config):
        config.setdefault('channels', CHANNELS)
        config.setdefault('deviceId', 'A1')
        self.sim = js.JsSimulator(config)
        test.addCleanup(self.sim.close)
        self.clock = js.BridgeClock(self.sim)
        self.output = js.BridgeOutput(self.sim)
        self.connection = Connection(self.output, js.BridgeInput(self.clock),
                                     self.clock, first_subscription_id=1000)
        self.clock.add_listener(self.connection.tick)
        if connect:
            self.connection.initialize()

    def sent_commands(self, start=0):
        return [data[5] for data in self.output.sent[start:]]


@unittest.skipIf(js.unavailable_reason(), js.unavailable_reason())
class JsSimulatorTest(unittest.TestCase):

    # ------------------------------------------------------------ 接続と一覧

    def test_initialize_reads_device_information_and_channels(self):
        rig = JsRig(self, modelId='org.example.board', firmwareVersion='1.2.3')
        c = rig.connection
        self.assertEqual(c.hello_info.version_minor, 2)
        self.assertEqual(c.hello_info.function_table_revision, 1)
        self.assertEqual((c.model_id, c.device_id, c.firmware_version),
                         ('org.example.board', 'A1', '1.2.3'))
        self.assertEqual(
            [(ch.name, ch.port, ch.exponent, ch.bits, ch.reference_mv) for ch in c.channels],
            [('TEMP', 0, -2, 0, 0), ('ACCEL', 1, -4, 0, 0), ('ANALOG_IN', 2, 0, 12, 3300),
             ('TEMP', 2, -2, 0, 0), ('MOTOR', 3, -2, 0, 0), ('BUTTON', 4, 0, 0, 0),
             ('SERVO', 5, -1, 0, 0)])
        self.assertEqual(c.channel('TEMP', 2).status, ChannelStatus.NOT_CONNECTED)
        self.assertEqual(c.channel('TEMP', 0).status, ChannelStatus.AVAILABLE)
        self.assertTrue(c.channel('MOTOR', 3).is_output)
        self.assertFalse(c.channel('BUTTON', 4).is_output)

    def test_missing_optional_information_is_none(self):
        rig = JsRig(self, modelId=None, firmwareVersion=None)
        self.assertIsNone(rig.connection.model_id)
        self.assertIsNone(rig.connection.firmware_version)
        self.assertEqual(rig.connection.device_id, 'A1')

    def test_channel_list_split_over_several_responses(self):
        rig = JsRig(self, perResponse=2)
        self.assertEqual(len(rig.connection.channels), 7)
        self.assertGreaterEqual(len(rig.sim.call('requests', 'CAPABILITY')), 4)

    def test_device_without_channel_status(self):
        rig = JsRig(self, supportsStatus=False)
        self.assertEqual(len(rig.connection.channels), 7)
        self.assertIsNone(rig.connection.capability_revision)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)

    def test_responses_in_small_pieces_with_real_time_bytes(self):
        rig = JsRig(self, chunkSize=3, realtimeNoise=True)
        self.assertEqual(len(rig.connection.channels), 7)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)

    def test_slow_device(self):
        rig = JsRig(self, latencyMs=80)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)

    def test_channel_added_while_connected(self):
        rig = JsRig(self)
        rig.sim.call('addChannel', {'function': 'HUMID', 'port': 6, 'value': 40})
        rig.connection.poll_channel_status()
        self.assertEqual(len(rig.connection.channels), 8)
        self.assertEqual(rig.connection.read('HUMID', 6).value, 40)

    def test_port_name(self):
        rig = JsRig(self, portNames={'3': 'M1'})
        self.assertEqual(rig.connection.port_name(3), 'M1')

    def test_port_name_not_supported(self):
        rig = JsRig(self, portNames=None)
        self.assertIsNone(rig.connection.port_name(3))

    # ------------------------------------------------------------ 読み取り

    def test_read_values(self):
        rig = JsRig(self)
        c = rig.connection
        reading = c.read('TEMP', 0)
        self.assertEqual((reading.value, reading.unit), (23.5, 'degC'))
        self.assertEqual(c.read('ACCEL', 1).values, {'x': 0.1234, 'y': -0.0567, 'z': 9.8066})
        analog = c.read('ANALOG_IN', 2)
        self.assertEqual(analog.value, 2048)
        self.assertAlmostEqual(analog.millivolts, 3300 * 2048 / 4095, delta=1)

    def test_read_follows_value_changes(self):
        rig = JsRig(self)
        rig.sim.call('setValue', 'TEMP', 0, -12.34)
        self.assertEqual(rig.connection.read('TEMP', 0).value, -12.34)

    def test_read_errors(self):
        rig = JsRig(self)
        with self.assertRaises(DeviceError) as caught:
            rig.connection.read('TEMP', 2)
        self.assertEqual(caught.exception.name, 'NOT_PRESENT')
        rig.sim.call('setFault', 'TEMP', 0, 'MEASURE_FAILED')
        with self.assertRaises(DeviceError) as caught:
            rig.connection.read('TEMP', 0)
        self.assertEqual(caught.exception.name, 'MEASURE_FAILED')

    def test_read_that_takes_longer_than_the_first_deadline(self):
        rig = JsRig(self)
        rig.sim.call('setDelay', 'TEMP', 0, 1500)
        start = rig.clock.now()
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)
        self.assertAlmostEqual(rig.clock.now() - start, 1.5, delta=0.01)
        # 待つ間も送信が 1 秒を超えて空かないように、KEEPALIVE を送っている（5.15）
        self.assertGreaterEqual(len(rig.sim.call('requests', 'KEEPALIVE')), 2)

    def test_lost_response_times_out_and_next_request_works(self):
        rig = JsRig(self)
        rig.sim.call('dropResponses', 1)
        with self.assertRaises(RequestTimeout):
            rig.connection.read('TEMP', 0)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)

    # ------------------------------------------------------------ 出力

    def test_write_keepalive_and_release(self):
        rig = JsRig(self)
        rig.connection.write('MOTOR', 3, 50)
        self.assertEqual(rig.sim.call('getValue', 'MOTOR', 3), 50)
        self.assertEqual(rig.sim.call('portState', 3), 'output')
        rig.clock.advance(5.0)
        self.assertEqual(rig.sim.call('portState', 3), 'output')
        self.assertGreaterEqual(len(rig.sim.call('requests', 'KEEPALIVE')), 5)
        rig.connection.release(3)
        self.assertEqual(rig.sim.call('portState', 3), 'released')

    def test_write_scales_by_the_channel_exponent(self):
        rig = JsRig(self)
        rig.connection.write('SERVO', 5, 90)
        self.assertEqual(rig.sim.call('getValue', 'SERVO', 5), 90)
        rig.connection.write('MOTOR', 3, -12.5)
        self.assertEqual(rig.sim.call('getValue', 'MOTOR', 3), -12.5)

    def test_device_releases_outputs_when_the_host_stops_sending(self):
        rig = JsRig(self)
        rig.connection.write('MOTOR', 3, 50)
        rig.clock.paused_listeners = True      # ホストが止まった（tick が呼ばれない）
        rig.clock.advance(2.2)
        self.assertEqual(rig.sim.call('portState', 3), 'released')

    def test_out_of_range_write(self):
        rig = JsRig(self)
        with self.assertRaises(ValueRangeError):
            rig.connection.write('MOTOR', 3, 150)
        with self.assertRaises(DeviceError) as caught:
            rig.connection.write('MOTOR', 3, 150, validate=False)
        self.assertEqual(caught.exception.name, 'BAD_REQUEST')
        self.assertEqual(rig.sim.call('portState', 3), 'released')

    def test_non_negative_only_channel(self):
        channels = [{'function': 'MOTOR', 'port': 3, 'exponent': -2, 'nonNegativeOnly': True}]
        rig = JsRig(self, channels=channels)
        with self.assertRaises(ValueRangeError):
            rig.connection.write('MOTOR', 3, -10)
        rig.connection.write('MOTOR', 3, 10)
        self.assertEqual(rig.sim.call('getValue', 'MOTOR', 3), 10)

    # ------------------------------------------------------------ 通知

    def test_subscribe_events_and_unsubscribe(self):
        rig = JsRig(self)
        events = []
        subscription = rig.connection.subscribe('BUTTON', 4, events.append)
        self.assertEqual(rig.sim.get('subscriptionCount'), 1)
        rig.clock.advance(0.1)
        rig.sim.call('setValue', 'BUTTON', 4, 1)
        rig.clock.advance(0.25)
        rig.sim.call('setValue', 'BUTTON', 4, 0)
        rig.clock.advance(0.01)
        changes = [e for e in events if e.event_number > 0]
        self.assertEqual([(e.value, e.event_number, e.gap) for e in changes],
                         [(1, 1, False), (0, 2, False)])
        self.assertEqual(changes[1].device_time - changes[0].device_time, 250000)
        self.assertEqual(changes[1].elapsed_us, 250000)
        rig.connection.unsubscribe(subscription)
        self.assertEqual(rig.sim.get('subscriptionCount'), 0)

    def test_lost_event_is_detected_and_subscription_renewed(self):
        rig = JsRig(self)
        events = []
        subscription = rig.connection.subscribe('BUTTON', 4, events.append)
        first_id = subscription.subscription_id
        rig.sim.call('dropEvents', 1)
        rig.sim.call('setValue', 'BUTTON', 4, 1)      # 届かない
        rig.clock.advance(0.01)
        rig.sim.call('setValue', 'BUTTON', 4, 0)      # 番号 2 が届き、欠落に気付く
        rig.clock.advance(0.2)
        self.assertTrue(any(e.gap for e in events))
        self.assertTrue(events[-1].resync)
        self.assertEqual(events[-1].value, 0)
        self.assertNotEqual(subscription.subscription_id, first_id)
        self.assertTrue(subscription.active)
        self.assertEqual(rig.sim.get('subscriptionCount'), 1)
        # 登録し直したあとも、通知が届く
        rig.sim.call('setValue', 'BUTTON', 4, 1)
        rig.clock.advance(0.01)
        self.assertEqual((events[-1].value, events[-1].event_number), (1, 1))

    def test_subscription_is_kept_alive(self):
        rig = JsRig(self)
        events = []
        rig.connection.subscribe('BUTTON', 4, events.append)
        rig.clock.advance(5.0)
        self.assertEqual(rig.sim.get('subscriptionCount'), 1)
        rig.sim.call('setValue', 'BUTTON', 4, 1)
        rig.clock.advance(0.01)
        self.assertEqual(events[-1].value, 1)

    # ------------------------------------------------------------ 再起動

    def test_device_reset_is_reported_and_recovered(self):
        rig = JsRig(self)
        events = []
        subscription = rig.connection.subscribe('BUTTON', 4, events.append)
        rig.connection.write('MOTOR', 3, 50)
        rig.sim.call('reset')
        with self.assertRaises(DeviceError) as caught:
            rig.connection.read('TEMP', 0)
        self.assertEqual(caught.exception.name, 'DEVICE_RESET')
        self.assertTrue(rig.connection.reset_detected)
        rig.connection.recover()
        self.assertFalse(rig.connection.reset_detected)
        self.assertEqual(rig.connection.read('TEMP', 0).value, 23.5)
        # 通知は登録し直す。出力は自動では再開しない
        self.assertEqual(rig.sim.get('subscriptionCount'), 1)
        self.assertTrue(subscription.active)
        self.assertEqual(rig.sim.call('portState', 3), 'released')
        rig.sim.call('setValue', 'BUTTON', 4, 1)
        rig.clock.advance(0.01)
        self.assertEqual(events[-1].value, 1)

    def test_no_malformed_requests_are_sent(self):
        """ひととおり使っても、シミュレーターが BAD_REQUEST を返さない。"""
        rig = JsRig(self, portNames={'3': 'M1'})
        c = rig.connection
        c.read('TEMP', 0)
        c.write('MOTOR', 3, 10)
        subscription = c.subscribe('BUTTON', 4)
        c.port_name(3)
        c.poll_channel_status()
        rig.clock.advance(1.2)
        c.unsubscribe(subscription)
        c.release_outputs()
        self.assertEqual(c.stats['discarded'], 0)
        self.assertEqual(c.stats['timeouts'], 0)
        self.assertIn(Command.KEEPALIVE, rig.sent_commands())


if __name__ == '__main__':
    unittest.main()
