"use client";

import { Alert, Snackbar } from "@mui/material";

/**
 * The one write-result notice, anchored bottom-right so it shows wherever the user clicked. A success hides
 * itself after 6 s; an error stays until closed. Clicking away does not close it.
 */
export default function WriteNotice({ text, ok, onClose }: { text: string | null; ok: boolean; onClose: () => void }) {
  return (
    <Snackbar
      open={text !== null}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      autoHideDuration={ok ? 6000 : null}
      onClose={(_event, reason) => {
        if (reason !== "clickaway") onClose();
      }}
    >
      <Alert severity={ok ? "success" : "error"} variant="filled" onClose={onClose}>
        {text ?? ""}
      </Alert>
    </Snackbar>
  );
}
