"""受信ストリームの組み立て（規格書 4.4、5.14.1）と USB-MIDI Event Packet。"""

import unittest

from slink import framing
from slink.codec import from_hex
from slink.framing import SysExReassembler

HELLO = from_hex('F0 00 40 08 02 00 02 01 00 F7')


class Reassembly(unittest.TestCase):

    def feed(self, text):
        return SysExReassembler().feed(from_hex(text))

    def test_one_byte_at_a_time(self):
        reassembler = SysExReassembler()
        out = []
        for byte in HELLO + HELLO:
            out += reassembler.feed(bytes([byte]))
        self.assertEqual([r.message for r in out], [HELLO, HELLO])

    def test_realtime_anywhere_is_not_counted(self):
        for position in range(len(HELLO) + 1):
            stream = HELLO[:position] + b'\xF8\xFE' + HELLO[position:]
            with self.subTest(position=position):
                out = SysExReassembler().feed(stream)
                self.assertEqual([r.message for r in out], [HELLO])

    def test_foreign_sysex_is_skipped(self):
        # 他社の SysEx、Protocol ID が違う SysEx、S-LiNK の順
        out = self.feed('F0 7E 7F 06 01 F7  F0 00 40 08 03 00 02 01 00 F7'
                        '  F0 00 40 08 02 08 02 05 00 F7')
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0].command, out[0].payload), (0x08, b'\x05\x00'))

    def test_other_midi_messages_are_ignored(self):
        out = self.feed('90 3C 40  F0 00 40 08 02 00 02 01 00 F7  80 3C 00')
        self.assertEqual([r.message for r in out], [HELLO])

    def test_status_before_f7_discards_the_partial_message(self):
        # 途中で Note On が来たら捨てる。その後の F7 は何も生まない
        self.assertEqual(self.feed('F0 00 40 08 02 00 02 01 90 3C 40 00 F7'), [])
        # 途中で新しい F0 が来たら、新しい SysEx の開始
        out = self.feed('F0 00 40 08 02 00 02  F0 00 40 08 02 00 02 01 00 F7')
        self.assertEqual([r.message for r in out], [HELLO])

    def test_length_mismatch_is_reported_as_not_ok(self):
        short = self.feed('F0 00 40 08 02 10 05 02 00 04 06 F7')[0]
        self.assertFalse(short.ok)
        self.assertEqual((short.declared_length, short.actual_length), (5, 4))
        self.assertEqual(short.payload[:2], b'\x02\x00')
        long = self.feed('F0 00 40 08 02 00 02 01 00 00 F7')[0]
        self.assertFalse(long.ok)
        self.assertEqual((long.declared_length, long.actual_length), (2, 3))
        with self.assertRaises(ValueError):
            long.message

    def test_missing_length_field(self):
        out = self.feed('F0 00 40 08 02 00 F7')
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].ok)
        self.assertIsNone(out[0].declared_length)
        # コマンド番号もなければ、何も返さない
        self.assertEqual(self.feed('F0 00 40 08 02 F7'), [])
        self.assertEqual(self.feed('F0 00 40 F7'), [])

    def test_oversized_payload_is_not_accumulated(self):
        declared_too_big = bytes([0xF0, 0x00, 0x40, 0x08, 0x02, 0x20, 67]) \
            + bytes(67) + b'\xF7'
        received = SysExReassembler().feed(declared_too_big)[0]
        self.assertFalse(received.ok)
        self.assertEqual(received.actual_length, 67)
        self.assertLessEqual(len(received.payload), 66)
        runaway = bytes([0xF0, 0x00, 0x40, 0x08, 0x02, 0x20, 5]) + bytes(5000) + b'\xF7'
        received = SysExReassembler().feed(runaway)[0]
        self.assertFalse(received.ok)
        self.assertEqual(len(received.payload), 5)

    def test_maximum_payload_is_accepted(self):
        message = bytes([0xF0, 0x00, 0x40, 0x08, 0x02, 0x20, 66]) + bytes(66) + b'\xF7'
        received = SysExReassembler().feed(message)[0]
        self.assertTrue(received.ok)
        self.assertEqual(len(received.message), 74)

    def test_reset_drops_partial_data(self):
        reassembler = SysExReassembler()
        reassembler.feed(HELLO[:6])
        reassembler.reset()
        self.assertEqual(reassembler.feed(HELLO[6:]), [])


class UsbMidi(unittest.TestCase):

    def test_round_trip_for_every_length(self):
        for payload_length in range(0, 67):
            message = bytes([0xF0, 0x00, 0x40, 0x08, 0x02, 0x20, payload_length]) \
                + bytes(payload_length) + b'\xF7'
            packets = framing.to_usb_midi_packets(message)
            self.assertEqual(len(packets) % 4, 0)
            self.assertEqual(framing.from_usb_midi_packets(packets), message)
            self.assertIn(packets[-4] & 0x0F, (0x5, 0x6, 0x7))

    def test_other_cables_and_realtime_packets(self):
        packets = from_hex('04 F0 00 40 | 14 F0 7E 7F | 0F F8 00 00 | 04 08 02 00'
                           ' | 04 02 01 00 | 05 F7 00 00')
        midi = framing.from_usb_midi_packets(packets)
        self.assertEqual(SysExReassembler().feed(midi)[0].message, HELLO)

    def test_bad_arguments(self):
        with self.assertRaises(ValueError):
            framing.to_usb_midi_packets(b'\x90\x3C\x40')
        with self.assertRaises(ValueError):
            framing.from_usb_midi_packets(b'\x04\xF0\x00')


if __name__ == '__main__':
    unittest.main()
