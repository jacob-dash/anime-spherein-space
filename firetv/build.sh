#!/bin/sh
# Builds AnimeTV.apk (the Fire TV / Android TV wrapper) with the Android SDK tools alone, no Gradle.
# Run from Git Bash:  sh firetv/build.sh
set -e
cd "$(dirname "$0")"
SDK="${ANDROID_SDK_ROOT:-$LOCALAPPDATA/Android/Sdk}"
BT="$SDK/build-tools/34.0.0"
JAR="$SDK/platforms/android-34/android.jar"
export JAVA_HOME="${JAVA_HOME:-/c/Program Files/Eclipse Adoptium/jdk-21.0.5.11-hotspot}"
export PATH="$JAVA_HOME/bin:$PATH"
rm -rf build && mkdir -p build/classes build/dex
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/base.apk -I "$JAR" --manifest AndroidManifest.xml build/res.zip
javac -nowarn --release 8 -Xlint:-options -cp "$JAR" -d build/classes $(find src -name '*.java')
# d8 through java, not d8.bat, and on the class files, not a jar: this d8 fails on jars made by a recent JDK.
java -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 --release --min-api 22 --lib "$JAR" --output build/dex $(find build/classes -name '*.class')
(cd build/dex && "$BT/aapt" add ../base.apk classes.dex >/dev/null)
"$BT/zipalign" -f 4 build/base.apk build/aligned.apk
# The signing key stays beside the project: an update must be signed with the same key to install over the old app.
# Its password is not: it lives in the AnimeViewer data folder (or ANIMETV_KS_PASS_FILE), so the project folder alone
# cannot sign an app that installs over this one.
PASS="${ANIMETV_KS_PASS_FILE:-$LOCALAPPDATA/AnimeViewer/firetv-sign.pass}"
if [ ! -f sign.keystore ]; then
    [ -f "$PASS" ] || python -c "import secrets;print(secrets.token_urlsafe(24),end='')" > "$PASS"
    keytool -genkeypair -keystore sign.keystore -storetype PKCS12 -storepass:file "$PASS" -alias animetv \
        -keyalg RSA -keysize 2048 -validity 20000 -dname "CN=AnimeViewer TV"
fi
[ -f "$PASS" ] || { echo "No signing password in $PASS" >&2; exit 1; }
"$BT/apksigner.bat" sign --ks sign.keystore --ks-pass "file:$PASS" --out AnimeTV.apk build/aligned.apk
"$BT/apksigner.bat" verify AnimeTV.apk && ls -la AnimeTV.apk
