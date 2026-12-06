#!/usr/bin/env bash
# Generate placeholder announcements with espeak-ng (replace them with real recordings!).
# Requires: espeak-ng, ffmpeg
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p audio

say() {  # <voice> <output> <text>
    local tmp
    tmp=$(mktemp --suffix=.wav)
    espeak-ng -v "$1" -s 150 -w "$tmp" "$3"
    scripts/convert-audio.sh "$tmp" "$2"
    rm -f "$tmp"
}

say de audio/de.mp3 "Hallo, hier ist Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Tschüss!"

say de audio/at.mp3 "Servus, da ist der Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Baba!"

say de audio/ch.mp3 "Grüezi, hier ist Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Uf Wiederluege!"

say en audio/default.mp3 "Hi, this is Frank. Sorry, but the number you were given was not the real one. \
The person you were trying to reach would rather not give you their number. \
Don't take it personally. Bye!"
