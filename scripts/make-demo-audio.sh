#!/usr/bin/env bash
# Generate placeholder announcements with espeak-ng in audio-examples/ (your own
# recordings go in audio/).
# Requires: espeak-ng, ffmpeg
set -euo pipefail
cd "$(dirname "$0")/.."

# --- Settings per announcement ----------------------------------------------
# voice: espeak-ng language, optionally with a variant, e.g. de+m3
#        (list them with: espeak-ng --voices  and  espeak-ng --voices=variant)
# pitch: 0-99 (espeak-ng default: 50), speed: words per minute
#
# espeak-ng has no Austrian or Swiss German voice, so those texts are dialect read
# by the German one. They are spelled the way it pronounces them best, not the way
# you would write them; [[...]] holds espeak-ng phonemes where no spelling works.

de_voice=de de_pitch=50 de_speed=150
de_text="Hallo, hier ist Frank. Tut mir leid, aber die Nummer, die du bekommen hast, \
war nicht die echte. Die Person, die du erreichen wolltest, möchte dir ihre Nummer offenbar nicht geben. \
Nimm es nicht persönlich. Tschüss!"

at_voice=de+m3 at_pitch=35 at_speed=135
at_text="Servus, do iss da Frank. Tuet ma leid, owa de Nummer, de du kriegt host, \
wor nett de echte. De Person, de du erreichen wolltest, mecht da ihr Nummer offenbar nett geben. \
Nimms nett persönlich. Baba!"

ch_voice=de+m7 ch_pitch=60 ch_speed=140
# "Grüezi, ... übercho häsch, isch nöd di richtig gsi. ... Uf Wiederluege!"
ch_text="[[gr'y:@tsi]], da isch de Frank. Es tuet mer leid, aber di Nummere, wo du [[,y:b@x'o:]] häsch, \
isch nött di richtig [[ks'i:]]. Di Person, wo du häsch welle erreiche, möcht dir iri Nummere offebar nött gäh. \
Nimms nött persönlich. Uf [[vi:d3l'u:@g@]]!"

default_voice=en default_pitch=50 default_speed=150
default_text="Hi, this is Frank. Sorry, but the number you were given was not the real one. \
The person you were trying to reach would rather not give you their number. \
Don't take it personally. Bye!"

# The language menu: one sentence per language, joined into a single file.
menu_de_text="Für Deutsch drücken Sie die 1."
menu_en_text="For English, press 2."
# -----------------------------------------------------------------------------

out=audio-examples
mkdir -p "$out"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

speak() {  # <voice> <pitch> <speed> <output.wav> <text>
    espeak-ng -v "$1" -p "$2" -s "$3" -w "$4" "$5"
}

say() {  # <voice> <pitch> <speed> <name> <text>
    speak "$1" "$2" "$3" "$tmp/$4.wav" "$5"
    scripts/convert-audio.sh "$tmp/$4.wav" "$out/$4.mp3"
}

say "$de_voice" "$de_pitch" "$de_speed" de "$de_text"
say "$at_voice" "$at_pitch" "$at_speed" at "$at_text"
say "$ch_voice" "$ch_pitch" "$ch_speed" ch "$ch_text"
say "$default_voice" "$default_pitch" "$default_speed" default "$default_text"

speak "$de_voice" "$de_pitch" "$de_speed" "$tmp/menu-de.wav" "$menu_de_text"
speak "$default_voice" "$default_pitch" "$default_speed" "$tmp/menu-en.wav" "$menu_en_text"
ffmpeg -hide_banner -loglevel error -i "$tmp/menu-de.wav" -i "$tmp/menu-en.wav" \
    -filter_complex "[0:a]apad=pad_dur=0.5[a];[a][1:a]concat=n=2:v=0:a=1" "$tmp/menu.wav"
scripts/convert-audio.sh "$tmp/menu.wav" "$out/menu.mp3"
