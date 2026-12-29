# Lawn Mower

*Because it gets clips.*

Local stream clipping for OBS and Twitch. While you stream it watches your chat and mic,
saves OBS Replay Buffer clips at the good moments, and afterwards lets you review them and
turn the keepers into captioned verticals. Everything runs on your own machine.

Copyright © 2026 GryphonHeart LLC. All rights reserved.

If you want to support you can at https://ko-fi.com/kestrel_macknight

Questions? Ask them at Kestrel_MacKnight@koda.fyi

## The app

`Lawn Mower.exe` (or `python lawnmower.py`) opens one window with four tabs:

- **Live**: whether OBS, chat and the Replay Buffer are ready, a live mic meter and chat
  meter with the level a clip needs, **Clip now** and **Pause clipping** buttons, and a feed
  of what the clipper is doing.
- **Clips**: review what it caught. Keep (K) or delete (D); deleted clips go to the Recycle
  Bin. Keeping a clip makes an `.srt` and a 1080×1920 vertical with burned-in captions.
  To trim, drag the purple ends of the bar under the video, or press I and O at the playhead
  (P plays just the trimmed part). Keep makes the cut, frame-accurate, to the clip and its
  vertical recording, and the untrimmed files go to the Recycle Bin. The Twitch clip follows
  the trim too. To trim a kept clip again, put it back to review first.
  Captions are ready before you keep a clip: they're drawn over the video the way they'll be
  burned in, and listed line by line under it. Fix a word by typing over it (Enter saves and
  moves to the next line; an empty line removes it), and click a line's time to hear it. Drag
  the captions up or down on the video, or change their size, words per line, ALL CAPS and
  highlight color, for that clip only (Settings holds the defaults). If a kept clip's captions
  change, "Update the vertical" makes it again.
- **History**: one entry per stream, charting how close your mic and chat came to a clip in
  each 15 minutes, with tuning tips that link straight to the setting to change.
- **Settings**: OBS connection, clipping, mic, chat, Twitch and caption options. Saving writes
  `config.toml` (keeping its comments) and takes effect right away. The mic and chat sections
  show a live meter with the clip line for the values you're trying. The OBS section has a Test
  connection button and the setup steps below.

**Twitch.** Connect Twitch in Settings (you approve a code on twitch.tv once). Lawn Mower then
drops a marker on your VOD at every clip, and when you keep a clip it makes a Twitch clip from
the VOD at that marker, with your title (5 to 60 seconds, the end of your local clip). Markers
need "Store past broadcasts" on (Creator Dashboard → Settings → Stream). Twitch clips are
public. Lawn Mower signs in as its own Twitch application, registered to GryphonHeart LLC. There is
no Client ID or secret to set up.

Closing the window leaves Lawn Mower running in the tray; right-click the mower to clip,
pause or quit. When a stream with clips ends, it brings up the Clips tab.

Launch options: `--tray` starts in the tray, `--clips` opens on the Clips tab, `--dry-run`
detects and logs without saving. The older launchers still work: `Auto Clipper.exe` starts
Lawn Mower in the tray (for a go-live button) and `Review Clips.exe` opens the Clips tab.

## Pieces

- **`lawnmower.py`**: the window, tray icon and local server behind them.
- **`autoclipper.py`**: the clipping engine. It saves a clip when chat spikes (compared with
  your normal chat rate, with hype words like LUL/KEKW/💀 counting double), when your mic gets
  much louder than your normal talking level, or when someone types `!clip`. Clips go to an
  `Auto Clips` folder next to OBS's recordings, and `clips.jsonl` there records why each one
  was made, the stream timestamp and the chat around it. Every 15 minutes while live it logs
  how close chat and the mic came to a clip (also kept in `history.jsonl`).
- **`twitch.py`**: Twitch sign-in (token encrypted with Windows DPAPI in `twitch-token.dat`),
  VOD markers and clips from the VOD.
- **`settings.py`** and **`history.py`**: the Settings tab's fields and `config.toml` writer, and
  the History tab's streams and tips.
- **`review.py`**: the clip list, Keep/Delete decisions (in `review.json` next to the clips)
  and the background captions + vertical jobs.
- **`shorts.py`**: captions (local Whisper via faster-whisper, on the GPU when available) and
  vertical rendering with ffmpeg. Also usable by hand: `python shorts.py clip.mp4`.
- **`tools/make_icon.py`**: draws the icon in `assets/`.

With the Vertical Mirror OBS plugin's vertical replay buffer turned on, every clip is also
saved from the vertical canvas, and that is used for the vertical version. Without it, the
vertical is a center crop of the horizontal clip.

## Setup

You need Windows 10 or 11, OBS 28 or newer, and Python 3.11 or newer (python.org; check
"Add python.exe to PATH" when installing).

1. Download this repository (Code → Download ZIP, or `git clone`) to a folder of your own.
2. In a terminal in that folder: `pip install -r requirements.txt`
3. Install ffmpeg, for trimming, captions and verticals: `winget install Gyan.FFmpeg`
4. *Optional:* `.\build-launchers.ps1` builds `Lawn Mower.exe`, so you can start it with a
   double-click instead of `pythonw lawnmower.py`.
5. Start Lawn Mower. The first time, it makes `config.toml` from `config.example.toml` and
   opens on the Live tab with a **Finish setting up** list: connect OBS, turn on the Replay
   Buffer, add your Twitch channel, pick your mic, and the optional extras (Twitch sign-in,
   captions). Each item has a button that takes you to the fix, and the list goes away once
   everything needed is done.

Captions run Whisper on your own PC. They are much faster on an NVIDIA graphics card; without
one they still work, slowly, on the CPU. The first caption downloads the speech model (about
1.6 GB) once.

## Connecting OBS, step by step

Lawn Mower talks to OBS through OBS's built-in WebSocket server. The same steps are in
Settings → OBS.

1. **Use OBS 28 or newer.** The WebSocket server is built in. Help → About shows your version.
2. **Turn on the WebSocket server.** In OBS, open Tools → WebSocket Server Settings. Check
   *Enable WebSocket server*. Leave the port at 4455 and *Enable Authentication* checked, then
   click Apply.
3. **Copy the password.** In the same window, click *Show Connect Info* and copy the Server
   Password. If OBS runs on a different PC, note its Server IP too.
4. **Paste it into Lawn Mower.** In Settings → OBS, paste it into *OBS WebSocket password*. On
   this PC, leave the address as `ws://127.0.0.1:4455`; on another PC, use
   `ws://<Server IP>:4455`. Click *Test connection*, then Save. The OBS light at the top turns
   green.
5. **Turn on the Replay Buffer.** Clips come from it. In OBS, open Settings → Output → Replay
   Buffer, check *Enable Replay Buffer* and set *Maximum Replay Time* to 60–90 seconds. Lawn
   Mower starts it when you go live and stops it afterwards (Settings → Clipping).
6. **Pick your mic.** In Settings → Mic, choose the OBS audio source that's your microphone,
   then talk: the meter there should move.
7. *Optional:* give *Save Replay* a hotkey in OBS (Settings → Hotkeys). Clips you save with it
   land in Lawn Mower too.
8. *Optional:* connect Twitch in Settings → Twitch for VOD markers and Twitch clips.

After that, start OBS and Lawn Mower in any order; Lawn Mower connects whenever OBS is open.
If it can't, the Live tab says why (OBS not running, wrong password, nothing at that address)
and its *Set up OBS* button opens these steps.

The password is saved in `config.toml` on your PC. Lawn Mower's window never receives it back,
and its local server only answers Lawn Mower's own window, not web pages in your browser.

## Tuning

The Live tab shows the mic and chat levels against what a clip needs, Settings previews the
clip line as you move the sliders, and History says after each stream what to change. For a text version,
`python autoclipper.py --tune --dry-run` prints the same numbers each second (close Lawn
Mower first; only one clipper runs at a time). Adjust the thresholds in `config.toml`.
