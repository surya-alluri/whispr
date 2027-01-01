# whispr-core test results (1 Jan 2027)

Native core of **Whispr** (renamed from Whispr by Surya; folder still `whispr/`
until integration renames it). Source `src/whispr-core.c`, binary
`bin/whispr-core`, env var `WHISPR_DICTIONARY`.

All speech in these tests is synthetic (TTS). No human was recorded, and the
generated test audio was deleted after the run; only this summary and
`drive_core.py` remain.

## Build

- Upstream: `cd ../upstream && ~/.cargo/bin/cargo build --release --features c-api`
  (cargo 1.101.0, generic x86-64 target, no `target-cpu=native`; TinyASR
  runtime-detects AVX2/AVX-512 in its kernels, so the Pentium 4415U uses the
  AVX2 path). Build time **32.1 s**. `libtinyasr.a` = **29,528,648 bytes**.
- Core: `gcc -O2 -Wall -Wextra -static -I../upstream/include -o bin/whispr-core
  src/whispr-core.c ../upstream/target/release/libtinyasr.a -lm -lpthread -ldl`,
  then `strip`. No warnings. Binary = **3,155,448 bytes**, sha256
  `20eb1038c588c27ac99ecefc96c88aa5ce5a0ef2829660d767111159b015c7c1`.
- **Fully static** (`ldd`: "not a dynamic executable"), so there is no glibc
  version risk on Mint. (A dynamic build also worked: 6,676,032 bytes, linked
  only libm/libgcc_s/libc, but referenced weak `GLIBC_2.39` symbols from Rust
  std — VM glibc is 2.39, Mint's is unconfirmed, hence static.) Static-link
  warnings about `getaddrinfo`/`getpwuid_r` come from unused Rust std paths;
  whispr-core itself has no network code and never saves audio.

## Models (Hugging Face `TelegramMessenger/TinyASR`, all version 10)

Downloaded to `models/`, gunzipped alongside the `.gz` files.

| file | .gz bytes | unpacked bytes | sha256 of .gz |
|---|---|---|---|
| en-ru-uk.tzf | 33,400,935 | 38,257,705 | `5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53` |
| hi-mr-ur.tzf | 31,845,582 | 42,916,681 | `e3e961db0dfb0fc7508b70015280a1e7aae97d5a458840ca08b7d475e59a94ed` |
| ta-te-kn-ml.tzf | 38,749,394 | 43,324,246 | `650a602c38c3472f0edc7aed79419fa059dc1b8887dc2e49e2333503add04853` |
| tinylid.bin | 3,877,996 | 4,443,098 | `40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876` |
| silero_vad.onnx | 1,936,861 | 2,204,103 | `4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13` |
| tinypar.tpar | 714,826 | 809,036 | `cc84c450dd4e4fd84932e09f1e4154cced22ce2026a2e949d26ceeca072a4d50` |

Pack languages verified by probe: en-ru-uk = `en ru uk` (chunk 320 ms),
hi-mr-ur = `hi hi-Deva mr mr-Deva ur` (chunk 640 ms),
ta-te-kn-ml = `ta te kn ml` (chunk 320 ms). Library version 10.

## Protocol (as implemented and tested)

stdin frames `[1 byte type][uint32 LE length][payload]`:
`S` start (payload `auto|te|hi|en`), `A` audio (s16le 16 kHz mono),
`E` end, `Q` quit. stdout JSON lines, flushed: `ready`,
`lang {lang,p}` (p=1.0 for manual choice), `partial {text}` (full current
text = committed + open + tail, replace semantics, emitted on change, never
empty), `final {text}` after `E`, `error {message}`.

One pack cached, swapped (old freed) on language change; `tinyasr_set_threads(m,2)`;
`tinypar.tpar` loaded via `tinyasr_set_para_file` when present; dictionary from
`$WHISPR_DICTIONARY` else `models/../dictionary.txt` via
`tinyasr_session_set_context(s, text, NULL, NULL, 0)` (smoke-tested, no crash;
biasing effect not measured). Words joined with a space unless `"join":true`;
commit appends, partial replaces open+tail, replace replaces all.

Auto mode is two-stage (upstream INTEGRATION.md warns not to trust the first
seconds): buffer, tinylid over `te,hi,en` at 2.5 s and accept only if
p ≥ 0.75; otherwise keep buffering and re-check at 5 s, best guess if p ≥ 0.4;
`E` decides on whatever is buffered; no speech / p < 0.4 → fallback `en`.
Buffered audio is replayed into the session, then streaming is live. This
mattered: single-shot 2.5 s detection misread the Hindi sample as Telugu
(p=0.54); the 5 s re-check got Hindi p=0.84.

## Transcription tests (one daemon process, unpaced feed unless noted)

TTS: English = ffmpeg flite `slt`; Hindi = Piper `hi_IN-pratham-medium`;
Telugu = Piper `te_IN-maya-medium`. (espeak-ng hi/te voices were tried first
and are too robotic — Telugu came back as English-like gibberish; that is a
TTS artifact, not a core bug. Piper samples below are near-perfect.)

| test | audio | lang event | partials | final transcript |
|---|---|---|---|---|
| en manual | 7.69 s | en p=1.0 | 18 | "Hello, this is a test of offline dictation on my computer, the quick brown fox jumps over the lazy dog..." |
| en manual, cached pack | 5.02 s | en p=1.0 | 13 | "Hello, this is a test of offline dictation on my computer today." |
| hi manual | 6.69 s | hi p=1.0 | 14 | "नमस्ते, मेरा नाम सूर्या है, मैं हिंदी में बात कर रहा हूँ, आज का दिन बहुत अच्छा है।" (spoken exactly this; only punctuation differs) |
| te manual | 7.44 s | te p=1.0 | 12 | "నమస్కారం నా పేరు సూర్య నేను తెలుగులో మాట్లాడుతున్నాను ఈరోజు చాలా బాగుంది।" (spoken exactly this; ఈ రోజు joined as ఈరోజు) |
| auto en | 7.69 s | **en p=0.902** @2.5 s | 17 | same as en manual |
| auto te | 7.44 s | **te p=0.949** @5 s re-check | 14 | same as te manual |
| auto hi | 6.69 s | **hi p=0.845** @5 s re-check | 16 | same as hi manual |
| auto silence | 1.00 s | en p=0.0 (fallback) | 0 | "" |

Partials show the expected click-to-talk behaviour: a first guess that
self-corrects as more audio arrives (e.g. "...the lazy dog" arriving via
"the laser" → "the lazy dog").

## Performance (VM: 4 cores, AVX-512 capable — Mint Pentium will be slower)

- Model load (start → `lang` event, warm page cache): first pack 0.39–0.90 s
  across runs; pack swap 0.32–1.04 s; same-pack repeat **0.001 s** (cached).
- Unpaced total (load + feed + finish) RTF: en 0.39–0.58, hi 0.48–0.53,
  te 0.78–0.86. Telugu is the slowest pack.
- Paced (real-time feed) 5.02 s English: **end → final latency 0.29–0.39 s**.
  (Unpaced end→final looks larger, 1.1–2.2 s, because the driver queues
  audio in the pipe ahead of processing; paced is the dictation-realistic
  number.)
- RSS: ~74–76 MiB with one pack loaded; ~86–101 MiB peak observed after
  pack swaps + tinylid loaded (allocator retention). Well within Mint's
  ~3.7 GiB, but the daemon is not tiny.

## Edge cases verified

Audio before start, unsupported language, unknown frame type, end without
start → `error` events, daemon stays alive. Missing models dir → `error`
("failed to load model pack en-ru-uk.tzf: vad file: cannot read"), clean
quit. No args / bad args → usage on stderr, exit 2. EOF on stdin → `ready`
then clean exit 0. `Q` → exit 0.

## Not tested / caveats

- Real human speech, microphone capture, and performance on the actual Mint
  Pentium 4415U (all numbers above are VM numbers; expect slower, especially
  Telugu).
- Dictionary biasing effect on accuracy (only that it loads and runs).
- Long dictation (>30 s), paragraph formatting via tinypar on long text
  (replace event path is implemented but short samples don't trigger it),
  Tanglish/Hinglish/Roman-script output.
- Trailing "..." can appear in finals when the last sentence is left open
  (upstream end-of-turn behaviour), seen in the English fox sample.
