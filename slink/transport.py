"""MIDI の入出力と時計の「差しかえ口」。

このライブラリは実際の MIDI ライブラリにつながない。
使う側が、下の MidiOutput / MidiInput と同じメソッドを持つオブジェクトを用意する。
"""

import time


class MidiOutput:
    """ホストの MIDI 出力ポート（ホスト → デバイス）。

    send() は、1 つの SysEx メッセージ（F0 〜 F7）のバイト列を受け取って送る。
    """

    def send(self, data):
        raise NotImplementedError


class MidiInput:
    """ホストの MIDI 入力ポート（デバイス → ホスト）。

    set_callback() で渡した関数を、受信したバイト列（bytes）を引数にして呼ぶ。
    バイト列の区切りは SysEx の境界でなくてよい（途中で切れていてもよい）。
    None を渡したら呼び出しをやめる。
    """

    def set_callback(self, callback):
        raise NotImplementedError


class SystemClock:
    """実時間の時計。now() は単調に増える秒数を返す。"""

    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)


class ManualClock:
    """手で進める時計（試験用）。

    advance() で時刻を進める。step 秒ずつ進め、そのたびに add_listener() で
    登録した関数を呼ぶ。sleep() は advance() と同じで、実時間では待たない。
    """

    def __init__(self, start=0.0, step=0.001):
        self._us = int(round(start * 1000000))
        self._step_us = max(1, int(round(step * 1000000)))
        self._listeners = []

    def now(self):
        return self._us / 1000000.0

    def add_listener(self, callback):
        """時刻が進むたびに呼ぶ関数を登録する（Connection.tick など）。"""
        self._listeners.append(callback)

    def advance(self, seconds):
        remaining = int(round(seconds * 1000000))
        while remaining > 0:
            step = min(self._step_us, remaining)
            self._us += step
            remaining -= step
            for listener in list(self._listeners):
                listener()

    def sleep(self, seconds):
        self.advance(seconds)
