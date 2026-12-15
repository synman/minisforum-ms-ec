"use client";

import { Accordion, AccordionDetails, AccordionSummary, Box, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

const UI = ["clients", "ui"] as const;
const TUI_KEYS = [
  "tui_period_s", "tui_temp_warn_c", "tui_temp_hot_c", "tui_bar_warn", "tui_bar_hot", "tui_thermals",
  "tui_sensors", "tui_power", "tui_fans", "tui_gpus", "tui_b70", "tui_board_draw", "tui_readings",
];

/** The Display panel of the Modules tab (spec §8.7 item 3): the web display keys and the terminal dashboard group. */
export default function DisplayForm({ draft }: { draft: ConfigDraft }) {
  return (
    <Panel title="Display">
      <Field host={draft} path={[...UI, "hide_fans"]} />
      <Field host={draft} path={[...UI, "fan_rpm"]} />
      <Accordion disableGutters>
        <AccordionSummary>
          <Typography>Terminal dashboard</Typography>
        </AccordionSummary>
        <AccordionDetails>
          <Typography variant="body2" sx={{ mb: 2 }}>
            These settings change the terminal dashboard only. A setting left at default uses the dashboard&apos;s built-in value.
          </Typography>
          <Box>
            {TUI_KEYS.map((key) => (
              <Field key={key} host={draft} path={[...UI, key]} />
            ))}
          </Box>
        </AccordionDetails>
      </Accordion>
    </Panel>
  );
}
