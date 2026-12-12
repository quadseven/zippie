#!/usr/bin/env bash
# Binds the Go datapath (travel/datapath-go/mobile) into app/libs/zippie.aar,
# the gomobile library the app compiles against (GoPeerCrypto.kt calls its
# VerifyPeer and PeerTXT). Same bind as the gomobile job in
# check.agent-tests.yml. Needs Go, JDK 17 and the Android SDK with NDK
# 26.3.11579264, which the hosted CI runners and the mac mini both have (CI
# sets ANDROID_NDK_HOME to it explicitly); the aar is gitignored and rebuilt
# from this commit's source on every CI run.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
: "${ANDROID_HOME:?ANDROID_HOME is not set - point it at the Android SDK}"
export ANDROID_NDK_HOME="${ANDROID_NDK_HOME:-$ANDROID_HOME/ndk/26.3.11579264}"
test -d "$ANDROID_NDK_HOME" \
  || { echo "::error::Android NDK 26.3.11579264 not found under ANDROID_HOME"; exit 1; }
export RUNNER_TEMP="${RUNNER_TEMP:-$(mktemp -d)}"
# shellcheck source=../../companion/scripts/setup-gomobile.sh
source "$root/companion/scripts/setup-gomobile.sh"
out="$root/companion-android/app/libs/zippie.aar"
mkdir -p "$(dirname "$out")"
rm -f "$out"
(cd "$root/travel/datapath-go/mobile" \
  && gomobile bind -target=android -androidapi 29 -o "$out" \
       github.com/quadseven/zippie-datapath/mobile)
test -s "$out" || { echo "::error::gomobile wrote no aar"; exit 1; }
# An aar that binds but exports nothing would compile against nothing.
unzip -p "$out" classes.jar > "$RUNNER_TEMP/zippie-classes.jar"
unzip -l "$RUNNER_TEMP/zippie-classes.jar" | grep -q 'mobile/Mobile.class' \
  || { echo "::error::aar has no mobile.Mobile class"; exit 1; }
echo "bound $(du -h "$out" | cut -f1) aar"
