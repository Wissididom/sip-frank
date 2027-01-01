#!/usr/bin/env bash
# Generate placeholder announcements with espeak-ng in audio-examples/ (your own
# recordings go in audio/).
# Requires: espeak-ng, ffmpeg
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p audio-examples

say() {  # <voice> <output> <text>
    local tmp
    tmp=$(mktemp --suffix=.wav)
    espeak-ng -v "$1" -s 150 -w "$tmp" "$3"
    scripts/convert-audio.sh "$tmp" "$2"
    rm -f "$tmp"
}

say de audio-examples/de.mp3 "Hallo, hier ist Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Tschüss!"

say de audio-examples/at.mp3 "Servus, da ist der Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Baba!"

say de audio-examples/ch.mp3 "Grüezi, hier ist Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Uf Wiederluege!"

say en audio-examples/default.mp3 "Hi, this is Frank. Sorry, but the number you were given was not the real one. \
The person you were trying to reach would rather not give you their number. \
Don't take it personally. Bye!"

# The language menu: one sentence per language, joined into a single file.
menu=$(mktemp -d)
espeak-ng -v de -s 150 -w "$menu/de.wav" "Für Deutsch drücken Sie die 1."
espeak-ng -v en -s 150 -w "$menu/en.wav" "For English, press 2."
ffmpeg -hide_banner -loglevel error -i "$menu/de.wav" -i "$menu/en.wav" \
    -filter_complex "[0:a]apad=pad_dur=0.5[a];[a][1:a]concat=n=2:v=0:a=1" "$menu/menu.wav"
scripts/convert-audio.sh "$menu/menu.wav" audio-examples/menu.mp3
rm -rf "$menu"
