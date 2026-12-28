"""データ型の符号化と復元（規格書 4.3）。"""

import unittest

from slink import codec
from slink.codec import CodecError, from_hex


class IntegerTypes(unittest.TestCase):

    def test_round_trip_at_the_edges(self):
        for type_name in codec.INT_TYPE_NAMES:
            low, high = codec.int_range(type_name)
            for value in {low, low + 1, -1, 0, 1, high - 1, high}:
                if not low <= value <= high:
                    continue
                with self.subTest(type=type_name, value=value):
                    data = codec.encode_int(type_name, value)
                    self.assertEqual(len(data), codec.int_size(type_name))
                    self.assertTrue(all(b < 0x80 for b in data))
                    self.assertEqual(codec.decode_int(type_name, data), value)

    def test_ranges_match_the_specification(self):
        self.assertEqual(codec.int_range('S7'), (-64, 63))
        self.assertEqual(codec.int_range('U14'), (0, 16383))
        self.assertEqual(codec.int_range('U28'), (0, 268435455))
        self.assertEqual(codec.int_range('S28'), (-134217728, 134217727))
        self.assertEqual(codec.int_range('S35'), (-17179869184, 17179869183))
        self.assertEqual(codec.int_range('U42'), (0, 4398046511103))

    def test_out_of_range_is_rejected(self):
        for type_name in codec.INT_TYPE_NAMES:
            low, high = codec.int_range(type_name)
            with self.subTest(type=type_name):
                with self.assertRaises(CodecError):
                    codec.encode_int(type_name, low - 1)
                with self.assertRaises(CodecError):
                    codec.encode_int(type_name, high + 1)

    def test_non_integers_are_rejected(self):
        for value in (1.0, '1', None, True):
            with self.assertRaises(CodecError):
                codec.encode_int('U14', value)

    def test_decode_needs_enough_seven_bit_bytes(self):
        with self.assertRaises(CodecError):
            codec.decode_int('U28', bytes([1, 2, 3]))
        with self.assertRaises(CodecError):
            codec.decode_int('U14', bytes([0x80, 0x00]))

    def test_decode_at_an_offset(self):
        self.assertEqual(codec.decode_int('U14', from_hex('7F 08 27 7F'), 1), 5000)

    def test_unknown_type(self):
        with self.assertRaises(CodecError):
            codec.encode_int('U21', 0)


class StringTypes(unittest.TestCase):

    def test_ascii_accepts_only_printable_characters(self):
        self.assertEqual(codec.encode_ascii(' ~'), b'\x20\x7e')
        for text in ('\x1f', '\x7f', 'あ', '\n'):
            with self.assertRaises(CodecError):
                codec.encode_ascii(text)
        with self.assertRaises(CodecError):
            codec.decode_ascii(b'\x1f')

    def test_text_round_trip(self):
        for text in ('', 'A1', '左端子', 'サーボモーター接続先', '😀'):
            with self.subTest(text=text):
                data = codec.encode_text(text)
                self.assertEqual(len(data), 2 * len(text.encode('utf-8')))
                self.assertTrue(all(b <= 0x0F for b in data))
                self.assertEqual(codec.decode_text(data), text)

    def test_text_rejects_broken_input(self):
        with self.assertRaises(CodecError):
            codec.decode_text(from_hex('01 04 01'))      # 奇数
        with self.assertRaises(CodecError):
            codec.decode_text(from_hex('10 04'))         # 4 bit を超える
        with self.assertRaises(CodecError):
            codec.decode_text(from_hex('06 0E 08 09'))   # UTF-8 の途中で終わる


if __name__ == '__main__':
    unittest.main()
