"use client";

import { Button, Table, TableBody, TableCell, TableRow, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import VersionList from "@/components/config/baseline/VersionList";
import ImportExport from "@/components/config/baseline/ImportExport";
import type { ConfigDraft } from "@/components/config/useConfigDraft";
import { CORE_GROUPS } from "@/lib/config-sections";

const LOADED = "Loaded into your changes. Review and confirm to store it.";

/** The Versions and defaults tab (spec §8.7): past configs, reset to the system default, export and import. */
export default function Baseline({ draft }: { draft: ConfigDraft }) {
  const resetKeys = (keys: string[]) => {
    for (const key of keys) draft.reset([key]);
    draft.notify(LOADED, true);
  };
  const resetSection = (section: [string, string]) => {
    draft.reset(section);
    draft.notify(LOADED, true);
  };
  return (
    <>
      <VersionList draft={draft} />
      <Panel title="System default">
        <Typography variant="body2" sx={{ mb: 2 }}>
          The system default manages nothing: every fan, limit and clock stays with its BIOS, firmware or driver.
        </Typography>
        <Table size="small">
          <TableBody>
            {CORE_GROUPS.map((group) => (
              <TableRow key={group.group}>
                <TableCell>{group.title}</TableCell>
                <TableCell align="right">
                  <Button size="small" aria-label={`Reset ${group.title} to default`} onClick={() => resetKeys(group.keys)}>
                    Reset
                  </Button>
                </TableCell>
              </TableRow>
            ))}
            {(draft.schema?.sections ?? []).map((section) => (
              <TableRow key={section.section.join("/")}>
                <TableCell>{section.title}</TableCell>
                <TableCell align="right">
                  <Button
                    size="small"
                    aria-label={`Reset ${section.title} to default`}
                    onClick={() => resetSection(section.section)}
                  >
                    Reset
                  </Button>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        <Button variant="outlined" sx={{ mt: 2 }} onClick={() => { draft.replace(draft.defaultsDoc); draft.notify(LOADED, true); }}>
          Reset everything to the system default
        </Button>
      </Panel>
      <Panel title="Export and import">
        <ImportExport draft={draft} />
      </Panel>
    </>
  );
}
