import type { Metadata } from "next";
import ConfigureAmplify from "@/components/configure-amplify";
import "./globals.css";

export const metadata: Metadata = {
  title: "GMAP",
  description: "A personal AI agent that runs in the cloud",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en">
      <body>
        <ConfigureAmplify />
        {/* Centred here and not on <body>: browser extensions change the margins of <body>. */}
        <div className="mx-auto max-w-xl">{children}</div>
      </body>
    </html>
  );
}
