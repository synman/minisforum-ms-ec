"use client";

import { Button, Typography } from "@mui/material";
import { Panel } from "@/components/views/Panel";
import Field, { type FieldHost } from "@/components/config/Field";
import { getAt, type Path } from "@/lib/config-schema";

/** A section with no tailored panel: one generic field for its path, or the Add button when it is absent (§4.1). */
export default function GenericSection({ host, path, title }: { host: FieldHost; path: Path; title: string }) {
  const section = host.schema?.sections.find((s) => s.section[0] === path[0] && s.section[1] === path[1]);
  const absent = getAt(host.doc, path) === undefined;
  return (
    <Panel title={title}>
      {absent && section !== undefined ? (
        <>
          <Typography variant="body2">Not configured</Typography>
          <Button variant="outlined" onClick={() => host.set(path, section.default ?? {})}>
            Add this section
          </Button>
        </>
      ) : (
        <Field host={host} path={path} />
      )}
    </Panel>
  );
}
