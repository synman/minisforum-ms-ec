import { createTheme } from "@mui/material/styles";
import { BACKDROP, COLOR, DIVIDER, MONO, SANS, SURFACE, TABULAR, TEXT, cssGradient, tint } from "@/lib/tokens";

const tinted = (c: string) => ({ backgroundColor: tint(c, 0.16), color: c, border: `1px solid ${tint(c, 0.4)}` });

export const theme = createTheme({
  palette: {
    mode: "dark",
    primary:   { main: COLOR.cyan,   light: "#8BE0F7", dark: "#1B9CC4", contrastText: "#04121A" },
    secondary: { main: COLOR.violet, light: COLOR.lilac, dark: "#6C5CE7", contrastText: "#0B0820" },
    success:   { main: COLOR.green,  contrastText: "#04160E" },
    warning:   { main: COLOR.amber,  contrastText: "#1A1002" },
    error:     { main: COLOR.red,    contrastText: "#1A0308" },
    info:      { main: COLOR.blue,   contrastText: "#03101F" },
    background: { default: SURFACE.base, paper: SURFACE.paper },
    text: { primary: TEXT.primary, secondary: TEXT.secondary, disabled: TEXT.disabled },
    divider: DIVIDER,
    action: { hover: "rgba(148,163,184,0.08)", selected: "rgba(76,201,240,0.14)" },
  },
  shape: { borderRadius: 12 },
  typography: {
    fontFamily: SANS,
    fontSize: 13,
    h4: { fontSize: "2rem", fontWeight: 600, letterSpacing: "-0.02em", lineHeight: 1.1, ...TABULAR },
    h5: { fontSize: "1.5rem", fontWeight: 600, letterSpacing: "-0.01em", lineHeight: 1.15, ...TABULAR },
    h6: { fontSize: "1.05rem", fontWeight: 600 },
    subtitle1: { fontSize: "0.95rem", fontWeight: 600 },
    subtitle2: { fontSize: "0.8rem", fontWeight: 600 },
    body1: { fontSize: "0.875rem", ...TABULAR },
    body2: { fontSize: "0.8125rem", ...TABULAR },
    caption: { fontSize: "0.72rem", lineHeight: 1.4, ...TABULAR },
    overline: { fontSize: "0.68rem", fontWeight: 600, letterSpacing: "0.08em", lineHeight: 1.6 },
    button: { textTransform: "none", fontWeight: 600 },
  },
  components: {
    MuiCssBaseline: {
      styleOverrides: {
        body: { background: BACKDROP.page, backgroundAttachment: "fixed", ...TABULAR },
        "pre, code": { fontFamily: MONO },
        "*::-webkit-scrollbar": { width: 10, height: 10 },
        "*::-webkit-scrollbar-thumb": { backgroundColor: SURFACE.track, borderRadius: 8 },
      },
    },
    MuiPaper: { styleOverrides: { root: { backgroundImage: "none" }, outlined: { borderColor: DIVIDER } } },
    MuiCard: {
      defaultProps: { variant: "outlined" },
      styleOverrides: {
        root: {
          backgroundColor: SURFACE.paper, backgroundImage: BACKDROP.card, borderColor: DIVIDER, borderRadius: 14,
          transition: "border-color 160ms ease",
          "&:hover": { borderColor: tint(COLOR.cyan, 0.35) },
        },
      },
    },
    MuiCardContent: { styleOverrides: { root: { padding: 16, "&:last-child": { paddingBottom: 16 } } } },
    MuiChip: {
      styleOverrides: {
        root: { fontWeight: 600, borderRadius: 8, ...TABULAR },
        sizeSmall: { height: 22, fontSize: "0.72rem" },
        filled: { backgroundColor: SURFACE.raised, border: `1px solid ${DIVIDER}` },
      },
      variants: [
        { props: { variant: "filled", color: "primary" },   style: tinted(COLOR.cyan) },
        { props: { variant: "filled", color: "secondary" }, style: tinted(COLOR.violet) },
        { props: { variant: "filled", color: "success" },   style: tinted(COLOR.green) },
        { props: { variant: "filled", color: "warning" },   style: tinted(COLOR.amber) },
        { props: { variant: "filled", color: "error" },     style: tinted(COLOR.red) },
        { props: { variant: "filled", color: "info" },      style: tinted(COLOR.blue) },
      ],
    },
    MuiLinearProgress: {
      styleOverrides: {
        root: { height: 8, borderRadius: 999, backgroundColor: SURFACE.track },
        bar: { borderRadius: 999, backgroundImage: cssGradient("power") },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        root: { borderBottomColor: DIVIDER, padding: "8px 12px", ...TABULAR },
        head: {
          backgroundColor: SURFACE.raised, color: TEXT.secondary, fontSize: "0.68rem", fontWeight: 600,
          letterSpacing: "0.08em", textTransform: "uppercase", borderBottom: "none",
          "&:first-of-type": { borderTopLeftRadius: 8, borderBottomLeftRadius: 8 },
          "&:last-of-type": { borderTopRightRadius: 8, borderBottomRightRadius: 8 },
        },
      },
    },
    MuiTableRow: { styleOverrides: { root: { "&:hover td": { backgroundColor: "rgba(148,163,184,0.05)" }, "&:last-child td": { borderBottom: "none" } } } },
    MuiAppBar: {
      defaultProps: { elevation: 0, color: "transparent" },
      styleOverrides: { root: { backgroundImage: BACKDROP.appBar, borderBottom: `1px solid ${DIVIDER}`, backdropFilter: "blur(8px)" } },
    },
    MuiDrawer: { styleOverrides: { paper: { backgroundColor: SURFACE.rail, backgroundImage: "none", borderRight: `1px solid ${DIVIDER}` } } },
    MuiListItemButton: {
      styleOverrides: {
        root: {
          borderRadius: 8, margin: "2px 8px", padding: "6px 10px", color: TEXT.secondary,
          "&.Mui-selected": { backgroundImage: BACKDROP.navSelected, backgroundColor: "transparent", color: TEXT.primary, boxShadow: `inset 3px 0 0 ${COLOR.cyan}` },
          "&.Mui-selected:hover": { backgroundColor: "rgba(76,201,240,0.08)" },
        },
      },
    },
    MuiButton: {
      defaultProps: { disableElevation: true },
      styleOverrides: { root: { borderRadius: 8 } },
      variants: [{ props: { variant: "contained", color: "primary" }, style: { backgroundImage: cssGradient("power", 135), color: "#04121A" } }],
    },
    MuiToggleButton: { styleOverrides: { root: { textTransform: "none", fontWeight: 600, padding: "3px 12px", borderColor: DIVIDER, "&.Mui-selected": { backgroundColor: tint(COLOR.cyan, 0.16), color: COLOR.cyan } } } },
    MuiAlert: {
      styleOverrides: { root: { borderRadius: 10, border: `1px solid ${DIVIDER}` } },
      variants: [
        { props: { variant: "standard", severity: "info" },    style: tinted(COLOR.blue) },
        { props: { variant: "standard", severity: "success" }, style: tinted(COLOR.green) },
        { props: { variant: "standard", severity: "warning" }, style: tinted(COLOR.amber) },
        { props: { variant: "standard", severity: "error" },   style: tinted(COLOR.red) },
      ],
    },
    MuiAccordion: { defaultProps: { disableGutters: true, elevation: 0 }, styleOverrides: { root: { backgroundColor: "transparent", border: `1px solid ${DIVIDER}`, borderRadius: 10, "&:before": { display: "none" } } } },
    MuiTooltip: { styleOverrides: { tooltip: { backgroundColor: SURFACE.raised, border: `1px solid ${DIVIDER}`, fontSize: "0.72rem" } } },
    MuiDialog: { styleOverrides: { paper: { backgroundColor: SURFACE.paper, backgroundImage: BACKDROP.card, border: `1px solid ${DIVIDER}` } } },
    MuiSkeleton: { styleOverrides: { root: { backgroundColor: SURFACE.track } } },
  },
});

export const dataGridSx = {
  border: "none", fontSize: "0.8125rem", ...TABULAR,
  "& .MuiDataGrid-columnHeaders": { backgroundColor: SURFACE.raised, borderRadius: 8 },
  "& .MuiDataGrid-columnHeaderTitle": { fontSize: "0.68rem", fontWeight: 600, letterSpacing: "0.08em", textTransform: "uppercase", color: TEXT.secondary },
  "& .MuiDataGrid-cell": { borderColor: DIVIDER },
  "& .MuiDataGrid-row:hover": { backgroundColor: "rgba(148,163,184,0.05)" },
} as const;
