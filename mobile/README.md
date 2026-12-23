# Voxa Android app

The website, https://voxa.voidcraft.work, in a [Capacitor](https://capacitorjs.com) shell. The
pages come from the live site, so a website change reaches the app at once; a new APK is needed
only when `capacitor.config.ts`, a plugin, the permissions or the icon change.

What makes it feel like an app lives in the website: `dashboard/components/native/` (bottom tabs,
back button, status bar, vibration, offline screen) and the `html.in-app` styles in
`dashboard/app/globals.css`. The website recognises the app by `VoxaApp` in its user agent.

## Sign-in

Google refuses sign-in inside an app's WebView. The welcome screen (`/app`) opens
`/app/sign-in` in a Chrome tab; after signing in there, the page asks `/api/app/handoff` for a
one-time Clerk sign-in ticket (2 minutes) and opens `intent://signin?…;package=work.voidcraft.voxa`,
which only this app can receive. The app checks the random state it started with and signs in
with the ticket on `/app/ticket`.

## Build an APK

Needs JDK 21 and the Android SDK (`ANDROID_HOME`).

    cd mobile
    npm ci
    npm run apk        # android/app/build/outputs/apk/release/app-release.apk

Signing: put `android/keystore.properties` next to the key file, never in git:

    storeFile=/absolute/path/voxa-release.jks
    storePassword=...
    keyAlias=voxa
    keyPassword=...

Keep the key file and its passwords safe: every later APK must be signed with the same key.

Raise `versionCode` in `android/app/build.gradle` for each APK you hand out.
