"""test-vectors.json の全件の照合。"""

import unittest

from slink import codec, framing, functions
from slink import messages as m
from slink.codec import from_hex, to_hex
from slink.constants import Command, ErrorCode
from slink.transport import ManualClock

from .support import Rig, load_vectors, make_vector_device

VECTORS = load_vectors()


def encode_typed(type_name, value):
    if type_name == 'TEXT':
        return codec.encode_text(value)
    if type_name == 'ASCII':
        return codec.encode_ascii(value)
    return codec.encode_int(type_name, value)


def decode_typed(type_name, data):
    if type_name == 'TEXT':
        return codec.decode_text(data)
    if type_name == 'ASCII':
        return codec.decode_ascii(data)
    if len(data) != codec.int_size(type_name):
        raise AssertionError('長さが違う')
    return codec.decode_int(type_name, data)


def expected_fields(fields):
    """test-vectors.json の fields を、Message.fields と比べられる形にする。"""
    out = {}
    for key, value in fields.items():
        if key == 'function':
            # 名前は function_id と合っていることだけを確かめる
            assert functions.by_name(value).function_id == fields['function_id']
        elif key == 'request_command':
            out[key] = Command[value]
        elif key == 'error':
            out['error_code'] = ErrorCode[value]
        else:
            out[key] = value
    return out


def actual_fields(message):
    """Message.fields を、test-vectors.json の fields と同じ形にする。"""
    out = dict(message.fields)
    if 'electrical' in out:
        out.update(out.pop('electrical'))
    if 'descriptors' in out:
        out.pop('raw_descriptors')
        out['descriptors'] = len(out['descriptors'])
    if 'value' in out and isinstance(out['value'], bytes):
        definition = functions.FUNCTIONS[out['function_id']]
        out['value'] = definition.decode_raw(out['value'])
        if len(message.fields['value']) != definition.value_size:
            raise AssertionError('値の長さが機能表と違う')
    return out


def build_request(command, fields):
    """fields から、ホストが送るリクエストを組み立てる。"""
    tid = fields['transaction_id']
    fid = fields.get('function_id')
    port = fields.get('port')
    if command in (Command.HELLO, Command.MODEL_ID, Command.DEVICE_ID,
                   Command.FIRMWARE_VERSION, Command.CHANNEL_STATUS,
                   Command.KEEPALIVE):
        return m.build_request(command, tid)
    if command == Command.CAPABILITY:
        return m.build_capability(tid, fields['index'])
    if command == Command.CHANNEL_ELECTRICAL:
        return m.build_channel_electrical(tid, fid, port)
    if command == Command.PORT_NAME:
        return m.build_port_name(tid, port)
    if command == Command.PORT_RELEASE:
        return m.build_port_release(tid, port)
    if command == Command.READ:
        return m.build_read(tid, fid, port)
    if command == Command.WRITE:
        value = functions.FUNCTIONS[fid].encode_raw(fields['value'])
        return m.build_write(tid, fid, port, value)
    raise AssertionError('試験が知らないコマンド: %r' % (command,))


class EncodingVectors(unittest.TestCase):

    def test_every_encoding_vector(self):
        self.assertEqual(len(VECTORS['encoding']), 26)
        for vector in VECTORS['encoding']:
            with self.subTest(type=vector['type'], value=vector['value']):
                data = from_hex(vector['bytes'])
                self.assertEqual(to_hex(encode_typed(vector['type'], vector['value'])),
                                 vector['bytes'])
                self.assertEqual(decode_typed(vector['type'], data), vector['value'])


class SpecExampleVectors(unittest.TestCase):

    def test_every_spec_example(self):
        self.assertEqual(len(VECTORS['spec_examples']), 6)
        for vector in VECTORS['spec_examples']:
            with self.subTest(name=vector['name']):
                data = from_hex(vector['bytes'])
                command_name, direction = vector['name'].rsplit(' ', 1)
                command = Command[command_name]
                fields = vector['fields']
                if direction == 'request':
                    message = m.parse_request(data)
                    self.assertEqual(to_hex(build_request(command, fields)),
                                     vector['bytes'])
                else:
                    message = m.parse_response(data)
                    self.assertEqual(to_hex(self.build_response(command, fields)),
                                     vector['bytes'])
                self.assertEqual(message.command, command)
                self.assertEqual(actual_fields(message), expected_fields(fields))

    @staticmethod
    def build_response(command, fields):
        tid = fields['transaction_id']
        if command == Command.HELLO:
            return m.build_hello_response(tid, fields['version_minor'],
                                          fields['function_table_revision'])
        if command == Command.DEVICE_ID:
            return m.build_string_response(command, tid, fields['device_id'])
        if command == Command.CHANNEL_ELECTRICAL:
            electrical = {k: v for k, v in fields.items()
                          if k in ('pull_mv', 'pull_ohm')}
            return m.build_channel_electrical_response(
                tid, fields['function_id'], fields['port'], electrical)
        raise AssertionError('試験が知らないコマンド')


class ReceivingVectors(unittest.TestCase):

    def test_every_receiving_vector(self):
        self.assertEqual(len(VECTORS['receiving']), 1)
        for vector in VECTORS['receiving']:
            with self.subTest(name=vector['name']):
                stream = from_hex(vector['stream'])
                received = framing.SysExReassembler().feed(stream)
                self.assertEqual(len(received), 1)
                self.assertTrue(received[0].ok)
                self.assertEqual(to_hex(received[0].message), vector['message'])
                self.assertEqual(to_hex(framing.strip_realtime(stream)),
                                 vector['message'])


class UsbMidiPacketVectors(unittest.TestCase):

    def test_every_usb_midi_vector(self):
        self.assertEqual(len(VECTORS['usb_midi_packets']), 3)
        for vector in VECTORS['usb_midi_packets']:
            with self.subTest(name=vector['name']):
                message = from_hex(vector['message'])
                packets = from_hex(vector['packets'])
                self.assertEqual(len(message), vector['midi_bytes'])
                self.assertEqual(framing.to_usb_midi_packets(message), packets)
                self.assertEqual(framing.from_usb_midi_packets(packets), message)


class SessionVectors(unittest.TestCase):

    def setUp(self):
        self.session = VECTORS['session']
        self.exchanges = self.session['exchanges']
        self.assertEqual(len(self.exchanges), 19)

    def test_descriptors(self):
        """チャンネルディスクリプターのバイト列と欄が合う。"""
        for entry in self.session['device']['channels']:
            with self.subTest(function=entry['function'], port=entry['port']):
                descriptor = m.ChannelDescriptor(
                    entry['function_id'], entry['port'], entry['flags'],
                    entry['bits'], entry['reference_mv'], entry['exponent'])
                self.assertEqual(to_hex(descriptor.encode()), entry['descriptor'])
                self.assertEqual(
                    m.ChannelDescriptor.decode(from_hex(entry['descriptor'])),
                    descriptor)
                self.assertEqual(functions.by_name(entry['function']).function_id,
                                 entry['function_id'])

    def test_messages_build_and_parse(self):
        """各ステップのリクエストを組み立てられ、リクエストと応答を解釈できる。"""
        for exchange in self.exchanges:
            with self.subTest(step=exchange['step'], name=exchange['name']):
                request, response = exchange['request'], exchange['response']
                request_bytes = from_hex(request['bytes'])
                command = Command[request['command']]
                if request.get('malformed'):
                    # payload_length が実際と合わない。枠の検査で不正になる
                    received = framing.SysExReassembler().feed(request_bytes)
                    self.assertEqual([r.ok for r in received], [False])
                elif 'extra_bytes' in request['fields']:
                    # 定義より長い READ。後ろの byte を読み飛ばして解釈する
                    fields = request['fields']
                    parsed = m.parse_request(request_bytes)
                    self.assertEqual(
                        (parsed.transaction_id, parsed.function_id, parsed.port),
                        (fields['transaction_id'], fields['function_id'], fields['port']))
                    built = m.build_request(
                        command, fields['transaction_id'],
                        codec.encode_int('U14', fields['function_id'])
                        + bytes([fields['port']]) + bytes(fields['extra_bytes']))
                    self.assertEqual(to_hex(built), request['bytes'])
                elif exchange['step'] == 16:
                    # port の欄を欠いた、わざと不正な READ。解釈は失敗する
                    with self.assertRaises(m.ProtocolError):
                        m.parse_request(request_bytes)
                    built = m.build_request(
                        command, request['fields']['transaction_id'],
                        codec.encode_int('U14', request['fields']['function_id']))
                    self.assertEqual(to_hex(built), request['bytes'])
                else:
                    self.assertEqual(to_hex(build_request(command, request['fields'])),
                                     request['bytes'])
                    parsed = m.parse_request(request_bytes)
                    self.assertEqual(parsed.command, command)
                    self.assertEqual(actual_fields(parsed),
                                     expected_fields(request['fields']))
                parsed = m.parse_response(from_hex(response['bytes']))
                self.assertEqual(parsed.command, Command[response['command']])
                self.assertEqual(actual_fields(parsed),
                                 expected_fields(response['fields']))

    def test_simulator_answers_like_the_example_device(self):
        """模擬デバイスに順にリクエストを送ると、応答がバイト列まで一致する。"""
        device = make_vector_device(ManualClock(), VECTORS)
        for exchange in self.exchanges:
            with self.subTest(step=exchange['step'], name=exchange['name']):
                before = len(device.sent)
                device.receive(from_hex(exchange['request']['bytes']))
                answers = [to_hex(data) for data in device.sent[before:]]
                self.assertEqual(answers, [exchange['response']['bytes']])
        # step 12 は拒否されたので、出力は変わらない。step 14 で解放された
        self.assertEqual(device.port_state(3), 'released')

    def test_step_12_leaves_the_output_unchanged(self):
        device = make_vector_device(ManualClock(), VECTORS)
        for exchange in self.exchanges[:12]:
            device.receive(from_hex(exchange['request']['bytes']))
        self.assertEqual(device.port_state(3), 'output')
        self.assertEqual(device.output_value(3), (4100, {'value': -5000}))

    def test_host_and_simulator_end_to_end(self):
        """Connection から同じ操作をすると、送受信の全バイト列が一致する。"""
        rig = Rig(device=make_vector_device(ManualClock(), VECTORS), connect=False)
        connection = rig.connection
        # 長さが不正なメッセージ（step 19）は、Connection からは送れないので除く
        exchanges = [e for e in self.exchanges if not e['request'].get('malformed')]
        for exchange in exchanges:
            request = exchange['request']
            fields = request['fields']
            command = Command[request['command']]
            fid, port = fields.get('function_id'), fields.get('port')
            if exchange['step'] == 16:
                handle = connection.send_request(
                    command, codec.encode_int('U14', fid))
            elif 'extra_bytes' in fields:
                handle = connection.send_request(
                    command, codec.encode_int('U14', fid) + bytes([port])
                    + bytes(fields['extra_bytes']))
            elif command == Command.CAPABILITY:
                handle = connection.request_capability(fields['index'])
            elif command == Command.READ:
                handle = connection.request_read(fid, port)
            elif command == Command.WRITE:
                value = functions.FUNCTIONS[fid].encode_raw(fields['value'])
                handle = connection.request_write(fid, port, value)
            elif command == Command.PORT_RELEASE:
                handle = connection.request_port_release(port)
            elif command == Command.PORT_NAME:
                handle = connection.request_port_name(port)
            else:
                handle = connection.send_request(command)
            self.assertTrue(handle.done, exchange['name'])
            self.assertEqual(handle.transaction_id, fields['transaction_id'])
            expects_error = exchange['response']['command'] == 'ERROR'
            self.assertEqual(handle.error is not None, expects_error, exchange['name'])
            if expects_error:
                self.assertEqual(handle.error.name,
                                 exchange['response']['fields']['error'])
        self.assertEqual([to_hex(d) for d in rig.output.sent],
                         [e['request']['bytes'] for e in exchanges])
        self.assertEqual([to_hex(d) for d in rig.device.sent],
                         [e['response']['bytes'] for e in exchanges])
        self.assertEqual(connection.stats['discarded'], 0)

    def test_high_level_values_match_the_notes(self):
        """note_ja に書かれた物理量（23.50 ℃ など）が、変換後の値と合う。"""
        rig = Rig(device=make_vector_device(ManualClock(), VECTORS))
        connection = rig.connection
        self.assertEqual(connection.read('TEMP', 0).value, 23.5)
        self.assertEqual(connection.read('ACCEL', 1).values,
                         {'x': 0.1234, 'y': -0.0567, 'z': 9.8066})
        analog = connection.read('ANALOG_IN', 2)
        self.assertEqual(analog.value, 2048)
        self.assertAlmostEqual(analog.millivolts, 1650.4, places=1)
        connection.write('MOTOR', 3, 50)
        self.assertEqual(rig.device.output_value(3), (4100, {'value': 5000}))
        connection.write('MOTOR', 3, -50)
        self.assertEqual(rig.device.output_value(3), (4100, {'value': -5000}))
        self.assertEqual(connection.get_device_id(), 'A1')
        self.assertIsNone(connection.port_name(0))
        self.assertEqual(connection.port_label(0), '0')


if __name__ == '__main__':
    unittest.main()
