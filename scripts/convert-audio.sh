#!/usr/bin/env bash
# Convert any audio file for sip-frank: 8 kHz mono (telephone quality).
# The output format follows the extension:
#
#   scripts/convert-audio.sh my-recording.m4a audio/de.mp3   # small, needs ffmpeg at runtime
#   scripts/convert-audio.sh my-recording.m4a audio/de.wav   # bigger, works without ffmpeg
set -euo pipefail

if [[ $# -ne 2 ]]; then
    echo "usage: $0 <input> <output.mp3|output.wav>" >&2
    exit 1
fi

case "${2,,}" in
    *.mp3) codec=(-c:a libmp3lame -b:a 32k) ;;
    *.wav) codec=(-c:a pcm_s16le) ;;
    *) echo "output must end in .mp3 or .wav" >&2; exit 1 ;;
esac

# Band-limit to the telephone band and normalise loudness for a clean result.
ffmpeg -hide_banner -loglevel error -y -i "$1" \
    -af "highpass=f=200,lowpass=f=3400,loudnorm=I=-18:TP=-2" \
    -ar 8000 -ac 1 "${codec[@]}" "$2"
echo "wrote $2"
