"""Microphone input (Windows waveIn) and pitch detection, standard library only."""
import array
import ctypes
import math
import operator
import sys
import threading
import time

from player import RATE, WaveFormat, WaveHeader

WINDOW = 8192      # samples analysed at once, about 0.19 s
CHUNK = 2048
BUFFERS = 6
QUIET = 150        # loudness below this counts as silence


def _difference(x, lags, width):
    """How unlike the signal is to itself shifted by each lag (smaller = more alike)."""
    head = x[:width]
    energy = sum(map(operator.mul, head, head))
    out = []
    for lag in lags:
        other = x[lag:lag + width]
        out.append(energy + sum(map(operator.mul, other, other))
                   - 2 * sum(map(operator.mul, head, other)))
    return out


def _lowest(x, guess, spread, width):
    lags = range(max(2, guess - spread), guess + spread + 1)
    d = _difference(x, lags, width)
    i = min(range(len(d)), key=d.__getitem__)
    shift = 0.0
    if 0 < i < len(d) - 1:
        a, b, c = d[i - 1], d[i], d[i + 1]
        if a - 2 * b + c > 0:
            shift = 0.5 * (a - c) / (a - 2 * b + c)
    return lags[i] + shift


def _strength(values, frequency, rate):
    """How much of one frequency is in the (already windowed) values: Goertzel."""
    k = 2 * math.cos(2 * math.pi * frequency / rate)
    a = b = 0.0
    for v in values:
        a, b = v + k * a - b, a
    return a * a + b * b - k * a * b


def _fundamental(small, rough):
    """Stiff strings have slightly sharp overtones, which pulls the period estimate up.
    Where the fundamental itself is clearly there, read it directly, as tuners do."""
    n, rate = len(small), RATE / 4
    shaped = [v * (0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1))) for i, v in enumerate(small)]
    low, high = rough * 2 ** (-30 / 1200), rough * 2 ** (30 / 1200)
    for _ in range(14):  # narrow in on the peak
        third = (high - low) / 3
        if _strength(shaped, low + third, rate) < _strength(shaped, high - third, rate):
            low += third
        else:
            high -= third
    peak = (low + high) / 2
    if abs(1200 * math.log2(peak / rough)) > 27:  # ran into the edge: no peak there
        return rough
    clear = _strength(shaped, peak, rate) > 0.1 * _strength(shaped, 2 * peak, rate)
    return peak if clear else rough


def detect(samples):
    """Fundamental frequency of the newest WINDOW samples, or None (quiet or unclear)."""
    if len(samples) < WINDOW:
        return None
    x = samples[-WINDOW:]
    mean = sum(x) / WINDOW
    if math.sqrt(sum((v - mean) ** 2 for v in x) / WINDOW) < QUIET:
        return None
    # rough search at a quarter of the rate (YIN), 28 Hz to 1400 Hz
    small = [(x[i] + x[i + 1] + x[i + 2] + x[i + 3]) / 4 - mean for i in range(0, WINDOW, 4)]
    low, high = 8, RATE // 4 // 28
    d = _difference(small, range(1, high + 1), len(small) - high)
    total, norm = 0.0, [1.0]
    for lag, value in enumerate(d, 1):
        total += value
        norm.append(value * lag / total if total else 1.0)
    tau = next((t for t in range(low, high) if norm[t] < 0.15), None)
    if tau is None:
        tau = min(range(low, high), key=norm.__getitem__)
        if norm[tau] > 0.35:
            return None
    else:
        while tau + 1 < high and norm[tau + 1] < norm[tau]:
            tau += 1
    # a weak fundamental can pass for the octave above: does twice the period fit far better?
    if tau >= 40 and 2 * tau + 3 < high:  # only low notes have such weak fundamentals
        twice = min(range(2 * tau - 2, 2 * tau + 3), key=norm.__getitem__)
        if norm[tau] - norm[twice] > 0.012 and norm[twice] < 0.4 * norm[tau]:
            tau = twice
    # fine search at the full rate, then over several periods for more precision
    full = [v - mean for v in x]
    period = _lowest(full, tau * 4, 5, 4096)
    periods = max(1, int(2000 // period))
    if periods > 1:
        period = _lowest(full, round(period * periods), 6, WINDOW - int(period * periods) - 16) / periods
    rough = RATE / period
    return _fundamental(small, rough) if rough < 200 else rough


class Microphone:
    """Records from the default microphone and hands the newest samples to `heard`."""

    def __init__(self, heard, failed):
        self.heard, self.failed = heard, failed
        self.stop_flag = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop_flag.set()

    def _run(self):
        try:
            self._record()
        except Exception as error:
            print("instrument-tuner: microphone %r" % error, file=sys.stderr, flush=True)
            if not self.stop_flag.is_set():
                self.failed()

    def _record(self):
        if not hasattr(ctypes, "WinDLL"):
            raise OSError("microphone input needs Windows")
        winmm = ctypes.WinDLL("winmm")
        handle, header = ctypes.c_void_p, ctypes.POINTER(WaveHeader)
        winmm.waveInOpen.argtypes = [ctypes.POINTER(handle), ctypes.c_uint,
                                     ctypes.POINTER(WaveFormat), ctypes.c_size_t,
                                     ctypes.c_size_t, ctypes.c_uint32]
        for name in ("waveInPrepareHeader", "waveInAddBuffer", "waveInUnprepareHeader"):
            getattr(winmm, name).argtypes = [handle, header, ctypes.c_uint]
        for name in ("waveInStart", "waveInReset", "waveInClose"):
            getattr(winmm, name).argtypes = [handle]
        fmt = WaveFormat(1, 1, RATE, RATE * 2, 2, 16, 0)
        device = handle()
        error = winmm.waveInOpen(ctypes.byref(device), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0)
        if error:
            raise OSError("waveInOpen failed with code %d" % error)
        size = ctypes.sizeof(WaveHeader)
        data = [(ctypes.c_short * CHUNK)() for _ in range(BUFFERS)]
        headers = [WaveHeader(ctypes.addressof(d), CHUNK * 2) for d in data]
        try:
            for h in headers:
                winmm.waveInPrepareHeader(device, ctypes.byref(h), size)
                winmm.waveInAddBuffer(device, ctypes.byref(h), size)
            winmm.waveInStart(device)
            samples, turn, last = array.array("h"), 0, 0.0
            while not self.stop_flag.is_set():
                h = headers[turn]
                if not h.flags & 1:  # 1 = filled
                    time.sleep(0.01)
                    continue
                samples.extend(data[turn][:h.recorded // 2])
                del samples[:-WINDOW]
                h.flags &= ~1
                winmm.waveInAddBuffer(device, ctypes.byref(h), size)
                turn = (turn + 1) % BUFFERS
                if time.monotonic() - last >= 0.1:
                    last = time.monotonic()
                    self.heard(samples)
        finally:
            winmm.waveInReset(device)
            for h in headers:
                winmm.waveInUnprepareHeader(device, ctypes.byref(h), size)
            winmm.waveInClose(device)
