import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Agent CFO — Your AI's Financial Guardian | Fly.io Sprites & Box",
  description:
    "Your AI Can Spend. Agent CFO Makes Sure It Spends Wisely. Multi-Agent Autonomous Financial Governance on Fly.io Sprites & Box.",
  other: {
    google: "notranslate",
  },
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" translate="no" className="notranslate dark">
      <head>
        <meta name="google" content="notranslate" />
        <meta name="color-scheme" content="dark" />
      </head>
      <body className="min-h-screen antialiased selection:bg-emerald-500/30 selection:text-emerald-200">
        {children}
      </body>
    </html>
  );
}
