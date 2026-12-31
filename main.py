"""Instrument Tuner: reference tones for tuning by ear (live plugin, standard library only)."""
import array
import json
import math
import os
import sys
import threading
import time
import wave

from listen import Microphone, detect

try:
    import winsound
except ImportError:  # not on Windows: runs silently, for testing
    winsound = None

RATE = 44100
NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
# MIDI note numbers, low string first
TUNINGS = {
    "Guitar": [40, 45, 50, 55, 59, 64],
    "Drop D": [38, 45, 50, 55, 59, 64],
    "Half step": [39, 44, 49, 54, 58, 63],
    "Bass": [28, 33, 38, 43],
    "Ukulele": [67, 60, 64, 69],
    "Violin": [55, 62, 69, 76],
    "All": list(range(60, 72)),
}
TONES = ["Pluck", "Soft", "Warm"]
TIMEOUTS = {"15s": 15, "30s": 30, "60s": 60, "Off": 0}
# loudness of each overtone, fundamental first
OVERTONES = {"Pluck": [1, 0.45, 0.2, 0.08], "Soft": [1], "Warm": [1, 0.35, 0.15]}

DATA = os.environ.get("FENN_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".data")
os.makedirs(DATA, exist_ok=True)
SETTINGS = os.path.join(DATA, "settings.json")
WAV = os.path.join(DATA, "tone.wav")
SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")
RECORDED = {"Bass": "bass", "Ukulele": "ukulele", "Violin": "violin"}  # everything else: guitar

cfg = {"tuning": "Guitar", "note": 0, "tone": "Pluck", "volume": 0.35, "a4": 440, "stop": "30s", "real": False}
lock = threading.RLock()
playing = False
timer = None
last_a4_click = 0.0
DOUBLE_CLICK = 0.5  # seconds
tile_size = "wide"
accent = os.environ.get("FENN_ACCENT", "#8EC5E8")
dark = os.environ.get("FENN_THEME", "dark") == "dark"


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def load():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            saved = json.load(f)
        if saved["tuning"] in TUNINGS:
            cfg["tuning"] = saved["tuning"]
        cfg["note"] = int(clamp(int(saved["note"]), 0, len(TUNINGS[cfg["tuning"]]) - 1))
        if saved["tone"] in TONES:
            cfg["tone"] = saved["tone"]
        if saved["stop"] in TIMEOUTS:
            cfg["stop"] = saved["stop"]
        cfg["volume"] = clamp(float(saved["volume"]), 0.0, 1.0)
        cfg["a4"] = int(clamp(int(saved["a4"]), 430, 450))
        cfg["real"] = saved.get("real") is True
    except (OSError, ValueError, KeyError, TypeError):
        pass


def save():
    with open(SETTINGS + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    os.replace(SETTINGS + ".tmp", SETTINGS)


def send(msg):
    with lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def midi():
    return TUNINGS[cfg["tuning"]][cfg["note"]]


def note_name(m):
    return "%s%d" % (NAMES[m % 12], m // 12 - 1)


def frequency():
    return cfg["a4"] * 2 ** ((midi() - 69) / 12)


# ---- audio ---------------------------------------------------------------

def recording():
    """The real instrument for this note, shifted to the chosen A4; None if it is missing."""
    path = os.path.join(SAMPLES, "%s-%d.wav" % (RECORDED.get(cfg["tuning"], "guitar"), midi()))
    try:
        with wave.open(path, "rb") as w:
            data = array.array("h", w.readframes(w.getnframes()))
    except (OSError, EOFError, wave.Error) as error:
        print("instrument-tuner: %r" % error, file=sys.stderr, flush=True)
        return None
    if sys.byteorder == "big":
        data.byteswap()
    n = round(len(data) * 440 / cfg["a4"])  # stretched or squeezed as one loop
    step, size = len(data) / n, len(data)
    gain = cfg["volume"] * 1.05
    block = array.array("h", bytes(2 * n))
    for i in range(n):
        position = i * step
        j = int(position)
        a, b = data[j], data[(j + 1) % size]
        block[i] = int(gain * (a + (b - a) * (position - j)))
    return block


def render():
    """About half a minute of tone that loops without a jump in the wave."""
    if cfg["real"]:
        block = recording()
        if block is not None:
            return block, (8 if cfg["tuning"] == "Violin" else 12)
    f, tone = frequency(), cfg["tone"]
    parts = OVERTONES[tone]
    gain = 32000 * cfg["volume"] / sum(parts)
    # a whole number of cycles, so the end meets the start again
    cycles = round(f * (2.5 if tone == "Pluck" else 4))
    n = round(cycles * RATE / f)
    step = 2 * math.pi * cycles / n
    block = array.array("h", bytes(2 * n))
    for i in range(n):
        value = sum(a * math.sin(step * i * k) for k, a in enumerate(parts, 1))
        if tone == "Pluck":  # soft attack, then it dies away like a string
            t = i / RATE
            value *= min(1.0, t / 0.012) * math.exp(-t / 0.8) * min(1.0, (n - i) / 2000)
        block[i] = int(gain * value)
    return block, (12 if tone == "Pluck" else 8)


try:
    from player import Player
    player = Player()
except Exception as error:  # no waveOut: fall back to PlaySound
    player = None
    print("instrument-tuner: using PlaySound (%r)" % error, file=sys.stderr, flush=True)


def stop_audio():
    if player:
        player.play(None)
    elif winsound:
        winsound.PlaySound(None, 0)


def start_audio():
    if player:
        player.play(render()[0])  # the stream fades from the old tone to this one
        return
    stop_audio()  # Windows holds the file while it plays
    block, repeats = render()
    if sys.byteorder == "big":
        block.byteswap()
    with wave.open(WAV, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(block.tobytes() * repeats)
    if winsound:
        winsound.PlaySound(WAV, winsound.SND_FILENAME | winsound.SND_ASYNC
                           | winsound.SND_LOOP | winsound.SND_NODEFAULT)


def arm_timer():
    global timer
    if timer:
        timer.cancel()
        timer = None
    seconds = TIMEOUTS[cfg["stop"]]
    if playing and seconds:
        timer = threading.Timer(seconds, time_is_up)
        timer.daemon = True
        timer.start()


def time_is_up():
    with lock:
        set_playing(False)
        draw()


def set_playing(value):
    global playing
    playing = value
    if playing:
        start_audio()
    else:
        stop_audio()
    arm_timer()


def select(index):
    cfg["note"] = index % len(TUNINGS[cfg["tuning"]])


# ---- views ---------------------------------------------------------------

def node(kind, **fields):
    return dict(type=kind, **{k: v for k, v in fields.items() if v is not None})


def label(x, y, value, size, color="text", bold=False, anchor="center"):
    return {"type": "text", "x": x, "y": y, "text": value, "size": size,
            "color": color, "anchor": anchor, "bold": bold}


def line(points, color="text", width=1.8, closed=None):
    shape = {"type": "line", "points": points, "color": color, "width": width}
    if closed:
        shape["closed"] = True
    return shape


def ring(cx, cy, r, width):
    base = "#484852" if dark else "#D4D4DA"
    return {"type": "arc", "x": cx, "y": cy, "r": r, "start": 0, "end": 360,
            "color": accent if playing else base, "width": width}


def play_sign(cx, cy):
    """Play/stop as an outline only, centered on (cx, cy)."""
    if playing:
        points = [[cx - 5, cy - 5], [cx + 5, cy - 5], [cx + 5, cy + 5], [cx - 5, cy + 5]]
    else:
        points = [[cx - 4, cy - 7], [cx + 8, cy], [cx - 4, cy + 7]]
    return line(points, closed=True)


def chevron(x, y, direction, color="dim"):
    return line([[x - 3 * direction, y - 6], [x + 3 * direction, y], [x - 3 * direction, y + 6]],
                color, 1.5)


def canvas(width, height, shapes, **kw):
    return node("canvas", width=width, height=height, shapes=shapes, **kw)


TITLES = {"Drop D": "Guitar · Drop D", "Half step": "Guitar · Half step"}


def string_x(index, count):
    """Where string `index` stands in the 2x2 tile: low string on the left."""
    return 16 + index * 72 / (count - 1)


def string_tile():
    """2x2: the strings themselves, like looking at the neck of the instrument."""
    notes = TUNINGS[cfg["tuning"]]
    shapes = [label(52, 7, TITLES.get(cfg["tuning"], cfg["tuning"]), 9, "dim", True),
              label(52, 22, note_name(midi()), 15, accent if playing else "text", True),
              label(52, 35, "String %d" % string_number(cfg["note"]), 8, "dim")]
    for i, m in enumerate(notes):
        x = round(string_x(i, len(notes)), 1)
        chosen = i == cfg["note"]
        col = (accent if playing else "text") if chosen else "faint"
        shapes.append(line([[x, 43], [x, 71]], col,
                           round(0.8 + string_number(i) * 0.35 + (1 if chosen else 0), 2)))
        shapes.append(label(x, 77, NAMES[m % 12], 8, "text" if chosen else "dim", chosen))
    shapes += [chevron(14, 93, -1), play_sign(52, 93), chevron(90, 93, 1)]
    return canvas(104, 104, shapes, id="big")


def tile():
    if mic:
        return listening_tile()
    name = note_name(midi())
    col = accent if playing else "text"
    if tile_size == "small":
        view = canvas(44, 44, [ring(22, 22, 18, 3), label(22, 22, name, 14, col, True)], id="mini")
    elif tile_size == "large" and cfg["tuning"] != "All":
        view = string_tile()
    elif tile_size == "large":
        view = canvas(104, 104, [
            ring(52, 46, 40, 4), play_sign(52, 34), label(52, 61, name, 20, col, True),
            chevron(10, 92, -1), chevron(94, 92, 1)], id="big")
    else:
        view = canvas(104, 36, [
            play_sign(16, 18), chevron(44, 18, -1), label(70, 12, name, 15, col, True),
            label(70, 27, "%.1f Hz" % frequency() if cfg["tuning"] == "All"
                  else "String %d" % string_number(cfg["note"]), 9, "dim"), chevron(98, 18, 1)], id="wide")
    return node("column", align="center", justify="center", children=[view])


STRING_TOP, STRING_GAP = 6, 8


def string_number(index):
    """Players count from the thinnest string: a guitar's low E is string 6."""
    return len(TUNINGS[cfg["tuning"]]) - index


def neck():
    """The instrument's strings, thinnest on top as in tablature; the chosen one lights up."""
    notes = TUNINGS[cfg["tuning"]]
    shapes = []
    for i, m in enumerate(notes):
        number = string_number(i)
        y = STRING_TOP + (number - 1) * STRING_GAP
        chosen = i == cfg["note"]
        col = accent if chosen else ("dim" if not playing else "faint")
        shapes.append(label(0, y, "%d  %s" % (number, note_name(m)), 9,
                            "text" if chosen else "dim", chosen, anchor="start"))
        shapes.append(line([[42, y], [528, y]], col,
                           round(0.8 + number * 0.35 + (1.2 if chosen else 0), 2)))
    height = STRING_TOP * 2 + (len(notes) - 1) * STRING_GAP
    return canvas(528, height, shapes, id="neck")


def setting(title, control, id=None):
    name = canvas(62, 26, [label(0, 13, title, 12, "dim", anchor="start")], id=id)
    return node("row", gap=8, children=[name, control])


def chips(id, options, current):
    options = list(options)
    return node("chips", id=id, options=options, selected=options.index(current))


def mic_page():
    return node("column", gap=8, scroll=True, children=[
        chips("mode", MODES, MODES[1]),
        chips("tuning", TUNINGS, cfg["tuning"]),
        meter_page(),
        setting("A4 %d" % cfg["a4"], node("slider", id="a4", value=cfg["a4"],
                                          min=430, max=450, step=1, width=260), id="a4reset"),
        node("button", id="listen", label="Stop listening" if mic else "Start listening",
             icon="stop" if mic else "microphone", primary=True, width=180)])


def page():
    if listen_mode:
        return mic_page()
    notes = TUNINGS[cfg["tuning"]]
    gap = 4 if len(notes) > 6 else 6
    width = min(84, int((528 - gap * (len(notes) - 1)) / len(notes)))
    dial = canvas(130, 130, [
        ring(65, 65, 58, 7), play_sign(65, 30), label(65, 66, note_name(midi()), 34, bold=True),
        label(65, 92, "%.2f Hz" % frequency(), 11, "dim")] + ([] if cfg["tuning"] == "All" else [
            label(65, 106, "String %d" % string_number(cfg["note"]), 10, accent)]), id="dial", keys=True)
    sound = [setting("Sound", node("toggle", id="real", value=cfg["real"],
                                   label="Real instrument tones"))]
    if not cfg["real"]:  # the tone colors only belong to the generated sound
        sound.append(setting("Tone", chips("tone", TONES, cfg["tone"])))
    settings = node("column", gap=6, children=sound + [
        setting("Volume", node("slider", id="volume", value=cfg["volume"],
                               min=0, max=1, step=0.05, width=260), id="volreset"),
        setting("A4 %d" % cfg["a4"], node("slider", id="a4", value=cfg["a4"],
                                          min=430, max=450, step=1, width=260), id="a4reset"),
        setting("Stop after", chips("stop", TIMEOUTS, cfg["stop"]))])
    buttons = [node("button", id="note:%d" % i,
                    label=NAMES[m % 12] if cfg["tuning"] == "All" else note_name(m),
                    width=width, primary=(i == cfg["note"]) or None)
               for i, m in enumerate(notes)]
    rows = [chips("mode", MODES, MODES[0]),
            chips("tuning", TUNINGS, cfg["tuning"]),
            node("row", gap=16, children=[dial, settings]),
            node("row", gap=gap, children=buttons)]
    if cfg["tuning"] != "All":  # twelve notes are not strings
        rows.append(neck())
    return node("column", gap=8, scroll=True, children=rows)


def draw():
    with lock:
        send({"type": "tile", "view": tile()})
        send({"type": "page", "view": page()})
        send({"type": "active", "active": playing or mic is not None})


# ---- events --------------------------------------------------------------

def click_tile(id, x, y):
    """Returns what a click on a drawn tile means: toggle, -1, 1 or open."""
    if id == "mini":
        return "toggle" if math.hypot(x - 22, y - 22) <= 15 else "open"
    if id == "wide":
        if x <= 32:
            return "toggle"
        return -1 if x <= 52 else 1 if x >= 88 else "open"
    if cfg["tuning"] != "All":  # the string tile
        if y >= 83:
            return -1 if x <= 32 else 1 if x >= 72 else "toggle"
        if y < 40:
            return "open"
        count = len(TUNINGS[cfg["tuning"]])
        nearest = min(range(count), key=lambda i: abs(string_x(i, count) - x))
        return ("string", nearest)
    if y >= 78 and (x <= 28 or x >= 76):
        return -1 if x <= 28 else 1
    return "toggle" if math.hypot(x - 52, y - 46) <= 30 else "open"


last_click = {}


# ---- listening (the real tuner) ------------------------------------------

MODES = ["Play a tone", "Tune with mic"]
GOOD = "#6FDDB5"
listen_mode = False   # which page is shown
mic = None            # set while the microphone is on
heard = None          # (MIDI note aimed at, cents off, frequency)
heard_at = 0.0
recent = []
mic_error = False
IDLE_STOP = 180       # seconds of silence after which the microphone switches off


def aim(frequency_heard):
    """Which note is being tuned: the nearest string of the tuning, or any note for "All"."""
    exact = 69 + 12 * math.log2(frequency_heard / cfg["a4"])
    if cfg["tuning"] == "All":
        target = round(exact)
    else:
        target = min(TUNINGS[cfg["tuning"]], key=lambda m: abs(m - exact))
    return target, (exact - target) * 100


def on_samples(samples):
    global heard, heard_at
    frequency_heard = detect(samples)
    now = time.monotonic()
    with lock:
        if mic is None:
            return
        if frequency_heard:
            if recent and abs(math.log2(frequency_heard / recent[-1])) > 0.05:
                recent.clear()  # a different note: do not average across it
            recent.append(frequency_heard)
            del recent[:-5]
            middle = sorted(recent)[len(recent) // 2]
            heard, heard_at = aim(middle) + (middle,), now
        elif now - heard_at > IDLE_STOP:
            set_listening(False)
        elif now - heard_at > 1.5:
            heard = None
            recent.clear()
        draw()


def on_mic_failed():
    global mic, mic_error
    with lock:
        mic, mic_error = None, True
        draw()


def set_listening(value):
    global mic, heard, heard_at, mic_error
    if mic:
        mic.close()
        mic = None
    heard, mic_error = None, False
    recent.clear()
    if value:
        if playing:
            set_playing(False)  # the mic must not hear our own tone
        heard_at = time.monotonic()
        mic = Microphone(on_samples, on_mic_failed)


def verdict():
    """(text, color) for what the microphone hears."""
    if mic_error:
        return "No microphone", "dim"
    if not mic:
        return "Mic is off", "dim"
    if not heard:
        return "Play a note", "dim"
    cents = heard[1]
    if abs(cents) <= 5:
        return "In tune", GOOD
    return ("Too high, tune down" if cents > 0 else "Too low, tune up"), accent


def scale(x, y, width, height):
    """A line from -50 to +50 cents with the needle where the note is."""
    mid = x + width / 2
    shapes = [line([[x, y], [x + width, y]], "faint", 1.5),
              line([[mid, y - height], [mid, y + height]], GOOD, 2)]
    for cents in (-50, -25, 25, 50):
        at = round(mid + cents / 100 * width, 1)
        shapes.append(line([[at, y - height / 2], [at, y + height / 2]], "dim", 1))
    if heard:
        at = round(mid + clamp(heard[1], -50, 50) / 100 * width, 1)
        shapes.append(line([[at, y - height - 3], [at, y + height + 3]], verdict()[1], 4))
    return shapes


def meter_page():
    words, col = verdict()
    name = note_name(heard[0]) if heard else "–"
    shapes = [label(264, 30, name, 40, col if heard else "dim", True),
              label(264, 62, words, 14, col, True)] + scale(64, 100, 400, 14)
    shapes += [label(64, 126, "-50", 9, "dim"), label(464, 126, "+50", 9, "dim")]
    if heard:
        shapes.append(label(264, 126, "%+d cents  ·  %.1f Hz" % (round(heard[1]), heard[2]), 11, "dim"))
    return canvas(528, 138, shapes, id="meter")


def listening_tile():
    words, col = verdict()
    name = note_name(heard[0]) if heard else "–"
    cents = "%+d" % round(heard[1]) if heard else "mic"
    if tile_size == "small":
        view = canvas(44, 44, [ring(22, 22, 18, 3), label(22, 22, name, 14, col, True)], id="mini")
    elif tile_size == "large":
        short = words.split(",")[0]
        view = canvas(104, 104, [label(52, 9, TITLES.get(cfg["tuning"], cfg["tuning"]), 9, "dim", True),
                                 label(52, 33, name, 24, col, True),
                                 label(52, 74, short, 10, col, True),
                                 label(52, 92, cents, 9, "dim")] + scale(10, 56, 84, 7), id="big")
    else:
        view = canvas(104, 36, [label(16, 12, name, 14, col, True), label(16, 27, cents, 9, "dim")]
                      + scale(38, 18, 62, 7), id="wide")
    return node("column", align="center", justify="center", children=[view])


def double_click(id):
    """True on the second click on the same thing within half a second."""
    now = time.monotonic()
    again = now - last_click.get(id, -10.0) <= 0.5
    last_click[id] = -10.0 if again else now
    return again


def on_event(msg):
    id, kind, value = msg.get("id", ""), msg.get("kind"), msg.get("value")
    index = value.get("index") if isinstance(value, dict) else None
    changed = True  # does the tone need to be rebuilt?
    global listen_mode
    if id == "mode":
        listen_mode = index == 1
        set_listening(listen_mode)
        if listen_mode is False and playing:
            set_playing(False)
        draw()
        return
    if id == "listen":
        set_listening(mic is None)
        draw()
        return
    if mic and id in ("mini", "wide", "big"):  # a tile that is listening opens the page
        send({"type": "open_page"})
        return
    if id in ("mini", "wide", "big", "dial"):
        if kind == "key":
            action = {"Space": "toggle", "Left": -1, "Right": 1}.get(value.get("key"))
            if action == "toggle" and value.get("repeat"):
                return
        elif id == "dial":
            action = "toggle"
        else:
            action = click_tile(id, value["x"], value["y"])
        if action is None:
            return
        if action == "open":
            send({"type": "open_page"})
            return
        if action == "toggle":
            set_playing(not playing)
            draw()
            return
        if isinstance(action, tuple):  # a string was clicked: sound it, or stop it
            if playing and action[1] == cfg["note"]:
                set_playing(False)
            else:
                select(action[1])
                set_playing(True)
            save()
            draw()
            return
        select(cfg["note"] + action)
    elif id == "a4reset":
        # a second click on the "A4" label within half a second restores 440 Hz
        global last_a4_click
        now = time.monotonic()
        double, last_a4_click = now - last_a4_click <= DOUBLE_CLICK, now
        if not double:
            return
        last_a4_click = 0.0
        changed = cfg["a4"] != 440
        cfg["a4"] = 440
    elif id == "volreset":  # double-click "Volume"
        if not double_click(id):
            return
        cfg["volume"] = 0.35
    elif id == "neck":
        # click a string in the drawing to hear it
        number = round((value["y"] - STRING_TOP) / STRING_GAP) + 1
        chosen = len(TUNINGS[cfg["tuning"]]) - number
        if not 0 <= chosen < len(TUNINGS[cfg["tuning"]]):
            return
        select(chosen)
        set_playing(True)
        changed = False
    elif id.startswith("note:"):
        chosen = int(id[5:])
        # pressing the sounding note again stops it
        if playing and chosen == cfg["note"]:
            set_playing(False)
        else:
            select(chosen)
            set_playing(True)
        changed = False
    elif id == "tuning":
        cfg["tuning"] = list(TUNINGS)[index]
        cfg["note"] = 0
    elif id == "tone":
        cfg["tone"] = TONES[index]
    elif id == "real":
        cfg["real"] = value if isinstance(value, bool) else not cfg["real"]
    elif id == "stop":
        cfg["stop"] = list(TIMEOUTS)[index]
        arm_timer()
        changed = False
    elif id in ("volume", "a4"):
        if id == "volume":
            cfg["volume"] = clamp(float(value), 0.0, 1.0)
        else:
            cfg["a4"] = int(clamp(round(float(value)), 430, 450))
        changed = kind == "commit"  # no restarts while dragging
    else:
        return
    if changed and playing:
        set_playing(True)
    save()
    draw()


def size_of(msg):
    width, height = msg.get("width"), msg.get("height")
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        if height >= 80:
            return "large"
        return "small" if width < 80 else "wide"
    return {"small": "small", "large": "large"}.get(msg.get("size"), "wide")


def main():
    global tile_size, accent, dark
    load()
    draw()
    for raw in sys.stdin:
        try:
            msg = json.loads(raw)
            kind = msg.get("type")
            with lock:
                if kind == "event":
                    on_event(msg)
                elif kind == "layout" and msg.get("target") == "tile":
                    tile_size = size_of(msg)
                    draw()
                elif kind in ("hello", "theme"):
                    theme = msg.get("theme", {}) if kind == "hello" else msg
                    accent, dark = theme.get("accent", accent), theme.get("dark", dark)
                    draw()
                elif kind == "page_open":
                    draw()
                elif kind == "shutdown":
                    break
        except Exception as error:  # keep running; stderr goes to fenn.log
            print("instrument-tuner: %r" % error, file=sys.stderr, flush=True)
    set_listening(False)
    stop_audio()
    if player:
        time.sleep(0.15)
    save()


if __name__ == "__main__":
    main()
