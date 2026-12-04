import type { ReactNode } from "react";
import type { Metadata } from "next";
import Providers from "@/components/Providers";

export const metadata: Metadata = { title: "Board Center" };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
