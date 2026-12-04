"use client";

import { useEffect, useRef } from "react";
import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Typography } from "@mui/material";

/** Shows the exact body that will be sent. Confirm sends it once; Cancel sends nothing. */
export default function PreviewConfirm({
  open,
  title,
  body,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  title: string;
  body: string;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const fired = useRef(false);
  useEffect(() => {
    if (open) fired.current = false;
  }, [open]);
  const confirm = () => {
    if (fired.current) return;
    fired.current = true;
    onConfirm();
  };
  return (
    <Dialog open={open} onClose={onCancel} fullWidth maxWidth="sm">
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <Typography variant="body2">Will send</Typography>
        <Box component="pre" sx={{ whiteSpace: "pre-wrap", wordBreak: "break-all", fontSize: 12 }}>{body}</Box>
      </DialogContent>
      <DialogActions>
        <Button onClick={onCancel}>Cancel</Button>
        <Button variant="contained" onClick={confirm}>Confirm</Button>
      </DialogActions>
    </Dialog>
  );
}
