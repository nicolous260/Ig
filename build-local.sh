#!/usr/bin/env bash
# Local build (needs Flutter + Android SDK). Or just push to GitHub and use the workflow.
set -e
flutter create --platforms=android --org com.nico --project-name igserve _gen
rm -rf android && mv _gen/android android && rm -rf _gen
M=android/app/src/main/AndroidManifest.xml
sed -i 's#<application#<uses-permission android:name="android.permission.INTERNET"/>\n    <application android:usesCleartextTraffic="true"#' "$M"
sed -i 's#android:label="[^"]*"#android:label="IGSERVE"#' "$M"
flutter pub get
flutter build apk --release
echo "APK: build/app/outputs/flutter-apk/app-release.apk"
