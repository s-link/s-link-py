"""試験で共通に使う部品。"""

import json
import os

from slink.host import Connection
from slink.simulator import SimChannel, SimulatedDevice, loopback
from slink.transport import ManualClock

VECTORS_PATH = os.path.join(os.path.dirname(__file__), 'data', 'test-vectors.json')


def load_vectors():
    with open(VECTORS_PATH, encoding='utf-8') as handle:
        return json.load(handle)


# test-vectors.json の session.device.channels の note_ja に書かれた値。
# 機械で読める形では入っていないので、ここに写した
_VECTOR_VALUES = {
    ('TEMP', 0): dict(value=2350),
    ('ACCEL', 1): dict(value=(1234, -567, 98066)),
    ('ANALOG_IN', 2): dict(value=2048),
    ('TEMP', 2): dict(present=False),
    ('MOTOR', 3): dict(),
}


def make_vector_device(clock, vectors=None):
    """test-vectors.json の session.device と同じ構成の模擬デバイスを作る。"""
    spec = (vectors or load_vectors())['session']['device']
    channels = []
    for entry in spec['channels']:
        extra = _VECTOR_VALUES[(entry['function'], entry['port'])]
        channels.append(SimChannel(
            entry['function_id'], entry['port'], flags=entry['flags'],
            bits=entry['bits'], reference_mv=entry['reference_mv'],
            exponent=entry['exponent'], **extra))
    return SimulatedDevice(clock, channels, device_id=spec['device_id'],
                           unimplemented=spec['unimplemented_commands'])


class Rig:
    """手で進める時計・模擬デバイス・Connection をつないだ一式。"""

    def __init__(self, channels=(), device=None, clock=None, connect=True,
                 device_options=None, **connection_options):
        self.clock = clock or ManualClock()
        self.device = device or SimulatedDevice(self.clock, channels,
                                                **(device_options or {}))
        self.output, self.input = loopback(self.device)
        connection_options.setdefault('first_subscription_id', 1000)
        self.connection = Connection(self.output, self.input, self.clock,
                                     **connection_options)
        self.clock.add_listener(self.device.tick)
        self.clock.add_listener(self.connection.tick)
        if connect:
            self.connection.initialize()

    def sent_commands(self, start=0):
        """ホストが送ったメッセージのコマンド番号の並び。"""
        return [data[5] for data in self.output.sent[start:]]
