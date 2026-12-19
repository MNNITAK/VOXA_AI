import { ClerkProvider } from "@clerk/nextjs";
import type { Metadata } from "next";
import { NextIntlClientProvider } from "next-intl";
import { getLocale } from "next-intl/server";

import { Shell } from "@/components/layout/Shell";
import { ToastProvider } from "@/components/ui";
import { authRequired } from "@/lib/server/access";

import "./globals.css";

// No title here: pages in the shell set their own from `PageHeader`.
export const metadata: Metadata = {
  description: "AI that talks on the phone: a personal assistant, and agents for your business.",
};

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang={await getLocale()}>
      <body className="antialiased">
        <ClerkProvider>
          <NextIntlClientProvider>
            <ToastProvider>
              <Shell signIn={authRequired}>{children}</Shell>
            </ToastProvider>
          </NextIntlClientProvider>
        </ClerkProvider>
      </body>
    </html>
  );
}
