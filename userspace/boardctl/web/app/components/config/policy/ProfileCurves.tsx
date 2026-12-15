"use client";

import { Autocomplete, Box, Button, Stack, TextField, Typography } from "@mui/material";
import CurveEditor from "@/components/CurveEditor";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { newCurve } from "@/lib/curve-config";
import { boundsOf, isManaged } from "@/lib/pages-model";
import { removeCurve, setCurve, type PolicyResult } from "@/lib/config-policy";
import type { Point } from "@/lib/curve";

type Obj = Record<string, unknown>;

const isObject = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);

/**
 * One card per curve of `profile`, sorted by key, and the Add a curve picker (spec §8.7). Each change is a
 * whole-policy result handed to `commit`; the input, hysteresis and hold fields are their own Fields.
 */
export default function ProfileCurves({ draft, policy, profile, commit }: {
  draft: ConfigDraft;
  policy: Obj;
  profile: string;
  commit: (result: PolicyResult) => void;
}) {
  const table = isObject(isObject(policy.profiles) ? policy.profiles[profile] : undefined)
    ? (policy.profiles as Obj)[profile] as Obj
    : {};
  const keys = Object.keys(table).sort();
  const base = ["clients", "policy", "profiles", profile];
  const addable = draft.suggestions.actuators.filter((k) => !Object.prototype.hasOwnProperty.call(table, k));

  const setPoints = (key: string, points: Point[], entry: Obj) =>
    commit(setCurve(policy, profile, key, { ...entry, points }));

  const add = (key: string) => {
    const bounds = boundsOf(draft.list, key);
    const curve = bounds === null
      ? { input: "", points: [[40, 0], [80, 100]] }
      : newCurve(bounds);
    commit(setCurve(policy, profile, key, curve));
  };

  return (
    <Stack spacing={2}>
      {keys.map((key) => {
        const entry = isObject(table[key]) ? table[key] as Obj : {};
        const bounds = boundsOf(draft.list, key);
        const actuator = isObject(draft.list) && isObject(draft.list.actuators) ? draft.list.actuators[key] : undefined;
        const unit = isObject(actuator) && typeof actuator.unit === "string" ? actuator.unit : undefined;
        const points = Array.isArray(entry.points) ? entry.points as Point[] : [];
        return (
          <Stack key={key} spacing={1} sx={{ border: 1, borderRadius: 1, p: 2 }}>
            <Typography variant="subtitle2">{key}</Typography>
            {!isManaged(draft.doc, key) && (
              <Typography variant="caption">Not managed, so this curve drives nothing.</Typography>
            )}
            <Field host={draft} path={[...base, key, "input"]} />
            {bounds === null ? (
              <Field host={draft} path={[...base, key, "points"]} />
            ) : (
              <Box data-config-path={JSON.stringify([...base, key, "points"])}>
                <CurveEditor
                  label={key}
                  points={points}
                  bounds={bounds}
                  unit={unit}
                  onChange={(next) => setPoints(key, next, entry)}
                />
              </Box>
            )}
            <Field host={draft} path={[...base, key, "hysteresis"]} />
            <Field host={draft} path={[...base, key, "hold_s"]} />
            <Box>
              <Button variant="outlined" onClick={() => commit(removeCurve(policy, profile, key))}>Remove curve</Button>
            </Box>
          </Stack>
        );
      })}
      <Autocomplete
        options={addable}
        value={null}
        onChange={(_, key) => {
          if (typeof key === "string") add(key);
        }}
        renderInput={(params) => <TextField {...params} label="Add a curve" />}
      />
    </Stack>
  );
}
