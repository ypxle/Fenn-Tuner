"""Metronome plugin for Fenn (live mode, standard library only).

Timing: the click track is rendered as one WAV holding about a minute of whole
bars and looped by Windows itself, so beat spacing follows the sound card, not
Python's sleep(). The thread below only animates the beat bars.
"""
import array
import json
import math
import os
import sys
import threading
import time
import wave

try:
    import winsound
except ImportError:  # not on Windows: runs silently, for testing
    winsound = None

RATE = 44100
BPM_MIN, BPM_MAX = 30, 300
BEATS = [1, 2, 3, 4, 5, 6, 7]
SUBS = [1, 2, 3, 4]
SUB_NAMES = ["Quarter", "Eighths", "Triplets", "16ths"]
# odd meters count in eighths; the numbers are the eighths that start a group
ODD = {"Off": None, "5/8": (5, (0, 3)), "7/8": (7, (0, 2, 4))}
ODD_HINT = {"Off": "", "5/8": "3 + 2", "7/8": "2 + 2 + 3"}
# where the off-beat sits between two clicks of a pair
FEELS = {"Straight": 0.5, "Swing": 0.6, "Shuffle": 2 / 3}
POLY = ["Off", "3 : 2"]
# clicks per eighth in 5/8 and 7/8, per choice Quarter, Eighths, Triplets, 16ths
ODD_CLICKS = {1: 1, 2: 1, 3: 3, 4: 2}
TABS = ["Beat", "Sound", "Songs"]
SONG_KEYS = ["bpm", "beats", "odd", "sub", "feel", "poly", "accent"]
MAX_SONGS = 12

DATA = os.environ.get("FENN_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".data")
os.makedirs(DATA, exist_ok=True)
SETTINGS = os.path.join(DATA, "settings.json")
WAV = os.path.join(DATA, "click.wav")

cfg = {"bpm": 100, "beats": 4, "sub": 1, "accent": True, "volume": 0.7, "color": "Fenn", "style": "Wave",
       "odd": "Off", "feel": "Straight", "poly": "Off", "oddsub": 2, "countin": False, "songs": []}
tab = "Beat"
countin_timer = None
lock = threading.RLock()
wake = threading.Event()
running = False
started = 0.0
taps = []
tile_size = "wide"
page_open = False
accent = os.environ.get("FENN_ACCENT", "#8EC5E8")
dark = os.environ.get("FENN_THEME", "dark") == "dark"
# "Fenn" follows the accent color chosen in Fenn's own settings.
# Wave: loads one step per click. Flow: loads smoothly. Pop: the whole bar at once.
STYLES = ["Wave", "Flow", "Pop"]
SLICE = 4  # degrees per piece of a rippling bar
COLORS = {"Fenn": None, "Mint": "#6FDDB5", "Amber": "#F5B85C", "Rose": "#F58FB0"}
FRAME = 1 / 30


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def load():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            saved = json.load(f)
        cfg["bpm"] = int(clamp(int(saved["bpm"]), BPM_MIN, BPM_MAX))
        cfg["beats"] = saved["beats"] if saved["beats"] in BEATS else 4
        cfg["sub"] = saved["sub"] if saved["sub"] in SUBS else 1
        cfg["accent"] = bool(saved["accent"])
        cfg["volume"] = clamp(float(saved["volume"]), 0.0, 1.0)
        cfg["color"] = saved["color"] if saved.get("color") in COLORS else "Fenn"
        cfg["style"] = saved["style"] if saved.get("style") in STYLES else "Wave"
        cfg["odd"] = saved["odd"] if saved.get("odd") in ODD else "Off"
        cfg["feel"] = saved["feel"] if saved.get("feel") in FEELS else "Straight"
        cfg["poly"] = saved["poly"] if saved.get("poly") in POLY else "Off"
        cfg["countin"] = saved.get("countin") is True
        cfg["oddsub"] = saved["oddsub"] if saved.get("oddsub") in SUBS else 2
        cfg["songs"] = [song for song in saved.get("songs", [])
                        if isinstance(song, dict) and isinstance(song.get("name"), str)
                        and all(k in song for k in SONG_KEYS)][:MAX_SONGS]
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


# ---- the bar -------------------------------------------------------------

def meter():
    """(pulses per bar, seconds per pulse, clicks per pulse, pulses that are stressed)."""
    odd = ODD[cfg["odd"]]
    if odd:  # the tempo stays in quarters, the pulses are eighths
        return odd[0], 30 / cfg["bpm"], ODD_CLICKS[cfg["oddsub"]], odd[1]
    return cfg["beats"], 60 / cfg["bpm"], cfg["sub"], (0,)


def offsets(subs):
    """Where the clicks of one pulse fall, 0..1. Swing moves every second one back."""
    late = FEELS[cfg["feel"]] if subs in (2, 4) else 0.5
    if subs not in (2, 4):
        return [k / subs for k in range(subs)]
    return [(k - k % 2 + (2 * late if k % 2 else 0)) / subs for k in range(subs)]


# ---- audio ---------------------------------------------------------------

def click(freq, gain):
    n = int(RATE * 0.03)
    return array.array("h", (
        int(32767 * gain * math.sin(2 * math.pi * freq * i / RATE)
            * math.exp(-i / (RATE * 0.006)) * min(1.0, i / 40))
        for i in range(n)))


def mix_in(out, start, sound):
    for i, value in enumerate(sound[:max(0, len(out) - start)]):
        out[start + i] = max(-32768, min(32767, out[start + i] + value))


def render(bars=None):
    """Return whole bars (about 60 s unless told otherwise) as 16-bit samples."""
    pulses, seconds, subs, strong = meter()
    vol = cfg["volume"]
    if bars is None:
        bars = max(1, round(60 / (seconds * pulses)))
        if cfg["poly"] != "Off" and (bars * pulses) % 2:
            bars += 1  # three-over-two needs an even number of pulses
    total = bars * pulses
    spb = RATE * seconds
    out = array.array("h", bytes(2 * round(total * spb)))
    high, mid, low = click(1760, vol), click(1175, vol * 0.8), click(880, vol * 0.4)
    places = offsets(subs)
    swung = subs == 3 and cfg["feel"] != "Straight"
    # swung triplets: the middle one steps back, the last one leans into the next beat
    ghost = click(880, vol * (0.12 if cfg["feel"] == "Shuffle" else 0.22))
    lean = click(1175, vol * 0.6)
    for i in range(total):
        for k, place in enumerate(places):
            start = round((i + place) * spb)  # counted from zero, so no drift builds up
            if k and swung:
                sound = ghost if k == 1 else lean
            elif k:
                sound = low
            elif cfg["accent"] and i % pulses == 0:
                sound = high
            elif ODD[cfg["odd"]] and i % pulses not in strong:
                sound = low
            else:
                sound = mid
            if ODD[cfg["odd"]] and cfg["oddsub"] == 1 and i % pulses not in strong:
                continue  # "Quarter": only where a group starts
            end = min(len(out), start + len(sound))
            out[start:end] = sound[:end - start]
    if cfg["poly"] != "Off":  # three clicks in the time of two pulses, on their own pitch
        other = click(2489, vol * 0.55)
        for i in range(total * 3 // 2):
            mix_in(out, round(i * spb * 2 / 3), other)
    return out


def countin_length():
    pulses, seconds, _, _ = meter()
    return pulses * seconds


def render_countin():
    pulses, seconds, _, strong = meter()
    out = array.array("h", bytes(2 * round(pulses * seconds * RATE)))
    for i in range(pulses):
        sound = click(2200 if i in strong else 1650, cfg["volume"])
        start = round(i * seconds * RATE)
        out[start:start + len(sound)] = sound
    return out


def stop_audio():
    if winsound:
        winsound.PlaySound(None, 0)


def start_audio(samples=None, loop=True):
    stop_audio()  # Windows holds the file while it plays
    if samples is None:
        samples = render()
    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(WAV, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())
    if winsound:
        winsound.PlaySound(WAV, winsound.SND_FILENAME | winsound.SND_ASYNC
                           | winsound.SND_NODEFAULT | (winsound.SND_LOOP if loop else 0))


# ---- views ---------------------------------------------------------------

def node(kind, **fields):
    return dict(type=kind, **{k: v for k, v in fields.items() if v is not None})


def button(id, label=None, **kw):
    return node("button", id=id, label=label, **kw)


def tempo_name(bpm):
    for limit, name in ((60, "Largo"), (76, "Adagio"), (108, "Andante"),
                        (120, "Moderato"), (168, "Allegro"), (200, "Presto")):
        if bpm < limit:
            return name
    return "Prestissimo"


def label(x, y, value, size, color="text", bold=False):
    return {"type": "text", "x": x, "y": y, "text": value, "size": size,
            "color": color, "anchor": "center", "bold": bold}


def mix(a, b, t):
    """Blend two #RRGGBB colors; fall back to the target if one is unreadable."""
    try:
        x, y = (bytes.fromhex(v.lstrip("#")[:6]) for v in (a, b))
        return "#%02X%02X%02X" % tuple(round(p + (q - p) * t) for p, q in zip(x, y))
    except (ValueError, AttributeError):
        return b


def color():
    return COLORS[cfg["color"]] or accent


def loading(elapsed):
    """(current bar, how much of it is loaded 0..1, click bounce 0..1)."""
    pulses, seconds, subs, _ = meter()
    count, within = divmod(elapsed / seconds, 1)
    places = offsets(subs)
    part = max(k for k, place in enumerate(places) if place <= within + 1e-9)
    since = (within - places[part]) * seconds
    until = places[part + 1] if part + 1 < subs else 1
    click_length = (until - places[part]) * seconds
    if cfg["style"] == "Flow":
        amount = (part + since / click_length) / subs
    else:
        ease = 1 - (1 - min(1.0, since / min(0.12, click_length))) ** 3
        amount = (part + ease) / subs
    bounce = min(1.0, since / 0.05) * math.exp(-max(0.0, since - 0.05) / 0.12)
    return int(count) % pulses, min(1.0, amount), bounce


def now_elapsed():
    """Seconds into the click track; None while stopped or still counting in."""
    elapsed = time.monotonic() - started
    return elapsed if running and elapsed >= 0 else None


def counting():
    """Which count-in click we are on (1, 2, ...), or None."""
    left = started - time.monotonic()
    if not running or left <= 0:
        return None
    pulses, seconds, _, _ = meter()
    return max(1, min(pulses, int((countin_length() - left) / seconds) + 1))


def arc(c, r, start, end, col, width):
    return {"type": "arc", "x": c, "y": c, "r": round(r, 2), "start": round(start, 2),
            "end": round(end, 2), "color": col, "width": round(width, 2)}


def ripple(c, r, stroke, start, end, col, strength, t):
    """A bar drawn in small pieces whose thickness rolls like a wave."""
    pieces = []
    at = start
    while at < end - 0.01:
        to = min(end, at + SLICE)
        swing = math.sin((at - start) * 0.16 - t * 11)
        width = stroke * (1 + strength * (0.6 + 0.4 * swing))
        pieces.append(arc(c, r, at, min(end, to + 0.6), col, width))
        at = to
    return pieces


def dial(size):
    """One bar per beat that loads up, swells and carries a single-color wave."""
    n, beat_length, _, groups = meter()
    c = size / 2
    r, stroke = c - size * 0.1, size * 0.052
    spans = segments(n, groups, 9, 24)
    base, strong = ("#484852", "#8C8C98") if dark else ("#D4D4DA", "#8C8C98")
    elapsed = now_elapsed()
    current, amount, bounce = loading(elapsed) if elapsed is not None else (None, 0.0, 0.0)
    shapes, lit = [], []
    for i, (start, end) in enumerate(spans):
        shapes.append(arc(c, r, start, end,
                          strong if i in groups and cfg["accent"] else base, stroke))
        if elapsed is None:
            continue
        since_beat = elapsed % beat_length
        if i == current:
            fill, fade, kick = amount, 1.0, bounce
            if cfg["style"] == "Pop":
                fill = 1.0
        elif i == (current - 1) % n and elapsed >= beat_length:
            fill, fade, kick = 1.0, max(0.0, 1 - since_beat / 0.25) ** 2, 0.0
        else:
            continue
        if fill <= 0 or fade <= 0:
            continue
        col = mix(base, color(), fade)
        to = start + (end - start) * fill
        if cfg["style"] == "Pop":
            lit.append(arc(c, r, start, to, col, stroke * (1 + fade * (0.6 + 0.4 * kick))))
        else:
            lit += ripple(c, r, stroke, start, to, col, fade * (0.5 + 0.45 * kick), elapsed)
    shapes += lit
    count = counting()
    shapes += [label(c, c - size * 0.05, str(count or cfg["bpm"]), size * 0.27,
                     color() if count else "text", True),
               label(c, c + size * 0.14, "BPM", size * 0.075, "dim"),
               label(c, c + size * 0.25,
                     "%s  %s" % (cfg["odd"], ODD_HINT[cfg["odd"]]) if ODD[cfg["odd"]]
                     else tempo_name(cfg["bpm"]), size * 0.075, color())]
    # keys=True: while the page is shown, this canvas receives key presses
    return node("canvas", width=size, height=size, shapes=shapes, id="dial", keys=True)


def play_button(**kw):
    return button("toggle", icon="stop" if running else "play", primary=True, **kw)


def round_play():
    return button("toggle", icon="stop" if running else "play")


# 104x104 tile: where the ring's middle and the two corner signs sit
BIG_RING, BIG_SIGNS = (52, 48), ((11, 92), (93, 92))


def mini_ring(size):
    """Beat bars in a ring around a play/stop symbol. Fills the whole 1x1 tile;
    the 2x2 tile adds the tempo and minus/plus in the lower corners."""
    big = size > 44
    cx, cy = BIG_RING if big else (size / 2, size / 2)
    n, _, _, groups = meter()
    r, stroke = (40, 5) if big else (size / 2 - 4, 3)
    spans = segments(n, groups, 14, 28)
    base, strong = ("#484852", "#8C8C98") if dark else ("#D4D4DA", "#8C8C98")
    elapsed = now_elapsed()
    current, amount, bounce = loading(elapsed) if elapsed is not None else (None, 0.0, 0.0)
    shapes = []

    def bar(start, end, col, width):
        piece = arc(0, r, start, end, col, width)
        piece.update(x=cx, y=cy)
        shapes.append(piece)

    for i, (start, end) in enumerate(spans):
        bar(start, end, strong if i in groups and cfg["accent"] else base, stroke)
        fill = 1.0 if cfg["style"] == "Pop" else amount
        if i == current and fill > 0:
            bar(start, start + (end - start) * fill, color(), stroke * (1 + 0.65 * bounce))
    y = cy
    shapes.append(play_sign(cx, y))
    if big:
        count = counting()
        shapes.append(label(cx, cy + 18, str(count or cfg["bpm"]), 11,
                            color() if count else "dim"))
        for (x, sy), sign in zip(BIG_SIGNS, ("-", "+")):
            shapes.append({"type": "line", "color": "faint", "width": 1.5,
                           "points": [[x - 6, sy], [x + 6, sy]]})
            if sign == "+":
                shapes.append({"type": "line", "color": "faint", "width": 1.5,
                               "points": [[x, sy - 6], [x, sy + 6]]})
    return node("canvas", width=size, height=size, shapes=shapes,
                id="big" if big else "mini")


def play_sign(cx, cy):
    """Play/stop as an outline only, centered on (cx, cy)."""
    if running:
        corners = [[cx - 5, cy - 5], [cx + 5, cy - 5], [cx + 5, cy + 5], [cx - 5, cy + 5]]
    else:
        corners = [[cx - 4, cy - 7], [cx + 8, cy], [cx - 4, cy + 7]]
    return {"type": "line", "color": "text", "width": 1.8, "points": corners, "closed": True}


def wide_tile():
    """2x1: symbol on the left; tempo and bars share its middle line (y=18)."""
    bars = mini_bars(64, 27)
    for bar in bars:
        bar["points"] = [[x + 36, y] for x, y in bar["points"]]
    return node("canvas", width=104, height=36, id="wide", shapes=[
        play_sign(16, 18),
        label(68, 12, str(counting() or cfg["bpm"]), 15,
              color() if running else "text", True)] + bars)


def mini_bars(width, y):
    """Small version of the ring for the tile: one bar per beat, loading per click."""
    n, _, _, groups = meter()
    gap = 4
    w = (width - gap * (n - 1)) / n
    elapsed = now_elapsed()
    current, amount, _ = loading(elapsed) if elapsed is not None else (None, 0.0, 0.0)
    base, strong = ("#484852", "#8C8C98") if dark else ("#D4D4DA", "#8C8C98")
    shapes = []
    for i in range(n):
        x = i * (w + gap)
        # lines are stroked around their path, so fill and track share one center
        shapes.append({"type": "line", "width": 4, "color": strong if i in groups and cfg["accent"] else base,
                       "points": [[round(x, 2), y], [round(x + w, 2), y]]})
        if i == current:
            fill = 1.0 if cfg["style"] == "Pop" else amount
            if fill > 0:
                shapes.append({"type": "line", "width": 6, "color": color(),
                               "points": [[round(x, 2), y], [round(x + max(2.0, w * fill), 2), y]]})
    return shapes


def readout(width, height):
    return node("canvas", width=width, height=height, shapes=[
        label(width / 2, height * 0.33, str(cfg["bpm"]), height * 0.5,
              "accent" if running else "text", True)
    ] + mini_bars(width, round(height * 0.8)))


def tile():
    # The readouts have no id, so clicking them opens the page.
    if tile_size == "small":
        view = mini_ring(44)  # 1x1: tiny ring with start/stop in the middle
    elif tile_size == "large":
        view = mini_ring(104)
    else:
        view = wide_tile()
    return node("column", align="center", justify="center", children=[view])


def setting(title, control, id=None):
    name = node("canvas", width=58, height=26, id=id, shapes=[
        {"type": "text", "x": 0, "y": 13, "text": title, "size": 12,
         "color": "dim", "anchor": "start"}])
    return node("row", gap=8, children=[name, control])


def chips(id, options, current):
    options = list(options)
    return node("chips", id=id, options=options, selected=options.index(current))


def beat_rows():
    """In 5/8 and 7/8 the pulses are fixed eighths, so the rows that do not apply are
    left out: nothing else can look selected at the same time."""
    odd = setting("Odd", chips("odd", ODD, cfg["odd"]))
    poly = setting("Poly", chips("poly", POLY, cfg["poly"]))
    if ODD[cfg["odd"]]:
        info = node("canvas", width=260, height=26, shapes=[
            {"type": "text", "x": 0, "y": 13, "anchor": "start", "size": 12, "color": "dim",
             "text": "%d eighths, grouped %s" % (ODD[cfg["odd"]][0], ODD_HINT[cfg["odd"]])}])
        click_row = setting("Click", node("chips", id="oddsub", options=SUB_NAMES,
                                          selected=SUBS.index(cfg["oddsub"])))
        return [odd, setting("Bar", info), click_row, poly]
    return [setting("Beats", node("chips", id="beats", options=[str(b) for b in BEATS],
                                  selected=BEATS.index(cfg["beats"]))),
            odd,
            setting("Click", node("chips", id="sub", options=SUB_NAMES,
                                  selected=SUBS.index(cfg["sub"]))),
            setting("Feel", chips("feel", FEELS, cfg["feel"])),
            poly]


def segments(n, groups, gap, wide):
    """(start, end) in degrees for each bar of a ring; odd meters get a wider break
    before every group, so that 3 + 2 can be seen."""
    if n == 1:
        return [(0, 360)]
    breaks = [wide if len(groups) > 1 and i in groups else gap for i in range(n)]
    size = (360 - sum(breaks)) / n
    out, at = [], breaks[0] / 2
    for i in range(n):
        out.append((at, at + size))
        at += size + breaks[(i + 1) % n]
    return out


def sound_rows():
    return [setting("Volume", node("slider", id="volume", value=cfg["volume"],
                                   min=0, max=1, step=0.05, width=260), id="reset:volume"),
            setting("Accent", node("toggle", id="accent", value=cfg["accent"],
                                   label="Stress first beat")),
            setting("Start", node("toggle", id="countin", value=cfg["countin"],
                                  label="Count in one bar")),
            setting("Color", chips("color", COLORS, cfg["color"])),
            setting("Style", chips("style", STYLES, cfg["style"]))]


def song_rows():
    rows = [node("input", id="song", value="", hint="Song name, then Enter to save", width=300)]
    for i, song in enumerate(cfg["songs"]):
        sig = song["odd"] if song["odd"] != "Off" else "%d/4" % song["beats"]
        rows.append(node("row", gap=6, children=[
            button("load:%d" % i, "%s  ·  %d  %s" % (song["name"], song["bpm"], sig), width=264),
            button("delete:%d" % i, icon="trash")]))
    return rows


def page():
    step = lambda d: button("step:%d" % d, "%+d" % d, width=54)
    rows = {"Beat": beat_rows, "Sound": sound_rows, "Songs": song_rows}[tab]()
    settings = node("column", gap=6, children=[chips("tab", TABS, tab)] + rows)
    return node("column", gap=8, scroll=True, children=[
        node("row", gap=16, children=[dial(156), settings]),
        node("slider", id="bpm", value=cfg["bpm"], min=BPM_MIN, max=BPM_MAX, step=1, width=528),
        node("row", gap=8, children=[
            play_button(label="Stop" if running else "Start", width=140),
            step(-5), step(-1), step(1), step(5),
            button("tap", "Tap", icon="hand-tap", width=112)])])


def draw():
    with lock:
        send({"type": "tile", "view": tile()})
        send({"type": "page", "view": page()})
        send({"type": "active", "active": running})


# ---- control -------------------------------------------------------------

def cancel_countin():
    global countin_timer
    if countin_timer:
        countin_timer.cancel()
        countin_timer = None


def restart():
    global started
    cancel_countin()
    if running:
        start_audio()
        started = time.monotonic()
        wake.set()


def after_countin(mine):
    global countin_timer, started
    with lock:
        if countin_timer is not mine or not running:
            return  # stopped or changed in the meantime
        countin_timer = None
        start_audio()
        started = time.monotonic()
        wake.set()


def set_running(value):
    global running, started, countin_timer
    running = value
    cancel_countin()
    if not running:
        stop_audio()
        wake.set()
    elif cfg["countin"]:
        length = countin_length()
        start_audio(render_countin(), loop=False)
        started = time.monotonic() + length  # in the future while we count in
        countin_timer = threading.Timer(length, lambda: after_countin(mine))
        mine = countin_timer
        mine.daemon = True
        mine.start()
        wake.set()
    else:
        restart()


def beat_loop():
    sent_tile = sent_page = None
    while True:
        with lock:
            if running:
                view = tile()
                if view != sent_tile:  # nothing moving, nothing sent
                    send({"type": "tile", "view": view})
                    sent_tile = view
                if page_open:
                    view = page()
                    if view != sent_page:
                        send({"type": "page", "view": view})
                        sent_page = view
                delay = FRAME
            else:
                delay, sent_tile, sent_page = None, None, None
        wake.wait(delay)
        wake.clear()


def tap():
    now = time.monotonic()
    if taps and now - taps[-1] > 2.5:
        taps.clear()
    taps.append(now)
    del taps[:-6]
    if len(taps) > 1:
        average = (taps[-1] - taps[0]) / (len(taps) - 1)
        cfg["bpm"] = int(clamp(round(60 / average), BPM_MIN, BPM_MAX))
        return True
    return False


def save_song(name):
    name = name.strip()[:24]
    if not name:
        return
    song = dict(name=name, oddsub=cfg["oddsub"], **{k: cfg[k] for k in SONG_KEYS})
    others = [s for s in cfg["songs"] if s["name"].lower() != name.lower()]
    cfg["songs"] = ([song] + others)[:MAX_SONGS]


last_click = {}


def double_click(id):
    """True on the second click on the same thing within half a second."""
    now = time.monotonic()
    again = now - last_click.get(id, -10.0) <= 0.5
    last_click[id] = -10.0 if again else now
    return again


def on_event(msg):
    global tab
    id, kind, value = msg.get("id", ""), msg.get("kind"), msg.get("value")
    changed = True  # does the click track need rebuilding?
    if id == "reset:volume":  # double-click the label
        if not double_click(id):
            return
        cfg["volume"] = 0.7
    elif id == "dial" and kind == "click":  # double-click the ring: back to 100 BPM
        if not double_click(id):
            return
        cfg["bpm"] = 100
    elif id == "dial":
        if kind != "key":
            return
        key = value.get("key")
        if key == "Space":
            if not value.get("repeat"):
                set_running(not running)
                draw()
            return
        steps = {"Up": 1, "Down": -1, "Right": 5, "Left": -5}
        if key not in steps:
            return
        cfg["bpm"] = clamp(cfg["bpm"] + steps[key], BPM_MIN, BPM_MAX)
    elif id in ("mini", "big"):
        # ring tiles: the middle starts and stops, the corners of the big one
        # change the tempo, anywhere else opens the page
        x, y = value["x"], value["y"]
        middle = BIG_RING if id == "big" else (22, 22)
        step = 0
        if id == "big":
            for (sx, sy), delta in zip(BIG_SIGNS, (-1, 1)):
                if math.hypot(x - sx, y - sy) <= 14:
                    step = delta
        if step:
            cfg["bpm"] = clamp(cfg["bpm"] + step, BPM_MIN, BPM_MAX)
        else:
            if math.hypot(x - middle[0], y - middle[1]) <= (22 if id == "big" else 14):
                set_running(not running)
                draw()
            else:
                send({"type": "open_page"})
            return
    elif id == "wide":
        # 2x1 tile: the left part starts and stops, the rest opens the page
        if value["x"] <= 34:
            set_running(not running)
            draw()
        else:
            send({"type": "open_page"})
        return
    elif id == "toggle":
        set_running(not running)
        changed = False
    elif id.startswith("step:"):
        cfg["bpm"] = clamp(cfg["bpm"] + int(id[5:]), BPM_MIN, BPM_MAX)
    elif id == "tap":
        changed = tap()
    elif id in ("bpm", "volume"):
        if id == "bpm":
            cfg["bpm"] = int(clamp(round(float(value)), BPM_MIN, BPM_MAX))
        else:
            cfg["volume"] = clamp(float(value), 0.0, 1.0)
        changed = kind == "commit"  # no audio restarts while dragging
    elif id in ("beats", "sub"):
        index = value["index"] if isinstance(value, dict) else int(value)
        cfg[id] = (BEATS if id == "beats" else SUBS)[index]
        cfg["odd"] = "Off"  # picking a normal setting leaves the odd meter
        if cfg["sub"] == 1:  # swing needs something between the beats
            cfg["feel"] = "Straight"
    elif id == "oddsub":
        cfg["oddsub"] = SUBS[value["index"] if isinstance(value, dict) else int(value)]
    elif id in ("odd", "feel", "poly"):
        index = value["index"] if isinstance(value, dict) else int(value)
        cfg[id] = list({"odd": ODD, "feel": FEELS, "poly": POLY}[id])[index]
        if id == "feel" and cfg["feel"] != "Straight":
            cfg["odd"] = "Off"
            if cfg["sub"] == 1:
                cfg["sub"] = 2  # swing needs off-beats to move
        if id == "odd" and ODD[cfg["odd"]]:
            cfg["feel"] = "Straight"
    elif id == "tab":
        tab = TABS[value["index"] if isinstance(value, dict) else int(value)]
        changed = False
    elif id == "countin":
        cfg["countin"] = bool(value)
        changed = False
    elif id == "song":
        if kind != "submit":
            return
        save_song(str(value))
        changed = False
    elif id.startswith("load:"):
        index = int(id[5:])
        if not 0 <= index < len(cfg["songs"]):
            return
        cfg.update({k: cfg["songs"][index][k] for k in SONG_KEYS})
        cfg["oddsub"] = cfg["songs"][index].get("oddsub", 2)
    elif id.startswith("delete:"):
        del cfg["songs"][int(id[7:]):int(id[7:]) + 1]
        changed = False
    elif id == "color":
        index = value["index"] if isinstance(value, dict) else int(value)
        cfg["color"] = list(COLORS)[index]
        changed = False  # looks only, the click keeps running
    elif id == "style":
        index = value["index"] if isinstance(value, dict) else int(value)
        cfg["style"] = STYLES[index]
        changed = False
    elif id == "accent":
        cfg["accent"] = bool(value)
    else:
        return
    if changed:
        restart()
    save()
    draw()


def size_of(msg):
    """Pick the tile layout from the space Fenn reports, falling back to its name."""
    width, height = msg.get("width"), msg.get("height")
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        if height >= 80:
            return "large"
        return "small" if width < 80 else "wide"
    name = str(msg.get("size", "")).lower()
    return {"small": "small", "1x1": "small", "large": "large", "2x2": "large"}.get(name, "wide")


def main():
    global tile_size, page_open, accent, dark
    load()
    threading.Thread(target=beat_loop, daemon=True).start()
    draw()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
            kind = msg.get("type")
            with lock:
                if kind == "event":
                    on_event(msg)
                elif kind == "layout" and msg.get("target") == "tile":
                    tile_size = size_of(msg)
                    # goes to fenn.log: what Fenn really reported for this tile
                    print("metronome: layout %s -> %s" % (json.dumps(msg), tile_size),
                          file=sys.stderr, flush=True)
                    draw()
                elif kind in ("hello", "theme"):
                    theme = msg.get("theme", {}) if kind == "hello" else msg
                    accent = theme.get("accent", accent)
                    dark = theme.get("dark", dark)
                    draw()
                elif kind in ("page_open", "page_close"):
                    page_open = kind == "page_open"
                    wake.set()
                    draw()
                elif kind == "shutdown":
                    break
        except Exception as error:  # keep running; stderr goes to fenn.log
            print("metronome: %r" % error, file=sys.stderr, flush=True)
    cancel_countin()
    stop_audio()
    save()


if __name__ == "__main__":
    main()
