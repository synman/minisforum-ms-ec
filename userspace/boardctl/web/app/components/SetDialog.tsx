"use client";

import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, TextField, Typography } from "@mui/material";
import { REASON_MAX, outOfRange, previewText, type DialogEvent, type DialogState } from "@/lib/set-dialog";

export default function SetDialog({ state, onEvent }: { state: DialogState; onEvent: (ev: DialogEvent) => void }) {
  const preview = previewText(state);
  const isSet = state.mode === "set";
  return (
    <Dialog open={state.open} onClose={() => onEvent({ type: "cancel" })} fullWidth maxWidth="sm">
      <DialogTitle>{isSet ? `Set ${state.key}` : `Clear ${state.key}`}</DialogTitle>
      <DialogContent>
        <Typography variant="body2">Now: {state.info.now}</Typography>
        <Typography variant="body2">Stock: {state.info.stock}</Typography>
        <Typography variant="body2">Range: {state.info.range}</Typography>
        {isSet && (
          <TextField
            label="Value"
            margin="normal"
            fullWidth
            value={state.value}
            onChange={(e) => onEvent({ type: "type", value: e.target.value })}
            slotProps={{ htmlInput: { inputMode: "numeric", "aria-label": "Value" } }}
            helperText={outOfRange(state) ? "Outside the actuator range. Confirm still sends." : " "}
            error={outOfRange(state)}
          />
        )}
        <TextField
          label="Reason (optional)"
          margin="normal"
          fullWidth
          value={state.reason}
          onChange={(e) => onEvent({ type: "reason", text: e.target.value })}
          slotProps={{ htmlInput: { maxLength: REASON_MAX, "aria-label": "Reason" } }}
        />
        <FormControlLabel
          control={<Checkbox checked={state.persist} onChange={() => onEvent({ type: "toggle" })} />}
          label="Persist"
        />
        <Typography variant="body2" sx={{ mt: 2 }}>
          Will send
        </Typography>
        <pre aria-label="Will send">{preview ?? "Enter a whole number to send."}</pre>
      </DialogContent>
      <DialogActions>
        <Button onClick={() => onEvent({ type: "cancel" })}>Cancel</Button>
        <Button variant="contained" disabled={preview === null} onClick={() => onEvent({ type: "confirm" })}>
          Confirm
        </Button>
      </DialogActions>
    </Dialog>
  );
}
