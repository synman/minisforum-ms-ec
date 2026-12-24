// The web server's one log: lines on stderr, and a level that changes with no restart. Server-side only.
//
// BOARDCTL_WEB_LOG_LEVEL is the level at start, INFO unless it says DEBUG or WARNING. BOARDCTL_WEB_LOG_SWITCH names the
// switch file, looked at once a second at most, when a line is due. Its first line that is not blank or a comment is
// `LEVEL [until=<ISO time>]`. The rules are those of log_switch.py: a raised level always ends, 60 minutes after the
// file was written unless until= says otherwise; no switch hides a WARNING; a line that cannot be read changes nothing;
// and every change of level is itself logged at WARNING.
//
// A line holds fixed words, counts, statuses and error types. Never a token, a credential, a challenge, a request body
// or an error's own text.
import { readFileSync, statSync } from "node:fs";
import { processState } from "./process-state";

const LEVELS = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40 } as const;
export type Level = keyof typeof LEVELS;
type Fields = Record<string, string | number | boolean>;

export const LOOK_MS = 1000;
export const RAISED_MS = 60 * 60 * 1000;

const state = processState("log", () => ({
  level: null as Level | null, // the switch's level, or null at the start level
  until: null as number | null,
  seen: undefined as string | undefined, // the file's stamp at the last look; undefined before the first
  next: 0,
  last: new Map<string, string>(), // what each repeated event last said
}));

const switchPath = () => process.env.BOARDCTL_WEB_LOG_SWITCH || "/run/boardctl-web/log-switch";

function allowed(word: string | undefined): Level | null {
  const level = (word ?? "").toUpperCase();
  return level === "DEBUG" || level === "INFO" || level === "WARNING" ? level : null;
}

const startLevel = (): Level => allowed(process.env.BOARDCTL_WEB_LOG_LEVEL) ?? "INFO";

function shown(value: string | number | boolean): string {
  const text = String(value).slice(0, 80);
  return /^[\w./:+-]+$/.test(text) ? text : JSON.stringify(text);
}

function write(level: Level, module: string, message: string, fields: Fields): void {
  const tail = Object.entries(fields).map(([key, value]) => ` ${key}=${shown(value)}`).join("");
  process.stderr.write(`${new Date().toISOString()} ${level} boardctl_web.${module} pid=${process.pid} ${message}${tail}\n`);
}

/** The error's class, and the system's code when it has one, such as ECONNREFUSED. Never its text. */
export function errorType(error: unknown): string {
  if (!(error instanceof Error)) return typeof error;
  const code = (error as { code?: unknown }).code ?? (error.cause as { code?: unknown } | undefined)?.code;
  return typeof code === "string" ? `${error.name}:${code}` : error.name;
}

function move(level: Level | null, until: number | null, why: string): void {
  if (level === state.level && until === state.until) return;
  state.level = level;
  state.until = until;
  write("WARNING", "log", "log level changed", {
    why, now: level ?? startLevel(), until: until === null ? "none" : new Date(until).toISOString(),
  });
}

function parse(text: string, writtenAt: number): { level: Level; until: number | null } | null {
  const line = text.split("\n").map((l) => l.split("#", 1)[0].trim()).find((l) => l !== "");
  if (line === undefined) return null;
  const [word, end, ...rest] = line.split(/\s+/);
  const level = allowed(word);
  if (level === null || rest.length > 0) return null;
  if (end === undefined) {
    return { level, until: level === "DEBUG" || LEVELS[level] < LEVELS[startLevel()] ? writtenAt + RAISED_MS : null };
  }
  const iso = /^until=(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?)(Z|[+-]\d\d:\d\d)?$/.exec(end);
  const until = iso === null ? NaN : Date.parse(iso[1] + (iso[2] ?? "Z")); // no time zone is UTC
  return Number.isNaN(until) ? null : { level, until };
}

/** Applies the switch file. Never throws: a broken switch must not break a request. */
export function checkSwitch(now: number = Date.now(), force = false): void {
  if (!force && now < state.next) return;
  state.next = now + LOOK_MS;
  if (state.until !== null && now >= state.until) move(null, null, "expired");
  let seen = "none";
  try {
    const stat = statSync(/*turbopackIgnore: true*/ switchPath(), { throwIfNoEntry: false });
    seen = stat === undefined ? "none" : `${stat.mtimeMs}:${stat.size}`;
    if (seen === state.seen) return;
    if (stat === undefined) {
      move(null, null, "file removed");
    } else {
      // A stamp later than now counts as written now, so it lengthens nothing.
      const wanted = parse(readFileSync(/*turbopackIgnore: true*/ switchPath(), "utf8"), Math.min(stat.mtimeMs, now));
      if (wanted === null) write("WARNING", "log", "log switch refused", { allowed: "DEBUG,INFO,WARNING" });
      else if (wanted.until !== null && now >= wanted.until) {
        write("WARNING", "log", "log switch stale line ignored", { ended: new Date(wanted.until).toISOString() });
        move(null, null, "file");
      } else move(wanted.level, wanted.until, "file");
    }
  } catch (error) {
    seen = `error:${errorType(error)}`; // said once, not at every look
    if (seen !== state.seen) write("WARNING", "log", "log switch read failed", { error: errorType(error) });
  }
  state.seen = seen;
}

export function logger(module: string) {
  const at = (level: Level) => (message: string, fields: Fields = {}): void => {
    checkSwitch();
    if (LEVELS[level] >= LEVELS[state.level ?? startLevel()]) write(level, module, message, fields);
  };
  return { debug: at("DEBUG"), info: at("INFO"), warning: at("WARNING"), error: at("ERROR") };
}

/** True when `value` differs from the last one given for `event`. The browser polls, so a failure that lasts is said
 * once at its own level and at DEBUG after that. Events are fixed names, so the map cannot grow. */
export function changed(event: string, value: string): boolean {
  if (state.last.get(event) === value) return false;
  state.last.set(event, value);
  return true;
}

/** Test seam. */
export function resetLog(): void {
  Object.assign(state, { level: null, until: null, seen: undefined, next: 0 });
  state.last.clear();
}
