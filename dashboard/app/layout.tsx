import { ClerkProvider } from "@clerk/nextjs";
import type { Metadata, Viewport } from "next";
import { headers } from "next/headers";
import { NextIntlClientProvider } from "next-intl";
import { getLocale } from "next-intl/server";

import { Shell } from "@/components/layout/Shell";
import { NativeBridge } from "@/components/native/NativeBridge";
import { ToastProvider } from "@/components/ui";
import { APP_USER_AGENT } from "@/lib/native";
import { authRequired } from "@/lib/server/access";

import "./globals.css";

// No title here: pages in the shell set their own from `PageHeader`.
export const metadata: Metadata = {
  description: "AI that talks on the phone: a personal assistant, and agents for your business.",
};

/** Inside the Android app, known from its user agent so the first paint is already the app's. */
async function inApp(): Promise<boolean> {
  return ((await headers()).get("user-agent") ?? "").includes(APP_USER_AGENT);
}

export async function generateViewport(): Promise<Viewport> {
  const app = await inApp();
  return {
    width: "device-width",
    initialScale: 1,
    themeColor: app ? "#f4f8f7" : "#08090c",
    // An app does not zoom; a website must stay zoomable.
    ...(app ? { maximumScale: 1, userScalable: false, viewportFit: "cover" as const } : {}),
  };
}

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang={await getLocale()} className={(await inApp()) ? "in-app" : undefined}>
      <body className="antialiased">
        <ClerkProvider>
          <NextIntlClientProvider>
            <NativeBridge />
            <ToastProvider>
              <Shell signIn={authRequired}>{children}</Shell>
            </ToastProvider>
          </NextIntlClientProvider>
        </ClerkProvider>
      </body>
    </html>
  );
}
