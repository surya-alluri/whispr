#!/usr/bin/env bash
# Whispr installer for Linux Mint (Cinnamon).
#
# What it does, idempotently (safe to re-run):
#   1. Installs xdotool + xclip with apt, only if they are missing
#      (Whispr uses them to type the final text into your app).
#   2. Copies app/ + bin/ + models/ + scripts/ to ~/whispr
#      (skipped when run from there already).
#   3. Creates a Desktop launcher: ~/Desktop/Whispr.desktop
#   4. Optionally adds a Cinnamon custom keybinding to toggle dictation:
#      Super+Space, or Ctrl+Alt+Space if Super+Space is already taken.
#      Existing keybindings are never overwritten — Whispr appends its own
#      entry to the custom list.
#
# Usage:  ./scripts/install.sh [--hotkey | --no-hotkey]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DEST_DIR="$HOME/whispr"
DESKTOP_FILE="$HOME/Desktop/Whispr.desktop"
WHISPR_COMMAND="python3 $DEST_DIR/app/whispr.py --toggle"

HOTKEY_MODE="ask"   # ask | yes | no
for arg in "$@"; do
    case "$arg" in
        --hotkey)    HOTKEY_MODE="yes" ;;
        --no-hotkey) HOTKEY_MODE="no" ;;
        -h|--help)
            sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *) printf 'error: unknown option %s (try --help)\n' "$arg" >&2; exit 2 ;;
    esac
done

log()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# 1. Dependencies: xdotool + xclip (and GTK 3 bindings, normally preinstalled
#    on Mint) — apt only for what is actually missing.
# ---------------------------------------------------------------------------
missing_packages=()
command -v xdotool >/dev/null 2>&1 || missing_packages+=("xdotool")
command -v xclip   >/dev/null 2>&1 || missing_packages+=("xclip")
if ! python3 -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" >/dev/null 2>&1; then
    missing_packages+=("python3-gi" "gir1.2-gtk-3.0")
fi
command -v parec >/dev/null 2>&1 || command -v arecord >/dev/null 2>&1 \
    || missing_packages+=("pulseaudio-utils")

if ((${#missing_packages[@]} > 0)); then
    log "Installing missing packages: ${missing_packages[*]}"
    if command -v sudo >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
        if ! sudo apt-get install -y "${missing_packages[@]}"; then
            log "Retrying after apt-get update…"
            sudo apt-get update
            sudo apt-get install -y "${missing_packages[@]}"
        fi
    else
        warn "sudo/apt-get not available — install manually: ${missing_packages[*]}"
    fi
else
    log "Dependencies already present (xdotool, xclip, GTK 3, parec/arecord)."
fi

# ---------------------------------------------------------------------------
# 2. Copy the app into ~/whispr.
# ---------------------------------------------------------------------------
if [[ "$SRC_DIR" == "$DEST_DIR" ]]; then
    log "Already running from $DEST_DIR — nothing to copy."
else
    log "Installing Whispr to $DEST_DIR"
    mkdir -p "$DEST_DIR"
    for item in app scripts README.md LICENSE .gitignore dictionary.txt; do
        if [[ -e "$SRC_DIR/$item" ]]; then
            cp -a "$SRC_DIR/$item" "$DEST_DIR/"
        fi
    done
    for item in bin models; do
        if [[ -d "$SRC_DIR/$item" ]] && [[ -n "$(ls -A "$SRC_DIR/$item" 2>/dev/null)" ]]; then
            mkdir -p "$DEST_DIR/$item"
            cp -a "$SRC_DIR/$item/." "$DEST_DIR/$item/"
        else
            warn "$SRC_DIR/$item is missing or empty — Whispr will not dictate until it exists."
        fi
    done
fi
chmod +x "$DEST_DIR/app/whispr.py" "$DEST_DIR/scripts/"*.sh 2>/dev/null || true
[[ -f "$DEST_DIR/bin/whispr-core" ]] && chmod +x "$DEST_DIR/bin/whispr-core"

if [[ ! -x "$DEST_DIR/bin/whispr-core" ]]; then
    warn "bin/whispr-core not found in $DEST_DIR — build the core first, then re-run this installer."
fi
if [[ ! -d "$DEST_DIR/models" ]] || [[ -z "$(ls -A "$DEST_DIR/models" 2>/dev/null)" ]]; then
    warn "models/ is empty — run:  $DEST_DIR/scripts/download-models.sh"
fi

# ---------------------------------------------------------------------------
# 3. Desktop launcher. (Absolute paths: .desktop Exec lines do not expand ~.)
# ---------------------------------------------------------------------------
mkdir -p "$HOME/Desktop"
cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Whispr
Comment=Offline dictation for Telugu, Hindi and English
Exec=python3 $DEST_DIR/app/whispr.py
Icon=audio-input-microphone
Terminal=false
Categories=Utility;Accessibility;
StartupNotify=false
EOF
chmod +x "$DESKTOP_FILE"
# Cinnamon may require the launcher to be marked trusted before first use.
if command -v gio >/dev/null 2>&1; then
    gio set "$DESKTOP_FILE" metadata::trusted true 2>/dev/null || true
fi
log "Desktop launcher created: $DESKTOP_FILE"

# ---------------------------------------------------------------------------
# 4. Optional Cinnamon custom keybinding (append-only, conflict-checked).
#
#    org.cinnamon.desktop.keybindings custom-list holds names like
#    'custom0'; each entry lives at
#    org.cinnamon.desktop.keybindings.custom-keybinding:
#      /org/cinnamon/desktop/keybindings/custom-keybindings/customN/
#    with string keys: name, command, binding (e.g. '<Super>space').
# ---------------------------------------------------------------------------
CHOSEN_BINDING=""

keybinding_schema() {
    printf 'org.cinnamon.desktop.keybindings.custom-keybinding:/org/cinnamon/desktop/keybindings/custom-keybindings/%s/' "$1"
}

custom_list() {
    # Prints one customN name per line (empty when there are none).
    gsettings get org.cinnamon.desktop.keybindings custom-list 2>/dev/null \
        | grep -o 'custom[0-9]\+' | sort -u || true
}

entry_value() {
    # entry_value customN key -> value without surrounding quotes
    gsettings get "$(keybinding_schema "$1")" "$2" 2>/dev/null \
        | sed -e "s/^'//" -e "s/'$//" || true
}

normalize_binding() {
    # '<Super>space', '<Mod4>Space' and '<super> space' are the same key.
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d ' ' \
        | sed 's/<mod4>/<super>/g; s/<primary>/<control>/g; s/<ctrl>/<control>/g'
}

binding_taken() {
    # binding_taken '<Super>space' [exclude-customN]
    local wanted exclude="${2:-}" name binding
    wanted="$(normalize_binding "$1")"
    while IFS= read -r name; do
        [[ -n "$name" && "$name" != "$exclude" ]] || continue
        binding="$(entry_value "$name" binding)"
        [[ -n "$binding" ]] || continue
        if [[ "$(normalize_binding "$binding")" == "$wanted" ]]; then
            return 0
        fi
    done < <(custom_list)
    # Also respect Cinnamon's built-in bindings where readable.
    if gsettings list-recursively org.cinnamon.desktop.keybindings 2>/dev/null \
        | grep -qi "'$1'"; then
        return 0
    fi
    return 1
}

install_hotkey() {
    if ! command -v gsettings >/dev/null 2>&1; then
        warn "gsettings not found — skipping the hotkey. Add one manually for: $WHISPR_COMMAND"
        return 0
    fi
    if ! gsettings list-schemas 2>/dev/null | grep -qx 'org.cinnamon.desktop.keybindings'; then
        warn "Cinnamon keybinding schema not found — skipping the hotkey."
        warn "Bind a key manually to: $WHISPR_COMMAND"
        return 0
    fi

    # Reuse Whispr's existing entry on re-runs (idempotent, keeps its key).
    local existing="" name command
    while IFS= read -r name; do
        [[ -n "$name" ]] || continue
        command="$(entry_value "$name" command)"
        if [[ "$command" == *"/app/whispr.py --toggle"* ]]; then
            existing="$name"
            break
        fi
    done < <(custom_list)

    local entry binding
    if [[ -n "$existing" ]]; then
        entry="$existing"
        binding="$(entry_value "$entry" binding)"
        [[ -n "$binding" ]] || binding="<Super>space"
        log "Whispr hotkey entry already exists ($entry) — updating it in place."
    else
        # Pick a free key: Super+Space first, Ctrl+Alt+Space as fallback.
        if ! binding_taken "<Super>space"; then
            binding="<Super>space"
        elif ! binding_taken "<Control><Alt>space"; then
            binding="<Control><Alt>space"
            log "Super+Space is already used by another shortcut — using Ctrl+Alt+Space instead."
        else
            warn "Both Super+Space and Ctrl+Alt+Space are taken — no hotkey added."
            warn "Free a key, then bind it manually to: $WHISPR_COMMAND"
            return 0
        fi
        # Allocate the next unused customN slot; never reuse someone else's.
        local n=0
        while custom_list | grep -qx "custom$n"; do
            n=$((n + 1))
        done
        entry="custom$n"
    fi

    local schema
    schema="$(keybinding_schema "$entry")"
    gsettings set "$schema" name "Whispr dictation"
    gsettings set "$schema" command "$WHISPR_COMMAND"
    gsettings set "$schema" binding "['$binding']"

    # Append to custom-list, preserving every existing entry.
    if ! custom_list | grep -qx "$entry"; then
        local names=() joined
        while IFS= read -r name; do
            [[ -n "$name" ]] && names+=("'$name'")
        done < <(custom_list)
        names+=("'$entry'")
        joined="$(IFS=', '; printf '%s' "${names[*]}")"
        gsettings set org.cinnamon.desktop.keybindings custom-list "[$joined]"
    fi

    # Verify the write actually landed before claiming success.
    if [[ "$(entry_value "$entry" command)" == "$WHISPR_COMMAND" ]] \
        && custom_list | grep -qx "$entry"; then
        CHOSEN_BINDING="$binding"
        log "Hotkey set: $binding  ->  $WHISPR_COMMAND"
    else
        warn "Could not verify the hotkey in gsettings — check Cinnamon Settings > Keyboard > Shortcuts."
    fi
}

case "$HOTKEY_MODE" in
    yes) install_hotkey ;;
    no)  log "Skipping hotkey (--no-hotkey)." ;;
    ask)
        if [[ -t 0 ]]; then
            printf 'Add a global hotkey to toggle dictation (Super+Space, or Ctrl+Alt+Space if taken)? [Y/n] '
            read -r reply || reply=""
            case "$reply" in
                [Nn]*) log "Skipping hotkey." ;;
                *)     install_hotkey ;;
            esac
        else
            install_hotkey
        fi
        ;;
esac

# ---------------------------------------------------------------------------
# Done — final instructions.
# ---------------------------------------------------------------------------
log ""
log "Whispr is installed in $DEST_DIR"
log ""
log "How to use it:"
log "  1. Double-click the Whispr icon on your Desktop (or run:"
log "       python3 $DEST_DIR/app/whispr.py )"
log "  2. Click into the app you want to write in, then click the"
log "     microphone in the Whispr pill — or press the hotkey — and speak."
if [[ -n "$CHOSEN_BINDING" ]]; then
    log "     Your hotkey: $CHOSEN_BINDING"
fi
log "  3. Click / press again to stop. The final text is typed into"
log "     your app automatically. Pick Auto / Telugu / Hindi / English"
log "     in the pill; Auto detects the language for you."
log ""
log "Privacy: dictation is fully offline. The microphone is open only"
log "while the pill shows the red Listening state, and audio is never saved."
