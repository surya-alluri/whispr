#!/usr/bin/env python3
"""Whispr — offline push-to-talk dictation pill for Linux (GTK 3).

Whispr is a small always-on-top floating pill. Click the microphone (or press
the global hotkey) to start dictating, click again to stop. While you speak,
live partial text appears in the pill and corrects itself; when you stop,
the final text is typed once into the application you were using.

Everything runs locally: audio is streamed from ``parec``/``arecord`` to the
bundled ``whispr-core`` subprocess (TinyASR) over a pipe. Audio is never
written to disk, never sent over the network, and the microphone is only
open while the pill visibly shows the red recording state.

Core protocol (fixed):
    whispr-core --models DIR
    stdin  frames: [1 byte type][uint32 little-endian length][payload]
        'S' start, payload = language: "auto" | "te" | "hi" | "en"
        'A' audio, payload = raw s16le 16 kHz mono PCM
        'E' end of dictation
        'Q' quit
    stdout: one JSON object per line
        {"type": "ready"}
        {"type": "lang",    "lang": "te", "p": 0.93}
        {"type": "partial", "text": "<full current transcript>"}
        {"type": "final",   "text": "<final transcript>"}
        {"type": "error",   "message": "<what went wrong>"}

Focus / typing design
---------------------
The pill must never steal keyboard focus from the app being dictated into,
yet its buttons must stay clickable. On X11 these are separate things:
``Gtk.Window.set_accept_focus(False)`` only sets the window-manager focus
hint — pointer clicks are still delivered to the widgets. So the pill uses
``accept_focus=False`` + ``focus_on_map=False`` + utility type hint, and
avoids widgets that need keyboard focus (language choice is toggle buttons,
not a combo box; transcript is a label, not a text entry).

Belt and braces: Whispr also remembers the previously focused window
(``xdotool getactivewindow``) — captured at startup, by the ``--toggle``
client before it signals the running pill (at hotkey time focus is still in
the target app), and whenever recording starts. Before typing the final
text it reactivates that window (unless it is the pill itself). If a window
manager ever breaks clicking with ``accept_focus=False``, run with
``--focusable`` and the remembered-window path alone carries typing.

Typing: ASCII text goes through ``xdotool type --clearmodifiers``. Text
containing non-ASCII characters (Telugu/Hindi script) goes straight to the
clipboard-paste path, because ``xdotool type`` silently drops characters
that are not on the current keyboard layout while still exiting 0. The
paste path saves the previous clipboard, pastes with Ctrl+V, waits 300 ms,
and restores the previous clipboard. If both paths fail, the text stays in
the pill and the status line says so — use the Copy button.

Single instance / hotkey: the running pill listens on a Unix socket at
``$XDG_RUNTIME_DIR/whispr.sock``. ``whispr.py --toggle`` connects and sends
"toggle"; if no pill is running, ``--toggle`` starts one and begins
recording as soon as the core is ready. SIGUSR1 also toggles.
"""

import argparse
import fcntl
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk
except (ImportError, ValueError) as exc:  # pragma: no cover - Mint has GTK 3
    sys.stderr.write(
        "Whispr needs GTK 3 Python bindings (python3-gi / gir1.2-gtk-3.0): %s\n" % exc
    )
    raise SystemExit(1)

APP_NAME = "Whispr"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
INSTALL_ROOT = os.path.dirname(APP_DIR)
CORE_PATH = os.environ.get("WHISPR_CORE", os.path.join(INSTALL_ROOT, "bin", "whispr-core"))
MODELS_DIR = os.environ.get("WHISPR_MODELS", os.path.join(INSTALL_ROOT, "models"))

CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "whispr"
)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
SOCKET_PATH = os.path.join(RUNTIME_DIR, "whispr.sock")
LOCK_PATH = os.path.join(RUNTIME_DIR, "whispr.lock")

LANGUAGES = [
    ("auto", "Auto"),
    ("te", "Telugu"),
    ("hi", "Hindi"),
    ("en", "English"),
]
LANGUAGE_NAMES = {
    "auto": "Auto",
    "te": "Telugu",
    "hi": "Hindi",
    "en": "English",
    "ta": "Tamil",
    "kn": "Kannada",
    "ml": "Malayalam",
    "mr": "Marathi",
    "ur": "Urdu",
}

# 100 ms of s16le 16 kHz mono audio per 'A' frame: responsive partials
# without flooding the core with tiny writes.
AUDIO_CHUNK_BYTES = 16000 * 2 // 10
FINAL_TIMEOUT_SECONDS = 20


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_config(config):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp_path = CONFIG_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, CONFIG_PATH)
    except OSError:
        pass  # remembering the language is nice-to-have, never fatal


def active_window_id():
    """Return the X11 window id that currently has focus, or None."""
    if not shutil.which("xdotool"):
        return None
    try:
        out = subprocess.run(
            ["xdotool", "getactivewindow"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        wid = out.stdout.decode("ascii", "ignore").strip()
        return wid if wid.isdigit() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def send_socket_command(command):
    """Send one command to a running pill. Returns True if one answered."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(SOCKET_PATH)
            sock.sendall((command + "\n").encode("utf-8"))
            reply = sock.recv(64)
            return reply.startswith(b"ok")
    except OSError:
        return False


# --------------------------------------------------------------------------
# Typing the final text into the previously focused application
# --------------------------------------------------------------------------

def _clipboard_read():
    try:
        out = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _clipboard_write(data):
    """Put bytes on the clipboard. xclip forks and owns the selection."""
    try:
        proc = subprocess.Popen(
            ["xclip", "-selection", "clipboard", "-i"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.communicate(input=data, timeout=2)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def type_text_into_previous_app(text, previous_wid, own_wid):
    """Type *text* once into the previously focused app.

    Returns (ok, method_or_error). Runs in a worker thread.
    """
    if not shutil.which("xdotool"):
        return False, "xdotool is not installed — text left in the pill, use Copy"

    # Give focus back to the app the user was dictating into.
    if previous_wid and previous_wid != own_wid:
        try:
            subprocess.run(
                ["xdotool", "windowactivate", "--sync", previous_wid],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            time.sleep(0.12)  # let the window manager settle focus
        except (OSError, subprocess.TimeoutExpired):
            pass

    is_ascii = all(ord(ch) < 128 for ch in text)
    if is_ascii:
        try:
            result = subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", text],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if result.returncode == 0:
                return True, "typed"
        except (OSError, subprocess.TimeoutExpired):
            pass
        # fall through to clipboard paste

    if not shutil.which("xclip"):
        return False, "typing failed and xclip is not installed — use Copy"

    previous_clipboard = _clipboard_read()
    if not _clipboard_write(text.encode("utf-8")):
        return False, "could not set the clipboard — text left in the pill, use Copy"
    try:
        time.sleep(0.05)
        result = subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if result.returncode != 0:
            return False, "paste keystroke failed — text is on the clipboard"
    except (OSError, subprocess.TimeoutExpired):
        return False, "paste keystroke failed — text is on the clipboard"
    finally:
        # Give the target app time to read the selection, then put the
        # user's previous clipboard back.
        time.sleep(0.3)
        if previous_clipboard is not None:
            _clipboard_write(previous_clipboard)
    return True, "pasted"


# --------------------------------------------------------------------------
# The pill
# --------------------------------------------------------------------------

CSS = b"""
window.whispr {
    background-color: rgba(18, 18, 20, 0.96);
    border-radius: 22px;
    border: 1px solid rgba(255, 255, 255, 0.18);
    color: #f5f5f7;
}
label.whispr-title { font-weight: bold; font-size: 13px; color: #ffffff; }
label.whispr-status { font-size: 11px; color: #b9b9c2; }
label.whispr-partial { font-size: 15px; color: #ffffff; }
label.whispr-final { font-size: 13px; color: #d8f3dc; }
button.whispr-mic {
    background-image: none;
    background-color: #2c2c30;
    color: #ffffff;
    border: 1px solid rgba(255,255,255,0.25);
    border-radius: 999px;
    padding: 10px 18px;
    font-size: 15px;
    font-weight: bold;
}
button.whispr-mic:hover { background-color: #3a3a40; }
button.whispr-mic.recording {
    background-color: #c1121f;
    border-color: #ff5964;
    color: #ffffff;
}
button.whispr-lang {
    background-image: none;
    background-color: transparent;
    color: #b9b9c2;
    border: 1px solid rgba(255,255,255,0.18);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
}
button.whispr-lang:checked {
    background-color: #ffffff;
    color: #111113;
    font-weight: bold;
}
button.whispr-small {
    background-image: none;
    background-color: transparent;
    color: #d7d7de;
    border: 1px solid rgba(255,255,255,0.18);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
}
button.whispr-small:hover { background-color: rgba(255,255,255,0.12); }
"""


class WhisprPill(Gtk.Window):
    def __init__(self, autostart=False, focusable=False):
        super().__init__(title=APP_NAME)
        self.autostart = autostart
        self.config = load_config()
        language = self.config.get("language", "auto")
        self.language = language if language in LANGUAGE_NAMES else "auto"

        self.core = None
        self.core_ready = False
        self.core_lock = threading.Lock()
        self.recorder = None          # parec/arecord subprocess
        self.audio_thread = None
        self.recording = False
        self.finalizing = False
        self.stop_requested = threading.Event()
        self.typed_this_session = False
        self.final_text = ""
        self.previous_wid = active_window_id()
        self.final_timeout_id = None
        self.shutting_down = False
        self._lock_fd = None
        self._server_sock = None

        self._build_ui(focusable)
        self._acquire_single_instance()
        self._start_socket_server()
        self._install_signal_handlers()
        self.connect("destroy", self._on_destroy)
        self.connect("map-event", self._on_map)

        self.show_all()
        self._position_bottom_center()
        self._start_core()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self, focusable):
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_default_size(560, -1)
        # Never steal keyboard focus from the dictated-into app. Pointer
        # clicks still reach the buttons (see module docstring).
        self.set_accept_focus(bool(focusable))
        self.set_focus_on_map(bool(focusable))
        self.get_style_context().add_class("whispr")

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_margin_top(12)
        outer.set_margin_bottom(12)
        outer.set_margin_start(16)
        outer.set_margin_end(16)
        self.add(outer)

        # Header: title, language selector, hide/close.
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label(label="Whispr")
        title.get_style_context().add_class("whispr-title")
        header.pack_start(title, False, False, 0)

        self.lang_buttons = {}
        group = None
        for code, label in LANGUAGES:
            button = Gtk.RadioButton.new_with_label_from_widget(group, label)
            button.set_mode(False)  # draw as a toggle pill, not a radio dot
            button.get_style_context().add_class("whispr-lang")
            button.set_active(code == self.language)
            button.connect("toggled", self._on_language_toggled, code)
            if group is None:
                group = button
            self.lang_buttons[code] = button
            header.pack_start(button, False, False, 0)

        hide_button = Gtk.Button(label="Hide")
        hide_button.get_style_context().add_class("whispr-small")
        hide_button.connect("clicked", lambda _b: self.hide())
        header.pack_end(hide_button, False, False, 0)

        close_button = Gtk.Button(label="✕")
        close_button.get_style_context().add_class("whispr-small")
        close_button.set_tooltip_text("Quit Whispr")
        close_button.connect("clicked", lambda _b: self.close())
        header.pack_end(close_button, False, False, 0)
        outer.pack_start(header, False, False, 0)

        # Live partial transcript (replaced wholesale as the core corrects).
        self.partial_label = Gtk.Label(label="")
        self.partial_label.get_style_context().add_class("whispr-partial")
        self.partial_label.set_line_wrap(True)
        self.partial_label.set_max_width_chars(58)
        self.partial_label.set_xalign(0.0)
        self.partial_label.set_selectable(False)
        outer.pack_start(self.partial_label, False, False, 0)

        # Final transcript of the last dictation.
        self.final_label = Gtk.Label(label="")
        self.final_label.get_style_context().add_class("whispr-final")
        self.final_label.set_line_wrap(True)
        self.final_label.set_max_width_chars(58)
        self.final_label.set_xalign(0.0)
        self.final_label.set_selectable(False)
        outer.pack_start(self.final_label, False, False, 0)

        # Mic toggle + copy.
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.mic_button = Gtk.Button(label="🎙  Start dictation")
        self.mic_button.get_style_context().add_class("whispr-mic")
        self.mic_button.set_sensitive(False)  # until the core says "ready"
        self.mic_button.connect("clicked", lambda _b: self.toggle_recording())
        controls.pack_start(self.mic_button, True, True, 0)

        self.copy_button = Gtk.Button(label="Copy")
        self.copy_button.get_style_context().add_class("whispr-small")
        self.copy_button.set_sensitive(False)
        self.copy_button.connect("clicked", self._on_copy_clicked)
        controls.pack_start(self.copy_button, False, False, 0)
        outer.pack_start(controls, False, False, 0)

        self.status_label = Gtk.Label(label="Loading speech models…")
        self.status_label.get_style_context().add_class("whispr-status")
        self.status_label.set_line_wrap(True)
        self.status_label.set_max_width_chars(64)
        self.status_label.set_xalign(0.0)
        outer.pack_start(self.status_label, False, False, 0)

        # Drag the pill by its background/header.
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.connect("button-press-event", self._on_background_press)

    def _on_background_press(self, _widget, event):
        # Only drag when the press lands on the window itself, not a button.
        if event.button == 1 and event.window == self.get_window():
            self.begin_move_drag(event.button, int(event.x_root),
                                 int(event.y_root), event.time)
            return True
        return False

    def _on_map(self, _window, _event):
        self._position_bottom_center()
        return False

    def _position_bottom_center(self):
        display = Gdk.Display.get_default()
        if display is None:
            return
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return
        geometry = monitor.get_geometry()
        width, height = self.get_size()
        x = geometry.x + (geometry.width - width) // 2
        y = geometry.y + geometry.height - height - 48
        self.move(x, y)

    def _set_status(self, text):
        self.status_label.set_text(text)

    def _own_wid(self):
        window = self.get_window()
        return str(window.get_xid()) if window is not None else None

    def _remember_active_window(self, wid=None):
        candidate = wid or active_window_id()
        if candidate and candidate != self._own_wid():
            self.previous_wid = candidate

    # -- Single instance + control socket ----------------------------------

    def _acquire_single_instance(self):
        try:
            self._lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Another pill holds the lock; main() normally catches this via
            # the socket first. Keep running only if we got here by a race
            # and the socket is dead — the socket bind below arbitrates.
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _start_socket_server(self):
        try:
            if os.path.exists(SOCKET_PATH):
                os.unlink(SOCKET_PATH)  # stale: main() already probed it
            self._server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._server_sock.bind(SOCKET_PATH)
            os.chmod(SOCKET_PATH, 0o600)
            self._server_sock.listen(4)
        except OSError as exc:
            self._server_sock = None
            self._set_status("Hotkey socket unavailable (%s); click still works." % exc)
            return
        thread = threading.Thread(target=self._socket_loop, daemon=True)
        thread.start()

    def _socket_loop(self):
        while not self.shutting_down:
            try:
                conn, _addr = self._server_sock.accept()
            except OSError:
                return
            with conn:
                try:
                    data = conn.recv(256).decode("utf-8", "ignore").strip()
                except OSError:
                    continue
                parts = data.split()
                command = parts[0] if parts else ""
                wid = parts[1] if len(parts) > 1 else None
                if command in ("toggle", "show", "hide", "quit", "ping"):
                    conn.sendall(b"ok\n")
                    GLib.idle_add(self._handle_socket_command, command, wid)
                else:
                    conn.sendall(b"err\n")

    def _handle_socket_command(self, command, wid):
        if command == "toggle":
            self._remember_active_window(wid)
            self.show_all()
            self.present_without_focus()
            self.toggle_recording()
        elif command == "show":
            self._remember_active_window(wid)
            self.show_all()
            self.present_without_focus()
        elif command == "hide":
            self.hide()
        elif command == "quit":
            self.close()
        return False

    def present_without_focus(self):
        """Raise the pill without taking keyboard focus."""
        window = self.get_window()
        if window is not None:
            window.raise_()
        self._position_bottom_center()

    def _install_signal_handlers(self):
        try:
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1,
                                 self._on_sigusr1)
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM,
                                 self._on_sigterm)
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT,
                                 self._on_sigterm)
        except (AttributeError, ValueError):
            signal.signal(signal.SIGUSR1,
                          lambda *_a: GLib.idle_add(self.toggle_recording))

    def _on_sigusr1(self):
        self.show_all()
        self.present_without_focus()
        self.toggle_recording()
        return True  # keep the handler installed

    def _on_sigterm(self):
        self.close()
        return False

    # -- Core subprocess ----------------------------------------------------

    def _start_core(self):
        if self.core is not None and self.core.poll() is None:
            return
        self.core_ready = False
        self.mic_button.set_sensitive(False)
        if not os.path.isfile(CORE_PATH) or not os.access(CORE_PATH, os.X_OK):
            self._set_status(
                "Speech core not found at %s — build/install Whispr, then click to retry."
                % CORE_PATH
            )
            self.mic_button.set_sensitive(True)  # click retries
            return
        if not os.path.isdir(MODELS_DIR):
            self._set_status(
                "Models folder not found at %s — run scripts/download-models.sh, "
                "then click to retry." % MODELS_DIR
            )
            self.mic_button.set_sensitive(True)  # click retries
            return
        try:
            self.core = subprocess.Popen(
                [CORE_PATH, "--models", MODELS_DIR],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            self._set_status("Could not start speech core: %s — click to retry." % exc)
            self.mic_button.set_sensitive(True)  # click retries
            return
        self._set_status("Loading speech models…")
        threading.Thread(target=self._core_reader, args=(self.core,),
                         daemon=True).start()
        threading.Thread(target=self._core_stderr_reader, args=(self.core,),
                         daemon=True).start()

    def _core_stderr_reader(self, core):
        try:
            for line in core.stderr:
                sys.stderr.write("[whispr-core] %s" % line.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    def _core_reader(self, core):
        try:
            for raw in core.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                GLib.idle_add(self._handle_core_message, message)
        except (OSError, ValueError):
            pass
        GLib.idle_add(self._handle_core_exit, core)

    def _handle_core_exit(self, core):
        if core is not self.core or self.shutting_down:
            return False
        self.core = None
        self.core_ready = False
        was_recording = self.recording or self.finalizing
        self._stop_recorder_process()
        self.recording = False
        self.finalizing = False
        self._refresh_mic_button()
        self.mic_button.set_sensitive(True)  # click retries starting the core
        if was_recording:
            self._set_status("Speech core stopped unexpectedly — click to retry.")
        return False

    def _send_frame(self, frame_type, payload=b""):
        core = self.core
        if core is None or core.stdin is None:
            return False
        frame = frame_type + struct.pack("<I", len(payload)) + payload
        with self.core_lock:
            try:
                core.stdin.write(frame)
                core.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def _handle_core_message(self, message):
        kind = message.get("type")
        if kind == "ready":
            self.core_ready = True
            self.mic_button.set_sensitive(True)
            self._refresh_mic_button()
            self._set_status("Ready — click the microphone or press the hotkey.")
            if self.autostart:
                self.autostart = False
                self.start_recording()
        elif kind == "lang":
            lang = message.get("lang", "")
            name = LANGUAGE_NAMES.get(lang, lang or "unknown")
            probability = message.get("p")
            if isinstance(probability, (int, float)):
                self._set_status("Listening… detected %s (%d%%)."
                                 % (name, round(probability * 100)))
            else:
                self._set_status("Listening… detected %s." % name)
        elif kind == "partial":
            # Full current transcript: replace, never append, so the
            # core's self-corrections are what the user sees.
            self.partial_label.set_text(message.get("text", ""))
        elif kind == "final":
            self._handle_final(message.get("text", ""))
        elif kind == "error":
            self._set_status("Error: %s" % message.get("message", "unknown error"))
            if self.recording or self.finalizing:
                self._stop_recorder_process()
                self.recording = False
                self.finalizing = False
                self._refresh_mic_button()
        return False

    # -- Recording ----------------------------------------------------------

    def toggle_recording(self):
        if self.recording:
            self.stop_recording()
        elif not self.finalizing:
            self.start_recording()

    def start_recording(self):
        if self.recording or self.finalizing:
            return
        self._remember_active_window()
        if self.core is None or self.core.poll() is not None:
            self._start_core()
            if self.core is not None:
                # Start as soon as the freshly spawned core is ready.
                self.autostart = True
            return
        if not self.core_ready:
            self.autostart = True
            self._set_status("Loading speech models… will start when ready.")
            return

        self.partial_label.set_text("")
        self.final_label.set_text("")
        self.final_text = ""
        self.typed_this_session = False
        self.copy_button.set_sensitive(False)

        if not self._send_frame(b"S", self.language.encode("ascii")):
            self._set_status("Speech core is not responding — click to retry.")
            self.core = None
            self.core_ready = False
            return

        recorder = self._spawn_recorder()
        if recorder is None:
            self._send_frame(b"E")
            self._set_status(getattr(self, "_recorder_error", None) or
                "No microphone capture tool found (need parec or arecord).")
            return
        self.recorder = recorder
        self.stop_requested.clear()
        self.recording = True
        self._refresh_mic_button()
        self._set_status("Listening… click to stop.")
        self.audio_thread = threading.Thread(
            target=self._audio_pump, args=(recorder,), daemon=True
        )
        self.audio_thread.start()

    def _spawn_recorder(self):
        """Open the microphone. Only ever called while visibly recording."""
        self._recorder_error = None
        if shutil.which("parec"):
            command = [
                "parec",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=50",
                "--client-name=Whispr",
                "--stream-name=dictation",
            ]
            # Never record a monitor source (system audio): pick a real
            # microphone input, or refuse with a clear status.
            if shutil.which("pactl"):
                try:
                    out = subprocess.run(
                        ["pactl", "list", "short", "sources"],
                        capture_output=True, text=True, timeout=5,
                    ).stdout
                    mics = [ln.split()[1] for ln in out.splitlines()
                            if len(ln.split()) > 1
                            and not ln.split()[1].endswith(".monitor")]
                except Exception:
                    mics = []
                if not mics:
                    self._recorder_error = (
                        "No microphone found — mic is disabled on this "
                        "machine. Enable/revive the mic, then click again.")
                    return None
                command.append("--device=" + mics[0])
        elif shutil.which("arecord"):
            command = ["arecord", "-q", "-f", "S16_LE", "-r", "16000",
                       "-c", "1", "-t", "raw"]
        else:
            return None
        try:
            return subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None

    def _audio_pump(self, recorder):
        """Stream microphone PCM to the core as 'A' frames. Never to disk."""
        try:
            while True:
                chunk = recorder.stdout.read(AUDIO_CHUNK_BYTES)
                if not chunk:
                    break
                if not self._send_frame(b"A", chunk):
                    break
        except (OSError, ValueError):
            pass
        finally:
            try:
                recorder.stdout.close()
            except (OSError, ValueError):
                pass
            if self.stop_requested.is_set():
                # All captured audio is flushed; now end the dictation so
                # the core runs its second pass and emits "final".
                self._send_frame(b"E")
                GLib.idle_add(self._on_end_sent)
            elif not self.shutting_down:
                GLib.idle_add(self._on_recorder_died)

    def stop_recording(self):
        if not self.recording:
            return
        self.recording = False
        self.finalizing = True
        self._refresh_mic_button()
        self._set_status("Finishing…")
        self.stop_requested.set()
        self._stop_recorder_process()
        # The audio pump sends 'E' once the pipe drains. Safety net: if
        # no final arrives, recover instead of wedging in "Finishing…".
        self.final_timeout_id = GLib.timeout_add_seconds(
            FINAL_TIMEOUT_SECONDS, self._on_final_timeout
        )

    def _stop_recorder_process(self):
        recorder, self.recorder = self.recorder, None
        if recorder is not None and recorder.poll() is None:
            recorder.terminate()
            threading.Thread(target=self._reap_recorder, args=(recorder,),
                             daemon=True).start()

    @staticmethod
    def _reap_recorder(recorder):
        try:
            recorder.wait(timeout=2)
        except subprocess.TimeoutExpired:
            recorder.kill()
            recorder.wait(timeout=2)

    def _on_end_sent(self):
        return False  # final (or the timeout) drives the next state

    def _on_recorder_died(self):
        if self.recording:
            self.recording = False
            self.finalizing = True
            self.stop_requested.set()
            self._send_frame(b"E")
            self._refresh_mic_button()
            self._set_status("Microphone stream ended — finishing…")
        return False

    def _on_final_timeout(self):
        self.final_timeout_id = None
        if self.finalizing:
            self.finalizing = False
            self._refresh_mic_button()
            self._set_status("No final text from the core — please try again.")
        return False

    def _handle_final(self, text):
        if self.final_timeout_id is not None:
            GLib.source_remove(self.final_timeout_id)
            self.final_timeout_id = None
        self.recording = False
        self.finalizing = False
        self._stop_recorder_process()
        self._refresh_mic_button()

        text = (text or "").strip()
        self.final_text = text
        self.partial_label.set_text("")
        self.final_label.set_text(text)
        self.copy_button.set_sensitive(bool(text))

        if not text:
            self._set_status("Heard nothing — click and try again, a bit closer.")
            return
        if self.typed_this_session:
            return  # exactly one typing per dictation
        self.typed_this_session = True
        self._set_status("Typing into your app…")
        previous_wid, own_wid = self.previous_wid, self._own_wid()
        threading.Thread(
            target=self._type_final_worker,
            args=(text, previous_wid, own_wid),
            daemon=True,
        ).start()

    def _type_final_worker(self, text, previous_wid, own_wid):
        ok, detail = type_text_into_previous_app(text, previous_wid, own_wid)
        GLib.idle_add(self._on_typing_done, ok, detail)

    def _on_typing_done(self, ok, detail):
        if ok:
            self._set_status("Done (%s). Click or press the hotkey to dictate again."
                             % detail)
        else:
            self._set_status("Could not type automatically: %s." % detail)
        return False

    def _refresh_mic_button(self):
        context = self.mic_button.get_style_context()
        if self.recording:
            self.mic_button.set_label("●  Listening… click to stop")
            context.add_class("recording")
            self.mic_button.set_sensitive(True)
        elif self.finalizing:
            self.mic_button.set_label("Finishing…")
            context.remove_class("recording")
            self.mic_button.set_sensitive(False)
        else:
            self.mic_button.set_label("🎙  Start dictation")
            context.remove_class("recording")
            if self.core_ready or self.core is None:
                self.mic_button.set_sensitive(True)

    # -- Language / copy -----------------------------------------------------

    def _on_language_toggled(self, button, code):
        if not button.get_active():
            return
        self.language = code
        self.config["language"] = code
        save_config(self.config)
        if not self.recording:
            self._set_status("Language: %s. Click or press the hotkey to dictate."
                             % LANGUAGE_NAMES[code])

    def _on_copy_clicked(self, _button):
        text = self.final_text or self.partial_label.get_text()
        if not text:
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()
        self._set_status("Copied to clipboard.")

    # -- Shutdown ------------------------------------------------------------

    def _on_destroy(self, _window):
        self.shutdown()
        Gtk.main_quit()

    def shutdown(self):
        if self.shutting_down:
            return
        self.shutting_down = True
        self.stop_requested.set()
        self._stop_recorder_process()
        if self.core is not None and self.core.poll() is None:
            self._send_frame(b"Q")
            try:
                self.core.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.core.terminate()
                try:
                    self.core.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.core.kill()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        try:
            os.unlink(SOCKET_PATH)
        except OSError:
            pass
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="whispr.py",
        description="Whispr — offline dictation pill for Indian languages.",
    )
    parser.add_argument("--toggle", action="store_true",
                        help="toggle recording in the running pill "
                             "(starts the pill and recording if needed)")
    parser.add_argument("--show", action="store_true",
                        help="show the running pill (starts it if needed)")
    parser.add_argument("--quit", action="store_true",
                        help="quit the running pill")
    parser.add_argument("--focusable", action="store_true",
                        help="let the pill take keyboard focus "
                             "(only if your window manager breaks clicks "
                             "with accept-focus off)")
    args = parser.parse_args(argv)

    # Capture the focused window before anything can change it: at hotkey
    # time this is the app the user wants to dictate into.
    previous_wid = active_window_id()

    if args.quit:
        if send_socket_command("quit"):
            return 0
        print("Whispr is not running.")
        return 0

    if args.toggle:
        command = "toggle %s" % previous_wid if previous_wid else "toggle"
        if send_socket_command(command):
            return 0
        # No pill running: become the pill and start recording when ready.
        pill = WhisprPill(autostart=True, focusable=args.focusable)
        pill.previous_wid = previous_wid or pill.previous_wid
        Gtk.main()
        return 0

    if send_socket_command("show %s" % previous_wid if previous_wid else "show"):
        return 0  # single instance: the running pill was raised

    pill = WhisprPill(autostart=False, focusable=args.focusable)
    pill.previous_wid = previous_wid or pill.previous_wid
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
