"use client";

import type { ReactNode } from "react";
import { Box } from "@mui/material";
import { COLOR, MONO, TEXT } from "@/lib/tokens";

// Group 1: an object key. Group 2: a string value. Group 3: a number. Group 4: true, false or null.
const TOKEN = /("(?:\\.|[^"\\])*"(?=\s*:))|("(?:\\.|[^"\\])*")|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|(\btrue\b|\bfalse\b|\bnull\b)/g;

function colourOf(m: RegExpMatchArray): string {
  if (m[1] !== undefined) return COLOR.cyan;
  if (m[2] !== undefined) return COLOR.green;
  if (m[3] !== undefined) return COLOR.amber;
  return COLOR.violet;
}

/** A whole JSON value, pretty-printed, with keys, strings, numbers and literals coloured. */
export function JsonBlock({ value, label }: { value: unknown; label: string }) {
  const text = JSON.stringify(value, null, 2) ?? "";
  const parts: ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(TOKEN)) {
    const at = m.index ?? 0;
    if (at > last) parts.push(text.slice(last, at));
    parts.push(<Box key={at} component="span" sx={{ color: colourOf(m) }}>{m[0]}</Box>);
    last = at + m[0].length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return (
    <Box
      component="pre"
      aria-label={label}
      sx={{ fontFamily: MONO, fontSize: 12, m: 0, whiteSpace: "pre-wrap", wordBreak: "break-all", color: TEXT.secondary }}
    >
      {parts}
    </Box>
  );
}
