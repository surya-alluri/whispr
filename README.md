# Whispr

**Whispr — offline voice typing for Indian languages on Linux.**

*Not affiliated with Wispr Flow or OpenAI Whisper.*

Click the microphone — or press a hotkey — speak in Telugu, Hindi, or
English, watch the words appear and correct themselves live in a small
floating pill, and stop: the final text is typed straight into the app
you were using. Everything runs on your own machine. No cloud, no
account, no subscription, no audio ever leaves the device.

> Whispr is built on [TinyASR](https://github.com/dkaraush/tinyasr), the
> open-source on-device speech recognition engine from Telegram.

## Features

- **Push-to-talk pill** — a small always-on-top floating window that
  never steals keyboard focus from the app you are dictating into.
- **Live, self-correcting partials** — a first transcript appears as you
  speak and is visibly refined by a second pass, so you can see it
  converge instead of waiting for a spinner.
- **Types into any app** — browser, editor, chat, document: the final
  text is typed once into the previously focused window.
- **Auto language detection** with a manual lock (Auto / Telugu / Hindi /
  English), remembered between runs.
- **Global hotkey** — **F9** toggles dictation from anywhere
  (Ctrl+Alt+Space as backup), via xbindkeys.
- **Fully offline** — models run locally; dictation works with Wi-Fi off.
- **Lightweight** — designed to run comfortably on modest hardware
  alongside your normal desktop.

## Languages

| Language | Status |
|---|---|
| Telugu (తెలుగు) | Supported — auto-detected or selectable |
| Hindi (हिन्दी) | Supported — auto-detected or selectable |
| English | Supported — auto-detected or selectable |

The downloaded speech packs also contain Tamil, Kannada, Malayalam,
Marathi, and Urdu models. Exposing them in the pill is planned, along
with additional Indian-language packs (such as Bengali, Gujarati,
Punjabi, Odia, and Assamese) that TinyASR already publishes.

## Install — one click (Linux Mint / Ubuntu / Debian)

**[⬇ Download Whispr v0.1.0 (.deb)](https://github.com/surya-alluri/whispr/releases/download/v0.1.0/whispr_0.1.0_amd64.deb)**
— double-click the downloaded file, click Install, done.
Speech models are included; no terminal, no extra downloads.
Then launch **Whispr** from your menu and press **F9** to dictate.

Prefer no install? **[⬇ AppImage](https://github.com/surya-alluri/whispr/releases/download/v0.1.0/Whispr-0.1.0-x86_64.AppImage)**
— make it executable and double-click. (Needs Python 3 GTK bindings,
preinstalled on Mint: `python3-gi`, `gir1.2-gtk-3.0`, plus `xdotool`,
`xclip`, `xbindkeys`.)

### Install from source (developers)

Requirements: Python 3 with GTK 3 bindings (`python3-gi`,
`gir1.2-gtk-3.0` — preinstalled on Mint), PulseAudio/PipeWire `parec`
(or ALSA `arecord`), and the `whispr-core` binary built from `src/`.

```bash
git clone https://github.com/surya-alluri/whispr.git
cd whispr
./scripts/download-models.sh   # speech models, one time
./scripts/install.sh           # app + Desktop launcher + F9 hotkey
```

The installer is idempotent — re-running it updates the copy and keeps
your existing shortcuts untouched.

## Use

1. Launch **Whispr** from your menu / Desktop icon (or run `whispr`). A small pill appears
   at the bottom centre of the screen.
2. Click into the app and text field where the words should go.
3. Click **🎙 Start dictation** in the pill, or press **F9**,
   and speak. The pill turns red — *Listening… click to stop* — and the
   live transcript appears as you talk.
4. Click again (or press the hotkey again) to stop. After a brief
   second-pass correction, the final text is typed into your app.
5. Pick **Auto / Telugu / Hindi / English** in the pill if you want to
   lock the language instead of detecting it. **Copy** puts the last
   transcript on the clipboard if automatic typing ever fails.

Tips: speak one language per dictation, in natural sentences, at a
normal pace, reasonably close to the microphone.

## Privacy

- **Offline by design.** Speech recognition runs entirely on-device
  with TinyASR. Whispr makes no network requests while dictating; the
  only download is the one-time model fetch in
  `scripts/download-models.sh`.
- **Push-to-talk only.** The microphone is opened only after you click
  or press the hotkey, only while the pill visibly shows the red
  *Listening* state, and is closed the moment you stop. There is no
  wake word and no background listening.
- **No audio saved.** Microphone audio is streamed through a pipe to
  the recognition core and discarded. Nothing is recorded to disk.
- **No telemetry.** No analytics, no accounts, no tracking. The only
  file Whispr writes is `~/.config/whispr/config.json`, which remembers
  your language choice.
- **Clipboard respected.** When final text is pasted (used for
  Telugu/Hindi script, which synthetic keystrokes cannot type reliably),
  your previous clipboard contents are restored afterwards.

## Honest limits

- **Accuracy varies by language.** English and Hindi are the strongest.
  Telugu is currently the weakest of the three — around **21% word
  error rate** in upstream TinyASR benchmarks — so expect to fix roughly
  one word in five, more with background noise, far-field microphones,
  or heavy code-switching. Short, clear sentences do much better.
- **One language per dictation.** Mixing Telugu and English mid-sentence
  (Tanglish/Hinglish) is not handled well yet; pick the dominant
  language or use Auto and keep each dictation in one language.
- **Linux X11 typing.** Automatic typing uses `xdotool`/`xclip`, so it
  targets X11 sessions such as Linux Mint Cinnamon. On Wayland, typing
  into other apps is restricted by design and the Copy button is the
  fallback.
- **Prototype.** Whispr is an early prototype: expect rough edges, and
  please report what breaks.

## How it works

```
microphone ──parec/arecord──▶ whispr.py (GTK 3 pill)
                                   │  framed PCM over a pipe
                                   ▼
                              whispr-core ── TinyASR models (local)
                                   │  JSON lines: partial / final
                                   ▼
                     pill shows live partials, then types the
                     final text into your app with xdotool/xclip
```

TinyASR streams a first-pass transcript while you speak; when you stop,
it re-decodes the utterance with more context (the second pass), which
is why the text in the pill visibly corrects itself before the final
version is typed. Language identification and punctuation come from
TinyASR's companion on-device models; voice activity detection uses
Silero VAD. The pill and the core communicate over a simple framed
protocol on stdin/stdout — see the header of `app/whispr.py`.

## Credits

- [TinyASR](https://github.com/TelegramMessenger/TinyASR) by Telegram /
  dkaraush — the on-device speech recognition engine and models,
  Apache-2.0. Models are hosted on
  [Hugging Face](https://huggingface.co/TelegramMessenger/TinyASR).
- [Silero VAD](https://github.com/snakers4/silero-vad) — voice activity
  detection, MIT.
- Made by Surya Alluri.

## Licence

Apache-2.0 — see [LICENSE](LICENSE). TinyASR and its models are also
Apache-2.0; Silero VAD is MIT.
