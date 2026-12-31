# Instrument Tuner

Plays reference tones so you can tune by ear (it does not listen to the microphone).
Guitar, Drop D, half step down, bass, ukulele, violin and all twelve notes.
A drawing of the strings shows which one is sounding; click a string to hear it.
Tone: Pluck, Soft or Warm. Volume, A4 from 430 to 450 Hz (double-click the "A4" label to reset to 440), automatic stop.

Keys on the open page: Space play/stop, Left/Right previous/next note.
Needs: Windows, Python 3.8+ on PATH. No packages, no internet.
Data: settings.json and the generated tone.wav are stored in FENN_DATA_DIR.
Install: copy the `instrument-tuner` folder to `%APPDATA%\Fenn\plugins\`.

Very low bass notes are hard to hear on small speakers; try the Warm tone.

## Real instrument tones
Turn on "Real instrument tones" on the plugin page to hear recorded guitar, bass and violin
(ukulele uses a nylon-string guitar). Recordings: see CREDITS.txt (CC BY 3.0).

## Tune with mic
On the plugin page choose "Tune with mic", play one string and follow the needle. It aims at the
nearest string of the chosen tuning ("All" shows any note). The microphone is only on while you
listen, nothing is recorded or stored, and it switches off after 3 minutes of silence.
