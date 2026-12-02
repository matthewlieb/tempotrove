import type { Metadata, Viewport } from "next";

import "./globals.css";

const appName = (process.env.NEXT_PUBLIC_APP_NAME || "TempoTrove").trim();

export const metadata: Metadata = {
  title: appName,
  description: "Find music you haven’t heard yet. Chat with an assistant that knows your Spotify library and builds playlists for you.",
  appleWebApp: { capable: true, title: appName, statusBarStyle: "black-translucent" },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  // Draw under the notch / home indicator; the layout pads with env(safe-area-inset-*).
  viewportFit: "cover",
  // Shrink the layout when the on-screen keyboard opens so the composer stays visible.
  interactiveWidget: "resizes-content",
  themeColor: "#0b1016",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
