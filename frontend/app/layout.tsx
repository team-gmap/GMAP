import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "GMAP",
  description: "A personal AI agent that runs in the cloud",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
