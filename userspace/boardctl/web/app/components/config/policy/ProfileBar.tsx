"use client";

import { useState } from "react";
import {
  Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, MenuItem, Stack, TextField,
} from "@mui/material";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { addProfile, copyProfile, deleteProfile, renameProfile, switchProfile, type PolicyResult } from "@/lib/config-policy";

type Obj = Record<string, unknown>;
type DialogMode = "New" | "Copy" | "Rename";

/**
 * The profile selectors and the New, Copy, Rename and Delete buttons (spec §8.7). `policy` is the clients.policy
 * value; `editing` is the profile whose curves are shown. Every result goes through `commit`.
 */
export default function ProfileBar({ draft, policy, editing, onEditing, commit }: {
  draft: ConfigDraft;
  policy: Obj;
  editing: string;
  onEditing: (name: string) => void;
  commit: (result: PolicyResult) => void;
}) {
  const profiles = Object.keys(isObject(policy.profiles) ? policy.profiles : {});
  const active = typeof policy.profile === "string" ? policy.profile : "";
  const [mode, setMode] = useState<DialogMode | null>(null);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);

  const open = (next: DialogMode) => {
    setMode(next);
    setName("");
    setError(null);
  };

  const save = () => {
    if (mode === null) return;
    const result = mode === "New"
      ? addProfile(policy, name)
      : mode === "Copy"
        ? copyProfile(policy, editing, name)
        : renameProfile(policy, editing, name);
    if ("error" in result) {
      setError(result.error);
      return;
    }
    commit(result);
    onEditing(name);
    setMode(null);
  };

  const remove = () => {
    const result = deleteProfile(policy, editing);
    if ("error" in result) {
      draft.notify(result.error, false);
      return;
    }
    commit(result);
  };

  return (
    <Stack spacing={2}>
      <Stack direction="row" spacing={2} sx={{ alignItems: "center", flexWrap: "wrap" }}>
        <Box data-config-path={JSON.stringify(["clients", "policy", "profile"])}>
          <TextField
            select
            label="Active profile"
            value={active}
            onChange={(e) => commit(switchProfile(policy, e.target.value))}
          >
            {profiles.map((p) => <MenuItem key={p} value={p}>{p}</MenuItem>)}
          </TextField>
        </Box>
        <TextField select label="Editing" value={editing} onChange={(e) => onEditing(e.target.value)}>
          {profiles.map((p) => <MenuItem key={p} value={p}>{p}</MenuItem>)}
        </TextField>
        <Button variant="outlined" onClick={() => open("New")}>New</Button>
        <Button variant="outlined" onClick={() => open("Copy")}>Copy</Button>
        <Button variant="outlined" onClick={() => open("Rename")}>Rename</Button>
        <Button variant="outlined" onClick={remove}>Delete</Button>
      </Stack>
      <Dialog open={mode !== null} fullWidth maxWidth="xs" onClose={() => setMode(null)}>
        <DialogTitle>{mode === null ? "" : `${mode} profile`}</DialogTitle>
        <DialogContent>
          <TextField
            autoFocus
            fullWidth
            label="Profile name"
            value={name}
            error={error !== null}
            helperText={error ?? undefined}
            onChange={(e) => {
              setName(e.target.value);
              setError(null);
            }}
            margin="dense"
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setMode(null)}>Cancel</Button>
          <Button onClick={save}>Save</Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}

const isObject = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
