"""Click-free playback: one continuous Windows audio stream with short fades.

PlaySound cuts a tone off mid-wave, which you hear as a crack. Here the stream
keeps running and the volume glides down before a tone stops or changes.
"""
import array
import ctypes
import threading
import time

RATE = 44100
CHUNK = 1024      # samples per buffer, about 23 ms
BUFFERS = 4
FADE = 1300       # samples, about 30 ms


class Mixer:
    """Turns "play this looping block" / "be quiet" into smooth chunks."""

    def __init__(self):
        self.wanted = None
        self.current = None
        self.position = 0
        self.gain = 0.0

    def chunk(self, size=CHUNK):
        out = array.array("h", bytes(2 * size))
        step = 1.0 / FADE
        wanted = self.wanted
        for i in range(size):
            if self.current is not wanted:  # fade the old tone out first
                self.gain -= step
                if self.gain <= 0:
                    self.current, self.position, self.gain = wanted, 0, 0.0
            elif self.gain < 1:
                self.gain = min(1.0, self.gain + step)
            if self.current is not None:
                out[i] = int(self.current[self.position] * max(0.0, self.gain))
                self.position = (self.position + 1) % len(self.current)
        return out

    @property
    def silent(self):
        return self.current is None and self.wanted is None


class WaveFormat(ctypes.Structure):
    _fields_ = [("tag", ctypes.c_ushort), ("channels", ctypes.c_ushort),
                ("rate", ctypes.c_uint32), ("bytes_per_second", ctypes.c_uint32),
                ("align", ctypes.c_ushort), ("bits", ctypes.c_ushort), ("extra", ctypes.c_ushort)]


class WaveHeader(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("length", ctypes.c_uint32),
                ("recorded", ctypes.c_uint32), ("user", ctypes.c_size_t),
                ("flags", ctypes.c_uint32), ("loops", ctypes.c_uint32),
                ("next", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


class Player:
    """Owns the audio device in its own thread. Raises OSError where there is none."""

    def __init__(self):
        if not hasattr(ctypes, "WinDLL"):
            raise OSError("waveOut is only available on Windows")
        self.winmm = ctypes.WinDLL("winmm")
        handle, header = ctypes.c_void_p, ctypes.POINTER(WaveHeader)
        self.winmm.waveOutOpen.argtypes = [ctypes.POINTER(handle), ctypes.c_uint,
                                           ctypes.POINTER(WaveFormat), ctypes.c_size_t,
                                           ctypes.c_size_t, ctypes.c_uint32]
        for name in ("waveOutPrepareHeader", "waveOutWrite", "waveOutUnprepareHeader"):
            getattr(self.winmm, name).argtypes = [handle, header, ctypes.c_uint]
        self.winmm.waveOutReset.argtypes = [handle]
        self.winmm.waveOutClose.argtypes = [handle]
        self.format = WaveFormat(1, 1, RATE, RATE * 2, 2, 16, 0)
        self.mixer = Mixer()
        self.wake = threading.Event()
        self._close(self._open())  # fail now, not later in the thread
        threading.Thread(target=self._run, daemon=True).start()

    def play(self, block):
        """Loop this block of 16-bit samples; None fades to silence."""
        self.mixer.wanted = block
        self.wake.set()

    def _open(self):
        device = ctypes.c_void_p()
        error = self.winmm.waveOutOpen(ctypes.byref(device), 0xFFFFFFFF,  # default device
                                       ctypes.byref(self.format), 0, 0, 0)
        if error:
            raise OSError("waveOutOpen failed with code %d" % error)
        return device

    def _close(self, device):
        self.winmm.waveOutReset(device)
        self.winmm.waveOutClose(device)

    def _run(self):
        size = ctypes.sizeof(WaveHeader)
        while True:
            self.wake.wait()
            self.wake.clear()
            if self.mixer.silent:
                continue
            try:
                device = self._open()
            except OSError as error:
                print("instrument-tuner: %s" % error, flush=True, file=__import__("sys").stderr)
                continue
            data = [(ctypes.c_short * CHUNK)() for _ in range(BUFFERS)]
            headers = [WaveHeader(ctypes.addressof(d), CHUNK * 2) for d in data]
            queued = [False] * BUFFERS
            for h in headers:
                self.winmm.waveOutPrepareHeader(device, ctypes.byref(h), size)
            while True:
                for i, h in enumerate(headers):
                    if queued[i] and not h.flags & 1:  # 1 = done playing
                        continue
                    queued[i] = False
                    if not self.mixer.silent:
                        data[i][:] = self.mixer.chunk()
                        h.flags &= ~1
                        self.winmm.waveOutWrite(device, ctypes.byref(h), size)
                        queued[i] = True
                if self.mixer.silent and not any(queued):
                    break
                time.sleep(0.005)
            for h in headers:
                self.winmm.waveOutUnprepareHeader(device, ctypes.byref(h), size)
            self._close(device)
