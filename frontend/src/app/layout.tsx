import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Agent CFO — Your AI's Financial Guardian",
  description:
    "Your AI Can Spend. Agent CFO Makes Sure It Spends Wisely. Multi-Agent Financial Governance on Fly.io Sprites & Box.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en">
      <body className="min-h-screen antialiased selection:bg-emerald-500/30 selection:text-emerald-200">
        {children}
      </body>
    </html>
  );
}
