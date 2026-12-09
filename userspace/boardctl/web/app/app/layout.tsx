import type { ReactNode } from "react";
import type { Metadata } from "next";
import { InitColorSchemeScript } from "@mui/material";
import Providers from "@/components/Providers";
import { COLOR_SCHEME_ATTRIBUTE } from "@/components/theme";

export const metadata: Metadata = { title: "Board Center" };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <body>
        <InitColorSchemeScript attribute={COLOR_SCHEME_ATTRIBUTE} defaultMode="system" modeStorageKey="boardctl.theme.mode" />
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
