"use client";

import { Box, Button, Chip, Stack, Tooltip, Typography } from "@mui/material";
import { MONO } from "@/lib/tokens";
import type { PageCurve } from "@/lib/pages-model";
import { SectionHeader } from "@/components/kit/SectionHeader";

/** The warning that a saved curve does nothing now: the key is unmanaged or held by a request kind a curve cannot drive. */
export function NotDrivenChip({ label }: { label: string }) {
  return (
    <Tooltip title="A curve drives a key only while it is managed and its request is none, transient or hold.">
      <Chip size="small" color="warning" label={label} />
    </Tooltip>
  );
}

/** The curves a page owns: one line per profile entry. Only the active profile's entry can be edited here. */
export default function PageCurves({ title, rows, onEdit }: { title?: string; rows: PageCurve[]; onEdit: (key: string) => void }) {
  return (
    <Box>
      {title !== undefined && <SectionHeader title={title} />}
      {rows.length === 0 && <Typography variant="body2" color="textSecondary">No curves for this page.</Typography>}
      <Stack spacing={1}>
        {rows.map((r) => (
          <Stack key={`${r.profile}/${r.key}`} direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 0.5 }}>
            <Typography variant="body2" sx={{ fontFamily: MONO, fontWeight: 600 }}>{r.key}</Typography>
            <Typography variant="body2">{r.profile}</Typography>
            {r.active && <Chip size="small" color="primary" label="active" />}
            <Typography variant="body2" color="textSecondary">{`input ${r.input}`}</Typography>
            <Typography variant="body2" color="textSecondary">
              {`Points ${r.points.map(([x, y]) => `${x} → ${y}`).join(", ")}`}
            </Typography>
            {r.hysteresis !== undefined && <Typography variant="body2" color="textSecondary">{`hysteresis ${r.hysteresis}`}</Typography>}
            {r.hold_s !== undefined && <Typography variant="body2" color="textSecondary">{`hold_s ${r.hold_s}`}</Typography>}
            {r.notDriven !== null && <NotDrivenChip label={r.notDriven} />}
            {r.active && <Button size="small" onClick={() => onEdit(r.key)}>Edit</Button>}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}
