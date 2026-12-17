# RunFuel Android build and download

GitHub Actions builds the Android ARM64 release APK from the Flutter source in `app/` using `.github/workflows/android-apk.yml`.

## Download

1. Open the repository's **Actions** tab.
2. Select **Build RunFuel Android APK**.
3. Select **Run workflow**, or open a run started by a source change.
4. Wait for the workflow to complete successfully.
5. Open the completed run and find **Artifacts**.
6. Download **RunFuel-Android-ARM64** and extract the ZIP.
7. Install the file named **RunFuel-Android-ARM64.apk**.

The app's launcher name is **RunFuel**. GitHub Actions artifacts expire after 14 days.

## Signing and updates

For permanent signing, configure the four GitHub Actions secrets: `RUNFUEL_KEYSTORE_BASE64`, `RUNFUEL_STORE_PASSWORD`, `RUNFUEL_KEY_ALIAS`, and `RUNFUEL_KEY_PASSWORD`. They must belong to the same long-term signing key. Never commit the keystore or passwords.

If these secrets are absent, CI uses temporary debug signing. Android cannot install that APK over an app signed with a different key. A fresh install requires uninstalling the old app first, which removes local app data and settings from the device. Data already stored on your RunFuel backend is not deleted.

## Local build

Install Flutter stable, Java 17, and the Android SDK:

```bash
cd app
flutter pub get
flutter test
flutter analyze
flutter build apk --release --target-platform android-arm64
```

The local output is normally `build/app/outputs/flutter-apk/app-release.apk`.
