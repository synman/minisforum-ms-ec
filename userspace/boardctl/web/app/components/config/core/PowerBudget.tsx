"use client";

import { Alert, Box, FormControlLabel, Radio, RadioGroup, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field from "@/components/config/Field";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { asObject } from "@/lib/board-model";
import { getAt, nodeAt, type Path, type SchemaNode } from "@/lib/config-schema";
import { BUDGET_GROUP } from "@/lib/pages-model";

const BLACKWELL = "nvml-gpu/blackwell_power_limit_w";
const ADA = "nvml-gpu/ada_power_limit_w";

/** Power budget: the four budget keys, the GPU share of the budget and the one line that sums them (spec §8.7). */
export default function PowerBudget({ draft }: { draft: ConfigDraft }) {
  const doc = asObject(draft.doc);
  const stored = Array.isArray(doc.manage) ? doc.manage.map(String) : [];
  const inactive = !BUDGET_GROUP.every((k) => stored.includes(k));
  const sharesSet = typeof doc.split_w === "object" && doc.split_w !== null;
  const shareFaults = draft.faults.filter((f) => f.path.length === 1 && f.path[0] === "split_w");

  const num = (path: Path): number => {
    const v = getAt(draft.doc, path) ?? getAt(draft.defaultsDoc, path);
    return typeof v === "number" ? v : 0;
  };
  const shareNode = (key: string): SchemaNode => {
    const base = draft.schema ? nodeAt(draft.schema, ["split_w", key]) : null;
    return { ...(base ?? { type: "number" }), unit: "W" };
  };
  const chooseShares = (value: string) => {
    draft.set(["split_w"], value === "set" ? { [BLACKWELL]: 0, [ADA]: 0 } : null);
  };

  return (
    <Panel title="Power budget">
      {inactive && <Alert severity="info" sx={{ mb: 2 }}>The power budget is not active: its four keys are not managed.</Alert>}
      {(["budget_w", "budget_min_w", "pl1_w", "pl2_min_w", "pl2_max_w"] as const).map((key) => (
        <Field key={key} host={draft} path={[key]} />
      ))}
      <Box data-config-path={JSON.stringify(["split_w"])}>
        <RadioGroup value={sharesSet ? "set" : "read"} onChange={(e) => chooseShares(e.target.value)}>
          <FormControlLabel value="read" control={<Radio />} label="Read the shares from the rtx-power files" />
          <FormControlLabel value="set" control={<Radio />} label="Set the shares here" />
        </RadioGroup>
        {sharesSet && (
          <>
            <Field host={draft} path={["split_w", BLACKWELL]} node={shareNode(BLACKWELL)} label="Blackwell" />
            <Field host={draft} path={["split_w", ADA]} node={shareNode(ADA)} label="Ada" />
            <Typography variant="caption" component="div">
              {`Blackwell ${num(["split_w", BLACKWELL])} W + Ada ${num(["split_w", ADA])} W + PL2 up to ${num(["pl2_max_w"])} W = ${
                num(["split_w", BLACKWELL]) + num(["split_w", ADA]) + num(["pl2_max_w"])
              } W of the ${num(["budget_w"])} W budget.`}
            </Typography>
          </>
        )}
        {shareFaults.map((f, i) => (
          <Typography key={i} variant="caption" color="error" component="div">{f.message}</Typography>
        ))}
      </Box>
    </Panel>
  );
}
