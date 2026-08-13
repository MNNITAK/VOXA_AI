import { ClerkProvider } from "@clerk/nextjs";
import type { Metadata } from "next";

import { Shell } from "@/components/layout/Shell";
import { ToastProvider } from "@/components/ui";

import "./globals.css";

export const metadata: Metadata = {
  title: "Voice OS — Control Hub",
  description: "Self-hosted voice AI platform for multilingual calling agents.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="antialiased">
        <ClerkProvider>
          <ToastProvider>
            <Shell>{children}</Shell>
          </ToastProvider>
        </ClerkProvider>
      </body>
    </html>
  );
}