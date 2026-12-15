"use client";

import { Button, Stack } from "@mui/material";
import { exportName, parseImport, sortKeys } from "@/lib/config-baseline";
import type { ConfigDraft } from "@/components/config/useConfigDraft";

/** Export the stored config as a JSON file, or load a JSON file into the draft. Neither sends (spec §8.7 item 3). */
export default function ImportExport({ draft }: { draft: ConfigDraft }) {
  const exportStored = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(sortKeys(draft.base), null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = exportName(new Date());
    link.click();
    URL.revokeObjectURL(url);
  };

  const importFile = async (file: File) => {
    const parsed = parseImport(await file.text());
    if ("error" in parsed) {
      draft.notify(parsed.error, false);
      return;
    }
    draft.replace(parsed.doc);
    draft.notify("Loaded into your changes. Review and confirm to store it.", true);
  };

  return (
    <Stack direction="row" spacing={2}>
      <Button variant="outlined" onClick={exportStored}>Export</Button>
      <Button variant="outlined" component="label">
        Import
        <input
          hidden
          type="file"
          accept=".json"
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file !== undefined) void importFile(file);
            e.target.value = "";
          }}
        />
      </Button>
    </Stack>
  );
}
