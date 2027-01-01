#!/usr/bin/env bash
# Whispr — download the TinyASR model files Whispr needs.
#
# Downloads the 6 model packs for Telugu / Hindi / English dictation
# (language ID + punctuation + voice-activity detection + 3 speech packs)
# from the official TinyASR Hugging Face repository, decompresses them
# into ../models next to this script, and verifies each file exists and
# is non-empty. Idempotent: packs that are already downloaded and
# decompressed are skipped. No sudo, nothing installed system-wide.
#
# The speech packs also contain neighbouring languages:
#   ta-te-kn-ml.tzf  Tamil, Telugu, Kannada, Malayalam
#   hi-mr-ur.tzf     Hindi, Marathi, Urdu
#   en-ru-uk.tzf     English (plus Russian, Ukrainian)
set -euo pipefail

BASE_URL="https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODELS_DIR="$(cd "$SCRIPT_DIR/.." && pwd)/models"

MODELS=(
    "tinylid.bin.gz"
    "tinypar.tpar.gz"
    "silero_vad.onnx.gz"
    "en-ru-uk.tzf.gz"
    "hi-mr-ur.tzf.gz"
    "ta-te-kn-ml.tzf.gz"
)

# ---------------------------------------------------------------------------
# .gz file below, then this script verifies every fresh download against it
# and refuses to decompress a mismatch. Until a value is filled in (empty
# string), that pack is verified by gzip integrity + non-empty size only.
# Compute with:  sha256sum <file>.gz
# ---------------------------------------------------------------------------
declare -A CHECKSUMS=(
    ["tinylid.bin.gz"]="40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876"
    ["tinypar.tpar.gz"]="cc84c450dd4e4fd84932e09f1e4154cced22ce2026a2e949d26ceeca072a4d50"
    ["silero_vad.onnx.gz"]="4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13"
    ["en-ru-uk.tzf.gz"]="5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53"
    ["hi-mr-ur.tzf.gz"]="e3e961db0dfb0fc7508b70015280a1e7aae97d5a458840ca08b7d475e59a94ed"
    ["ta-te-kn-ml.tzf.gz"]="650a602c38c3472f0edc7aed79419fa059dc1b8887dc2e49e2333503add04853"
)

log() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v gzip >/dev/null 2>&1 || die "gzip is required but not installed."
if command -v curl >/dev/null 2>&1; then
    DOWNLOADER="curl"
elif command -v wget >/dev/null 2>&1; then
    DOWNLOADER="wget"
else
    die "curl or wget is required to download the models."
fi

mkdir -p "$MODELS_DIR"
log "Whispr models -> $MODELS_DIR"

download() {
    # download URL DEST — to a .part file first so an interrupted run
    # never leaves a half file that looks complete.
    local url="$1" dest="$2"
    if [[ "$DOWNLOADER" == "curl" ]]; then
        curl -4 -fL --retry 8 --retry-delay 3 --retry-all-errors -sS \
            -o "$dest.part" "$url"
    else
        wget -O "$dest.part" "$url"
    fi
    mv "$dest.part" "$dest"
}

verify_checksum() {
    # verify_checksum FILE EXPECTED_SHA256 — no-op while placeholder empty.
    local file="$1" expected="$2"
    if [[ -z "$expected" ]]; then
        log "  (sha256 not pinned yet for $(basename "$file") — gzip integrity only)"
        return 0
    fi
    command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required to verify checksums."
    local actual
    actual="$(sha256sum "$file" | awk '{print $1}')"
    if [[ "$actual" != "$expected" ]]; then
        die "checksum mismatch for $(basename "$file"): expected $expected, got $actual"
    fi
    log "  sha256 verified."
}

for model in "${MODELS[@]}"; do
    gz_path="$MODELS_DIR/$model"
    out_path="$MODELS_DIR/${model%.gz}"

    if [[ -s "$out_path" ]]; then
        log "skip  ${model%.gz} (already present, $(stat -c%s "$out_path") bytes)"
        continue
    fi

    log "get   $model"
    download "$BASE_URL/$model" "$gz_path"
    [[ -s "$gz_path" ]] || die "download produced an empty file: $model"
    verify_checksum "$gz_path" "${CHECKSUMS[$model]:-}"
    gzip -t "$gz_path" || die "gzip integrity check failed: $model"

    # Decompress to a temp name, then move into place atomically.
    gzip -dc "$gz_path" > "$out_path.part"
    [[ -s "$out_path.part" ]] || die "decompression produced an empty file: $model"
    mv "$out_path.part" "$out_path"
    rm -f "$gz_path"
    log "  ->  ${model%.gz} ($(stat -c%s "$out_path") bytes)"
done

log ""
log "All ${#MODELS[@]} model packs are present in $MODELS_DIR:"
for model in "${MODELS[@]}"; do
    out_path="$MODELS_DIR/${model%.gz}"
    [[ -s "$out_path" ]] || die "missing after download: $out_path"
    printf '  %-24s %12s bytes\n' "${model%.gz}" "$(stat -c%s "$out_path")"
done
log "Done. Whispr works fully offline from here on."
