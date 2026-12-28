"""機能表と、値の型・単位の変換（機能表、規格書 6.2、6.3、5.18）。"""

import unittest
from decimal import Decimal
from fractions import Fraction

from slink import functions
from slink.codec import from_hex, to_hex
from slink.constants import FLAG_NON_NEGATIVE, FLAG_OUTPUT, FLAG_ZERO_OR_MAX
from slink.functions import FUNCTIONS, ValueRangeError, by_name


class Table(unittest.TestCase):

    def test_counts_match_the_function_table(self):
        self.assertEqual(len(FUNCTIONS), 63)
        self.assertEqual(sum(1 for f in FUNCTIONS.values() if f.access == 'read'), 50)
        self.assertEqual(sum(1 for f in FUNCTIONS.values() if f.access == 'write'), 13)

    def test_ids_are_in_the_official_range_and_names_are_unique(self):
        self.assertEqual(len({f.name for f in FUNCTIONS.values()}), 63)
        for definition in FUNCTIONS.values():
            self.assertTrue(0x0100 <= definition.function_id <= 0x3DFF)
            self.assertLessEqual(definition.value_size, 61)
            self.assertFalse(definition.is_unofficial)

    def test_only_quantities_have_units(self):
        for definition in FUNCTIONS.values():
            self.assertEqual(definition.unit is not None, definition.kind == 'quantity')

    def test_payload_notation(self):
        # 規格書 6.3 の例
        cases = {
            'value U28': 4,
            'duration U28 / count U14': 6,
            'x / y / z S28': 12,
            'index U14 / r / g / b U7': 5,
            'latitude / longitude S35': 10,
        }
        for spec, size in cases.items():
            fields = functions.parse_payload_spec(spec)
            self.assertEqual(sum(functions.codec.int_size(t) for _, t in fields), size)
        self.assertEqual(functions.parse_payload_spec('index U14 / r / g / b U7'),
                         [('index', 'U14'), ('r', 'U7'), ('g', 'U7'), ('b', 'U7')])
        with self.assertRaises(ValueError):
            functions.parse_payload_spec('x / y')

    def test_value_sizes(self):
        self.assertEqual(by_name('TEMP').value_size, 4)
        self.assertEqual(by_name('ACCEL').value_size, 12)
        self.assertEqual(by_name('GATE_TIME').value_size, 6)
        self.assertEqual(by_name('GEO_POSITION').value_size, 10)
        self.assertEqual(by_name('RGB').value_size, 5)
        self.assertEqual(by_name('STEPPER').value_size, 6)

    def test_subscribable_functions(self):
        names = sorted(f.name for f in FUNCTIONS.values() if f.subscribable)
        self.assertEqual(names, ['BUTTON', 'DIGITAL_IN', 'DIGITAL_IN_PU',
                                 'MAGNET_NEAR', 'PIR', 'PROXIMITY'])

    def test_lookup(self):
        self.assertIs(functions.get('TEMP'), FUNCTIONS[0x0304])
        self.assertIs(functions.get(0x0304), FUNCTIONS[0x0304])
        self.assertIsNone(functions.get(0x3E00))
        self.assertEqual(functions.function_id_of('SERVO'), 0x1001)


class Conversion(unittest.TestCase):

    def test_examples_from_section_6_2(self):
        self.assertEqual(by_name('ILLUM').to_physical(50000, -2), {'value': 500.0})
        self.assertEqual(by_name('ACCEL').to_physical((10000, -20000, 30000), -4),
                         {'x': 1.0, 'y': -2.0, 'z': 3.0})
        self.assertEqual(by_name('GATE_TIME').to_physical(
            {'duration': 20000, 'count': 5}, -6), {'duration': 0.02, 'count': 5})
        self.assertEqual(by_name('SERVO').from_physical(90, -1), {'angle': 900})
        self.assertEqual(by_name('TEMP').to_physical(2350, -2), {'value': 23.5})

    def test_positive_exponent(self):
        self.assertEqual(by_name('CO2').to_physical(12, 2), {'value': 1200.0})
        self.assertEqual(by_name('LEVEL').from_physical(100, 1), {'value': 10})

    def test_exponent_is_not_applied_to_other_units(self):
        self.assertEqual(by_name('STEPPER').from_physical({'angle': 90, 'speed': 30}, -1),
                         {'angle': 900, 'speed': 30})
        self.assertEqual(by_name('RGB').from_physical((2, 127, 0, 64), 0),
                         {'index': 2, 'r': 127, 'g': 0, 'b': 64})
        self.assertEqual(by_name('RELAY').from_physical(True, 0), {'value': 1})
        with self.assertRaises(ValueError):
            by_name('STEPPER').from_physical({'angle': 90, 'speed': 0.5}, -1)

    def test_from_physical_is_exact_for_decimal_fractions(self):
        level = by_name('LEVEL')
        self.assertEqual(level.from_physical(0.07, -2), {'value': 7})
        self.assertEqual(level.from_physical(33.33, -2), {'value': 3333})
        self.assertEqual(level.from_physical(Decimal('12.345'), -2), {'value': 1234})
        self.assertEqual(level.from_physical(Fraction(1, 3), -2), {'value': 33})

    def test_encode_and_decode_raw(self):
        accel = by_name('ACCEL')
        data = from_hex('52 09 00 00 49 7B 7F 7F 12 7E 05 00')
        self.assertEqual(accel.decode_raw(data), {'x': 1234, 'y': -567, 'z': 98066})
        self.assertEqual(to_hex(accel.encode_raw((1234, -567, 98066))),
                         '52 09 00 00 49 7B 7F 7F 12 7E 05 00')
        geo = by_name('GEO_POSITION')
        raw = geo.from_physical({'latitude': 35.6812362, 'longitude': 139.7671248}, -7)
        self.assertEqual(raw, {'latitude': 356812362, 'longitude': 1397671248})
        self.assertEqual(geo.decode_raw(geo.encode_raw(raw)), raw)
        with self.assertRaises(ValueError):
            accel.decode_raw(data[:11])
        with self.assertRaises(ValueError):
            accel.encode_raw(5)
        with self.assertRaises(ValueError):
            accel.encode_raw({'x': 1, 'y': 2})

    def test_adc_to_millivolts(self):
        self.assertAlmostEqual(functions.adc_to_millivolts(2048, 12, 3300), 1650.4, 1)
        self.assertIsNone(functions.adc_to_millivolts(2048, 0, 3300))
        self.assertIsNone(functions.adc_to_millivolts(2048, 12, 0))

    def test_elapsed_device_time_wraps(self):
        self.assertEqual(functions.elapsed_device_time(2 ** 42 - 1000, 500), 1500)
        self.assertEqual(functions.elapsed_device_time(100, 350), 250)


class WriteChecks(unittest.TestCase):

    def test_range_from_the_description_column(self):
        motor = by_name('MOTOR')
        for value in (-10000, 0, 10000):
            motor.check_write(value, FLAG_OUTPUT, -2)
        for value in (-10001, 10001):
            with self.assertRaises(ValueRangeError):
                motor.check_write(value, FLAG_OUTPUT, -2)
        # 指数が変われば、同じ整数でも範囲の内外が変わる
        motor.check_write(100, FLAG_OUTPUT, 0)
        with self.assertRaises(ValueRangeError):
            motor.check_write(101, FLAG_OUTPUT, 0)
        servo = by_name('SERVO')
        servo.check_write(1800, FLAG_OUTPUT, -1)
        with self.assertRaises(ValueRangeError):
            servo.check_write(1801, FLAG_OUTPUT, -1)

    def test_functions_without_a_stated_range_use_the_type_range(self):
        by_name('VOLT_OUT').check_write(134217727, FLAG_OUTPUT, -3)
        by_name('STEPPER').check_write({'angle': -134217728, 'speed': 0}, FLAG_OUTPUT, -1)
        with self.assertRaises(ValueRangeError):
            by_name('VOLT_OUT').check_write(134217728, FLAG_OUTPUT, -3)

    def test_flag_bit2_zero_or_maximum_only(self):
        level = by_name('LEVEL')
        flags = FLAG_OUTPUT | FLAG_ZERO_OR_MAX
        level.check_write(0, flags, -2)
        level.check_write(10000, flags, -2)
        with self.assertRaises(ValueRangeError):
            level.check_write(9900, flags, -2)

    def test_flag_bit5_non_negative_only(self):
        motor = by_name('MOTOR')
        flags = FLAG_OUTPUT | FLAG_NON_NEGATIVE
        motor.check_write(5000, flags, -2)
        with self.assertRaises(ValueRangeError):
            motor.check_write(-1, flags, -2)
        stepper = by_name('STEPPER')
        with self.assertRaises(ValueRangeError):
            stepper.check_write({'angle': -1, 'speed': 0}, flags, -1)
        # 一方向のオン・オフだけのモーター
        both = flags | FLAG_ZERO_OR_MAX
        motor.check_write(10000, both, -2)
        with self.assertRaises(ValueRangeError):
            motor.check_write(5000, both, -2)

    def test_boolean_is_zero_or_one(self):
        relay = by_name('RELAY')
        relay.check_write(0)
        relay.check_write(1)
        with self.assertRaises(ValueRangeError):
            relay.check_write(2)


if __name__ == '__main__':
    unittest.main()
