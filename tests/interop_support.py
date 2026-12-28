"""s-link-js のシミュレーターにつなぐ試験の部品。

s-link-js は Node.js で動くので、tests/interop_js/bridge.mjs を子プロセスで起動し、
標準入出力ごしに動かす。Node.js か s-link-js が無ければ、試験は飛ばす。

s-link-js の場所は、環境変数 SLINK_JS_DIR か、s-link-py の隣の ../s-link-js。
"""

import json
import os
import shutil
import subprocess

from slink.transport import MidiInput, MidiOutput

_HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(_HERE, 'interop_js', 'bridge.mjs')
JS_DIR = os.environ.get('SLINK_JS_DIR') or os.path.normpath(
    os.path.join(_HERE, '..', '..', 's-link-js'))
NODE = shutil.which('node')


def unavailable_reason():
    """試験を飛ばす理由。走らせられるなら None。"""
    if NODE is None:
        return 'Node.js が無い'
    if not os.path.isfile(os.path.join(JS_DIR, 'src', 'simulator', 'index.js')):
        return 's-link-js が無い（%s）' % JS_DIR
    return None


def to_hex(data):
    return ' '.join('%02X' % b for b in data)


class JsSimulator:
    """s-link-js のシミュレーターのデバイス 1 台（子プロセス）。"""

    def __init__(self, config=None):
        self._process = subprocess.Popen(
            [NODE, BRIDGE, JS_DIR], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding='utf-8')
        self.received = []        # デバイスから届いたバイト列（届いた単位ごと）
        self._on_receive = None
        self._request(op='add', config=config or {})

    def _request(self, **message):
        self._process.stdin.write(json.dumps(message) + '\n')
        self._process.stdin.flush()
        line = self._process.stdout.readline()
        if not line:
            raise RuntimeError('s-link-js の橋が終了した')
        reply = json.loads(line)
        for text in reply['rx']:
            self.received.append(bytes.fromhex(text.replace(' ', '')))
        if not reply['ok']:
            raise RuntimeError('s-link-js: ' + reply['error'])
        return reply['result']

    def send(self, data):
        self._request(op='send', hex=to_hex(data))

    def advance_ms(self, ms):
        self._request(op='advance', ms=ms)

    def call(self, method, *args):
        return self._request(op='call', method=method, args=list(args))

    def get(self, name):
        return self._request(op='get', name=name)

    def set(self, name, value):
        self._request(op='set', name=name, value=value)

    def take(self):
        """届いたバイト列を取り出して、空にする。"""
        taken, self.received = self.received, []
        return taken

    def close(self):
        if self._process.poll() is None:
            self._process.stdin.close()
            self._process.wait(timeout=5)
        self._process.stdout.close()


class BridgeClock:
    """Python 側の時刻と、s-link-js のシミュレーターの時計を、いっしょに進める時計。

    1 ms ずつ進め、そのたびに、届いたバイト列を deliver に渡し、listener を呼ぶ。
    """

    def __init__(self, sim, step_ms=1):
        self.sim = sim
        self._ms = 0
        self._step_ms = step_ms
        self._listeners = []
        self.deliver = None       # 届いたバイト列を渡す関数
        self.paused_listeners = False

    def now(self):
        return self._ms / 1000.0

    def add_listener(self, callback):
        self._listeners.append(callback)

    def flush(self):
        if self.deliver is not None:
            for data in self.sim.take():
                self.deliver(data)

    def advance(self, seconds):
        remaining = int(round(seconds * 1000))
        self.flush()
        while remaining > 0:
            step = min(self._step_ms, remaining)
            self.sim.advance_ms(step)
            self._ms += step
            remaining -= step
            self.flush()
            if not self.paused_listeners:
                for listener in list(self._listeners):
                    listener()

    def sleep(self, seconds):
        self.advance(max(seconds, self._step_ms / 1000.0))


class BridgeOutput(MidiOutput):
    def __init__(self, sim):
        self.sim = sim
        self.sent = []

    def send(self, data):
        self.sent.append(bytes(data))
        self.sim.send(data)


class BridgeInput(MidiInput):
    """受信は、時計が進むとき（BridgeClock.flush）に届ける。送信の途中では届けない。"""

    def __init__(self, clock):
        self.clock = clock

    def set_callback(self, callback):
        self.clock.deliver = callback
