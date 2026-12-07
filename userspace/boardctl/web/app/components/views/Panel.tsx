import type { ReactNode } from "react";
import { Card, CardContent, type SxProps, type Theme } from "@mui/material";
import { SectionHeader } from "@/components/kit/SectionHeader";

type Props = {
  title: string;
  children: ReactNode;
  subtitle?: string;
  icon?: ReactNode;
  action?: ReactNode;
  accent?: string;
  sx?: SxProps<Theme>;
};

export function Panel({ title, children, subtitle, icon, action, accent, sx }: Props) {
  return (
    <Card sx={{ mb: 2, height: "100%", ...sx }}>
      <CardContent>
        <SectionHeader title={title} subtitle={subtitle} icon={icon} action={action} accent={accent} />
        {children}
      </CardContent>
    </Card>
  );
}
