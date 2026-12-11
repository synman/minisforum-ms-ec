"use client";

import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, TextField, Typography } from "@mui/material";
import { DASH } from "@/lib/board-model";
import { REASON_MAX, outOfRange, previewText, type DialogEvent, type DialogState } from "@/lib/set-dialog";
import { BUDGET_GROUP, inGroup } from "@/lib/pages-model";

export default function SetDialog({ state, onEvent }: { state: DialogState; onEvent: (ev: DialogEvent) => void }) {
  const preview = previewText(state);
  const isSet = state.mode === "set";
  return (
    <Dialog open={state.open} onClose={() => onEvent({ type: "cancel" })} fullWidth maxWidth="sm">
      <DialogTitle>{isSet ? `Set ${state.key}` : `Clear ${state.key}`}</DialogTitle>
      <DialogContent>
        <Typography variant="body2">
          {`Now ${state.info.now} · stock ${state.info.stock} · range ${state.info.min ?? DASH} to ${state.info.max ?? DASH}`}
        </Typography>
        {isSet && state.info.managed === false && (
          <Typography variant="body2">
            {inGroup(state.key)
              ? `Set takes control of the whole packet power budget: ${BUDGET_GROUP.join(", ")}.`
              : `Set takes control of ${state.key}: it is added to manage first.`}
          </Typography>
        )}
        {isSet && (
          <TextField
            label="New value"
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
          label="Reason, optional"
          margin="normal"
          fullWidth
          value={state.reason}
          onChange={(e) => onEvent({ type: "reason", text: e.target.value })}
          slotProps={{ htmlInput: { maxLength: REASON_MAX, "aria-label": "Reason" } }}
        />
        <FormControlLabel
          control={<Checkbox checked={state.persist} onChange={() => onEvent({ type: "toggle" })} />}
          label="Persist across restarts"
        />
        {isSet && (
          <Typography variant="body2">
            {state.persist
              ? "Persist on: the value holds until Clear, and a policy curve does not drive it."
              : "Persist off: the value is in memory only, and a policy curve on this key takes it back on its next tick."}
          </Typography>
        )}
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
