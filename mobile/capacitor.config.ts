import type { CapacitorConfig } from "@capacitor/cli";

/**
 * The app shows the live site, so every website change reaches it without a new
 * APK. A new APK is needed only when this file, a plugin or the icon changes.
 */
const config: CapacitorConfig = {
  // Permanent once published on the Play Store.
  appId: "work.voidcraft.voxa",
  appName: "Voxa",
  webDir: "www",
  backgroundColor: "#f4f8f7",
  server: {
    url: "https://voxa.voidcraft.work/app",
    androidScheme: "https",
    // Shown when the site cannot be reached at start.
    errorPath: "offline.html",
    // Everything else opens in Chrome, outside the app.
    allowNavigation: ["voxa.voidcraft.work", "clerk.voidcraft.work"],
  },
  android: {
    // The website reads this to draw the app version of each page (dashboard/lib/native.ts).
    appendUserAgent: "VoxaApp/1",
    adjustMarginsForEdgeToEdge: "force",
    allowMixedContent: false,
    webContentsDebuggingEnabled: false,
  },
  plugins: {
    SplashScreen: {
      launchAutoHide: false,
      backgroundColor: "#f4f8f7",
      showSpinner: false,
      androidScaleType: "CENTER_CROP",
    },
    StatusBar: { style: "LIGHT", backgroundColor: "#f4f8f7", overlaysWebView: false },
    Keyboard: { resize: "native" as never },
  },
};

export default config;
