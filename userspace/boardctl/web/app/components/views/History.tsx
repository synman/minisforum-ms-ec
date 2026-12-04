import { Typography } from "@mui/material";
import { Panel } from "./Panel";

// status and the list reply expose no history field, and history.py has no API read, so there is no series to chart.
export default function History() {
  return (
    <Panel title="History">
      <Typography variant="body2" color="text.secondary">
        The history module has no API read, so this page has no series to chart. Its on-disk ring has no reader outside its own tests yet.
      </Typography>
    </Panel>
  );
}
