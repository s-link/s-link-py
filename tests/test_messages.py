"""メッセージの組み立てと解釈（規格書 4.1、箇条 5）。"""

import unittest

from slink import messages as m
from slink.codec import from_hex, to_hex
from slink.constants import Command, ErrorCode
from slink.messages import ChannelDescriptor, Frame, ProtocolError


def descriptor(function_id=0x0304, port=0, flags=0, bits=0, reference_mv=0, exponent=-2):
    return ChannelDescriptor(function_id, port, flags, bits, reference_mv, exponent)


class Frames(unittest.TestCase):

    def test_encode_and_decode(self):
        data = m.encode_frame(Command.HELLO, b'\x01\x00')
        self.assertEqual(to_hex(data), 'F0 00 40 08 02 00 02 01 00 F7')
        self.assertEqual(m.decode_frame(data), Frame(0, b'\x01\x00'))
        self.assertEqual(len(m.encode_frame(0x20, bytes(66))), 74)

    def test_encode_rejects_bad_payloads(self):
        with self.assertRaises(ProtocolError):
            m.encode_frame(0x20, bytes(67))
        with self.assertRaises(ProtocolError):
            m.encode_frame(0x20, b'\x80')
        with self.assertRaises(ProtocolError):
            m.encode_frame(0x80)

    def test_decode_rejects_bad_messages(self):
        for text in ('F0 00 40 08 02 00 03 01 00 F7',     # 長さが合わない
                     'F0 00 40 08 02 00 01 01 00 F7',
                     'F0 00 40 08 02 00 F7',              # 長さフィールドがない
                     'F0 00 40 08 02 00 02 01 00',        # F7 がない
                     '00 40 08 02 00 02 01 00 F7'):
            with self.subTest(text=text), self.assertRaises(ProtocolError):
                m.decode_frame(from_hex(text))
        for text in ('F0 00 40 09 02 00 02 01 00 F7', 'F0 00 40 08 03 00 02 01 00 F7',
                     'F0 7E 7F 06 01 F7'):
            with self.subTest(text=text), self.assertRaises(m.NotSLinkError):
                m.decode_frame(from_hex(text))

    def test_total_lengths_from_table_5_1(self):
        self.assertEqual(len(m.build_hello(1)), 10)
        self.assertEqual(len(m.build_capability(1, 0)), 11)
        self.assertEqual(len(m.build_channel_status(1)), 10)
        self.assertEqual(len(m.build_channel_electrical(1, 0x0102, 2)), 13)
        self.assertEqual(len(m.build_port_name(1, 0)), 11)
        self.assertEqual(len(m.build_keepalive(1)), 10)
        self.assertEqual(len(m.build_read(1, 0x0304, 0)), 13)
        self.assertEqual(len(m.build_input_subscribe(1, 0x0500, 0, 9)), 19)
        self.assertEqual(len(m.build_input_unsubscribe(1, 0x0500, 0, 9)), 19)
        self.assertEqual(len(m.build_write(1, 0x1004, 3, bytes(4))), 17)
        self.assertEqual(len(m.build_port_release(1, 3)), 11)
        self.assertEqual(len(m.build_hello_response(1, 2, 1)), 13)
        self.assertEqual(len(m.build_ack(1, 0x20, 0x1004, 3)), 14)
        self.assertEqual(len(m.build_error(1, 0x10, 0x0304, 0, 1)), 15)
        self.assertEqual(len(m.build_pending(1, 0x10, 0x0304, 0, 500)), 16)
        self.assertEqual(len(m.build_input_subscribe_response(1, 0x0500, 0, 9, 0, 5, 1)), 30)
        self.assertEqual(len(m.build_input_unsubscribe_response(1, 0x0500, 0, 9)), 19)
        self.assertEqual(len(m.build_input_event(9, 1, 0x0500, 0, 5, 1)), 28)
        self.assertEqual(len(m.build_capability_response(1, 7, 0, [descriptor()] * 7)),
                         13 + 8 * 7)


class Requests(unittest.TestCase):

    def test_round_trips(self):
        cases = [
            (m.build_hello(5), Command.HELLO, {'transaction_id': 5}),
            (m.build_capability(6, 7), Command.CAPABILITY,
             {'transaction_id': 6, 'index': 7}),
            (m.build_read(7, 0x0304, 2), Command.READ,
             {'transaction_id': 7, 'function_id': 0x0304, 'port': 2}),
            (m.build_input_subscribe(8, 0x0500, 1, 2 ** 42 - 1), Command.INPUT_SUBSCRIBE,
             {'transaction_id': 8, 'function_id': 0x0500, 'port': 1,
              'subscription_id': 2 ** 42 - 1}),
            (m.build_write(9, 0x100B, 4, from_hex('02 00 7F 00 40')), Command.WRITE,
             {'transaction_id': 9, 'function_id': 0x100B, 'port': 4,
              'value': from_hex('02 00 7F 00 40')}),
            (m.build_port_release(16383, 0x7E), Command.PORT_RELEASE,
             {'transaction_id': 16383, 'port': 0x7E}),
        ]
        for data, command, fields in cases:
            with self.subTest(command=command):
                message = m.parse_request(data)
                self.assertEqual(message, m.Message(command, **fields))

    def test_malformed_requests(self):
        with self.assertRaises(ProtocolError):
            m.parse_request(m.encode_frame(Command.READ, from_hex('01 00 04 06')))
        with self.assertRaises(ProtocolError):
            m.parse_request(m.build_ack(1, 0x20, 0x1004, 3))

    def test_bytes_after_the_defined_fields_are_skipped(self):
        # 定義より長いリクエストは、後ろの byte を読み飛ばす（5.14.2）
        message = m.parse_request(m.encode_frame(Command.HELLO, from_hex('01 00 00')))
        self.assertEqual(message, m.Message(Command.HELLO, transaction_id=1))
        message = m.parse_request(m.encode_frame(Command.READ, from_hex('01 00 04 06 00 55')))
        self.assertEqual((message.function_id, message.port), (0x0304, 0))

    def test_not_a_request(self):
        with self.assertRaises(ProtocolError):
            m.parse_request(m.build_ack(1, 0x20, 0x1004, 3))


class Responses(unittest.TestCase):

    def test_strings(self):
        data = m.build_string_response(Command.MODEL_ID, 3, 'com.tfabworks.tfw-at1')
        self.assertEqual(m.parse_response(data).model_id, 'com.tfabworks.tfw-at1')
        longest = 'x' * 64
        data = m.build_string_response(Command.FIRMWARE_VERSION, 3, longest)
        self.assertEqual(len(data), 74)
        self.assertEqual(m.parse_response(data).firmware_version, longest)
        with self.assertRaises(ProtocolError):
            m.build_string_response(Command.DEVICE_ID, 3, '')
        with self.assertRaises(ProtocolError):      # 空の文字列
            m.parse_response(m.encode_frame(Command.DEVICE_ID, b'\x03\x00'))
        with self.assertRaises(ProtocolError):      # 表示できない文字
            m.parse_response(m.encode_frame(Command.DEVICE_ID, b'\x03\x00\x01'))

    def test_capability(self):
        descriptors = [descriptor(0x0304, 0, 0x08), descriptor(0x1004, 3, 0x11)]
        message = m.parse_response(m.build_capability_response(4, 2, 0, descriptors))
        self.assertEqual((message.total, message.index, message.descriptor_bytes),
                         (2, 0, 8))
        self.assertEqual(message.descriptors, descriptors)
        empty = m.parse_response(m.build_capability_response(4, 0, 0, []))
        self.assertEqual(empty.descriptors, [])

    def test_capability_count_must_fit_total_and_index(self):
        d = descriptor()
        bad = [
            m.build_capability_response(4, 0, 0, [d]),       # total 0 なのに 1 個
            m.build_capability_response(4, 0, 1, []),        # total 0 で index 1
            m.build_capability_response(4, 3, 0, []),        # 1 個も返さない
            m.build_capability_response(4, 3, 2, [d, d]),    # 残りより多い
            m.build_capability_response(4, 3, 3, [d]),       # index が total 以上
            m.encode_frame(Command.CAPABILITY, from_hex('04 00 01 00 08 04 06 00')),
            m.encode_frame(Command.CAPABILITY, from_hex('04 00 01 00 00')),
        ]
        for data in bad:
            with self.subTest(data=to_hex(data)), self.assertRaises(ProtocolError):
                m.parse_response(data)

    def test_capability_with_another_descriptor_size_is_not_interpreted(self):
        data = m.encode_frame(Command.CAPABILITY, from_hex('04 00 01 00 0A') + bytes(10))
        message = m.parse_response(data)
        self.assertEqual(message.descriptor_bytes, 10)
        self.assertIsNone(message.descriptors)
        self.assertEqual(len(message.raw_descriptors), 1)

    def test_descriptor_flags(self):
        self.assertEqual(descriptor(flags=0x08).placement, 'internal')
        self.assertEqual(descriptor(flags=0x10).placement, 'external')
        self.assertEqual(descriptor(flags=0x00).placement, 'unknown')
        self.assertEqual(descriptor(flags=0x18).placement, 'reserved')
        d = descriptor(flags=0x25)
        self.assertTrue(d.is_output and d.zero_or_max_only and d.non_negative_only)

    def test_channel_status(self):
        # 5.9 の例。本体は利用可、外付けは未接続 → 0x09。プローブを挿すと 0x07
        self.assertEqual(m.pack_channel_status([1, 2]), b'\x09')
        self.assertEqual(m.pack_channel_status([3, 1]), b'\x07')
        statuses = [1, 2, 3, 0, 1, 1, 2]
        data = m.build_channel_status_response(5, 16383, statuses)
        self.assertEqual(len(data), 13 + 3)
        message = m.parse_response(data)
        self.assertEqual(message.capability_revision, 16383)
        self.assertEqual(message.total, 7)
        self.assertEqual(message.statuses, statuses)
        self.assertEqual(m.parse_response(
            m.build_channel_status_response(5, 0, [])).statuses, [])
        with self.assertRaises(ProtocolError):     # total 4 なのに 1 byte
            m.parse_response(m.encode_frame(Command.CHANNEL_STATUS,
                                            from_hex('05 00 00 00 04 15')))

    def test_channel_electrical(self):
        everything = {'input_min_mv': -300, 'input_max_mv': 3600, 'output_min_mv': 0,
                      'output_max_mv': 3300, 'source_max_ma': 4, 'sink_max_ma': 8,
                      'pull_mv': 3300, 'pull_ohm': 10000}
        data = m.build_channel_electrical_response(1, 0x0102, 2, everything)
        self.assertEqual(len(data), 14 + 30)
        message = m.parse_response(data)
        self.assertEqual(message.field_mask, 0x1F)
        self.assertEqual(message.electrical, everything)
        # 5.10.1 の例
        mask, body = m.encode_electrical({'source_max_ma': 4, 'sink_max_ma': 8})
        self.assertEqual(mask, 0x0C)
        self.assertEqual(to_hex(body), '04 00 00 00 08 00 00 00')
        self.assertEqual(m.encode_electrical({'input_min_mv': 0, 'input_max_mv': 5000})[0],
                         0x01)
        nothing = m.parse_response(m.build_channel_electrical_response(1, 0x0102, 2, {}))
        self.assertEqual((nothing.field_mask, nothing.electrical), (0, {}))
        with self.assertRaises(ProtocolError):
            m.encode_electrical({'pull_mv': 0})
        with self.assertRaises(ProtocolError):    # field_mask の項目が入っていない
            m.parse_response(m.encode_frame(
                Command.CHANNEL_ELECTRICAL, from_hex('01 00 02 02 02 10 44 13')))

    def test_channel_electrical_reserved_bits_are_skipped(self):
        data = m.encode_frame(Command.CHANNEL_ELECTRICAL,
                              from_hex('01 00 02 02 02 30 44 13 78 2B 0E 00 11 22'))
        self.assertEqual(m.parse_response(data).electrical,
                         {'pull_mv': 2500, 'pull_ohm': 235000})

    def test_pull_resistance(self):
        self.assertEqual(m.pull_resistance_ohm(3300, 10000, 1650), 10000)
        self.assertIsNone(m.pull_resistance_ohm(3300, 10000, 3300))
        self.assertIsNone(m.pull_resistance_ohm(3300, 10000, 0))
        self.assertIsNone(m.pull_resistance_ohm(0, 10000, 100))
        self.assertIsNone(m.pull_resistance_ohm(3300, 0, 100))

    def test_port_name(self):
        message = m.parse_response(m.build_port_name_response(2, 4, 'サーボモーター接続先'))
        self.assertEqual((message.port, message.name), (4, 'サーボモーター接続先'))
        self.assertEqual(len(m.build_port_name_response(2, 4, 'サーボモーター接続先')), 11 + 60)
        self.assertEqual(m.parse_response(m.build_port_name_response(2, 4, '')).name, '')
        with self.assertRaises(ProtocolError):
            m.build_port_name_response(2, 4, 'あ' * 11)
        with self.assertRaises(ProtocolError):     # 奇数の長さ
            m.parse_response(m.encode_frame(Command.PORT_NAME, from_hex('02 00 04 01')))

    def test_ack_error_pending(self):
        ack = m.parse_response(m.build_ack(10, Command.WRITE, 0x1004, 3))
        self.assertEqual(ack.fields, {'transaction_id': 10, 'request_command': 0x20,
                                      'function_id': 0x1004, 'port': 3})
        error = m.parse_response(m.build_error(10, Command.READ, 0x0304, 0,
                                               ErrorCode.NOT_PRESENT))
        self.assertEqual(error.error_code, ErrorCode.NOT_PRESENT)
        pending = m.parse_response(m.build_pending(10, Command.READ, 0x0304, 0, 16383))
        self.assertEqual(pending.wait, 16383)

    def test_subscription_messages(self):
        response = m.parse_response(m.build_input_subscribe_response(
            1, 0x0500, 2, 123456789012, 0, 2 ** 42 - 1, 1))
        self.assertEqual(response.fields, {
            'transaction_id': 1, 'function_id': 0x0500, 'port': 2,
            'subscription_id': 123456789012, 'event_number': 0,
            'device_time': 2 ** 42 - 1, 'value': 1})
        event = m.parse_response(m.build_input_event(
            123456789012, 268435455, 0x0500, 2, 1500, 0))
        self.assertEqual(event.fields, {
            'subscription_id': 123456789012, 'event_number': 268435455,
            'function_id': 0x0500, 'port': 2, 'device_time': 1500, 'value': 0})

    def test_unknown_trailing_fields_are_skipped(self):
        hello = m.encode_frame(Command.HELLO, from_hex('01 00 03 01 00 55 66'))
        self.assertEqual(m.parse_response(hello).version_minor, 3)
        ack = m.encode_frame(Command.ACK, from_hex('0A 00 20 04 20 03 01 02 03'))
        self.assertEqual(m.parse_response(ack).port, 3)

    def test_short_or_unexpected_responses_are_rejected(self):
        bad = [
            m.encode_frame(Command.HELLO, from_hex('01 00 02 01')),
            m.encode_frame(Command.ERROR, from_hex('01 00 10 04 06 00')),
            m.encode_frame(Command.INPUT_EVENT, bytes(19)),
            m.encode_frame(Command.KEEPALIVE, b'\x01'),
            m.encode_frame(Command.WRITE, from_hex('01 00 04 20 03')),
            m.encode_frame(0x30, b'\x01\x00'),
        ]
        for data in bad:
            with self.subTest(data=to_hex(data)), self.assertRaises(ProtocolError):
                m.parse_response(data)

    def test_error_fields_from_partial_requests(self):
        # 5.14 の例。port が欠けた READ、function_id も 1 byte しかない READ
        self.assertEqual(m.error_fields_from_request(
            Command.READ, from_hex('01 00 04 06')), (0x0304, 0x7F))
        self.assertEqual(m.error_fields_from_request(
            Command.READ, from_hex('01 00 04')), (0x3FFF, 0x7F))
        self.assertEqual(m.error_fields_from_request(
            Command.PORT_RELEASE, from_hex('01 00 03')), (0x3FFF, 3))
        self.assertEqual(m.error_fields_from_request(
            Command.HELLO, from_hex('01 00')), (0x3FFF, 0x7F))


if __name__ == '__main__':
    unittest.main()
