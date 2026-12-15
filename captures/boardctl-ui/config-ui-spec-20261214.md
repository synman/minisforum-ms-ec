# Config management spec — node-ms02-ultra-board-center-config-ui-tracker

Written 2026-12-15 by the main agent at repo HEAD `7225a702dc6a543f6859c60d60870608ee909b92`. No code changed. This file is the frozen contract for every packet after Config design spec. A builder holds one packet section (§P2 to §P14) plus the sections that packet names under "Read". Where this file and the code disagree on a line number, the name wins; where they disagree on behaviour, stop.

Operator words this spec serves (verbatim):
- "the config management aspects of the ui must be untuitive and encompass full config so that a person can easily manage all aspects of the features the solution exposes with safe (system default) baseline to build from" (2026-12-14 21:53 EST)
- "system (ms-02-ultra) and device (in our case the gpus /etc) system / bios / system defaults" (22:09 EST)
- "lets keep it in the web ui -- terminal ui just needs to be fully config driven" (22:10 EST)
- "Edit, applies at restart" (22:54 EST, for `socket` and `write_group`)

## §0 Rules every packet inherits

Hard rules, first because a builder may lose the rest:
1. Touch only the files your packet lists. A needed file outside the list is a stop.
2. No commit, no push, no deploy, no ssh. The main agent commits.
3. Change no live value. Tests use fakes and fixtures only.
4. No new npm or pip dependency. No new config key beyond those this spec names.
5. No secret value in any file. Fixtures use the fake ids of §5.4.
6. A schema states only a check the code already makes (§3). Add no bound. The one exception is the thirteen new `tui_*` keys, whose schema is exactly §9.2 (R18).
7. The core (`config.py`, `core.py`, `api.py`, `schema.py`, `versions.py`) imports no plugin and no client module (`policy`, `alerts`, `drift`, `tui`, `history`, `web`), and names none in a path.
8. Do not edit `web/app/lib/webauthn.ts`, `session.ts`, `lockout.ts`, `app/api/auth/`, `src/ms_ec.c`, or any plugin's read or write code.
9. Every name, string, op, path and JSON shape in this spec is exact. Copy it; do not improve it.
10. If a detail is missing: take the default stated in your packet's "If a detail is missing" line, and record it in your receipt.

Commands. Python tests: `~/.virtualenvs/main/bin/python3 -m pytest -q -p no:cacheprovider <file>` from the repo root. Web tests: `npx vitest run <file>` and `npx tsc --noEmit`, both in `userspace/boardctl/web/app`. Full suite before a receipt: `~/.virtualenvs/main/bin/python3 -m pytest -q -p no:cacheprovider`, `npx vitest run`, `npx tsc --noEmit`. Baseline at `7225a70`: pytest 1899 passed, 4 skipped; vitest 37 files, 511 passed; tsc exit 0.

Style. Python: stdlib only, the file's existing style, a docstring on each new function. TypeScript: the app's existing style; pure logic in `lib/`, React in `components/`; colours only from `lib/tokens.ts` (`tests/no-literal-colours.test.ts` enforces it); MUI components already in `package.json` only.

Paths. `B/` means `userspace/boardctl/`. `W/` means `userspace/boardctl/web/app/`. The README is `README.md` at the repo root.

## §0.1 Rulings made in this spec (each one line, with the reason)

| # | Ruling | Why |
|---|---|---|
| R1 | Paths in faults and schemas are arrays of segments, never dotted strings | actuator keys hold both `/` and `.` |
| R2 | The load path (`config.check`) stays core-only with today's texts; section checks bind at the write gate and the check op | a section fault must never keep the board from loading its config |
| R3 | The write gate refuses only faults the stored entry does not already have ("a write may not add a fault") | a fault stored before this feature must not break take control, which sends a whole document |
| R4 | A section with no schema file is unchecked and gets a raw JSON editor; a broken schema file is skipped and named | a removed module takes its schema with it; a feature fails alone |
| R5 | Section schema files carry their own test cases; the module's own test file reads them | removing a module removes its schema, cases and test with no diff elsewhere |
| R6 | The power budget keys keep their built-in numbers in the default document | they are inert while `manage` is empty (`core.py` `_group_on`, `_set_split`, `_plan_group`), so the board stays on firmware; no number can mean "BIOS value" |
| R7 | Section defaults: policy = one empty profile named `default`; drift = no checks; ui = nothing hidden; alerts, lanes and nvbios = absent | each is the value under which its module does nothing; alerts has no valid empty form (its ids are required) |
| R8 | A version is recorded on every daemon write of the entry (`_commit`), not only `config_put` | one hook; otherwise a persisted Set would later be mislabelled "changed outside the daemon" |
| R9 | The version ring holds 50, a constant `versions.VERSIONS_MAX`, not a config key | a new core key would change the 24-key census |
| R10 | The web draft is a list of edits over the stored document, not a copy of it | on a stale signature the edits replay on the new document; a kept copy would silently undo someone else's change |
| R11 | The browser checks every rule except `regex_one_group`; the check op is the authority and runs before every preview | Python and JavaScript regex differ; one table (`config_faults.json`) pins that both name the same fault |
| R12 | The terminal dashboard's new keys are named `tui_*` under `clients.ui` and drive the terminal only | a shared name would oblige the web dashboards to obey it, and no packet owns that |
| R13 | Reading-name families the terminal parses by pattern (`cpu/util.cpu<N>_pct`, `cpu/freq.policy<N>.cur_mhz`, `cpu/rapl.package*.power_w`, `cpu/load.*`, `cpu/util.total_pct`) stay in code | they are the cpu plugin's key grammar, not a display choice |
| R14 | Restore, import and reset all load a document into the draft; none sends | one send path, one Confirm |
| R15 | `plugins.<name>.enabled` is checked as a boolean at the write gate only | the load path accepts a non-boolean as on today (`plugin.py` `enabled`), and that must keep loading |
| R16 | A whole-config reset is offered, with a list of what it turns off, and still waits for Confirm | the operator asked for the baseline; §5.3 lists the effect |
| R18 | The thirteen `tui_*` keys are new, so their schema in §9.2 is their first check; the terminal applies the same rules in `display` and falls back on a miss | a new key has no earlier code check to copy, and a bad value must not blank a pane |
| R17 | The read-only JSON view of the Config page is removed, and the seven tests of it are replaced or deleted (§P9) | the page it tested no longer exists; the stored document stays readable through Export |

## §1 Key census

Every key, its section tab, control, unit, default kind, default and owning packet. "Kind": `device` = carries a board or device value; `daemon` = daemon-side only; `display` = UI only. "Default" is the value in the system default document (§5); "unset" means the key is absent there.

### §1.1 Core keys (24, `config.py` `DEFAULTS`)

| Key | Label | Help (shown under the control) | Type · check | Unit | Kind | Default | Tab · panel | Web packet |
|---|---|---|---|---|---|---|---|---|
| `manage` | Managed keys | Keys boardctl may drive. A key not listed here stays with its BIOS, firmware or driver. The four power budget keys count only when all four are listed. | list of string, each `format: key` | — | device | `[]` | Board control · Managed keys and targets | Web core settings |
| `targets` | Stored targets | The value boardctl holds each managed key at. A managed key with no target follows its curve, floor or firmware. | map string → integer | per key | device | `{}` | same | same |
| `overrides` | Budget overrides | A stored Set on a power budget key. Kept apart from targets because the budget split is the request for those keys. | map string → integer | W | device | `{}` | same | same |
| `budget_w` | Power budget | The most the two RTX cards and the CPU may draw together: Blackwell + Ada + PL2. | number, `xmin` 0 | W | device | 285 | Board control · Power budget | same |
| `budget_min_w` | Lowest allowed budget | The power budget cannot be set under this. | number, `xmin` 0 | W | device | 180 | same | same |
| `pl1_w` | CPU long-term limit (PL1) | The CPU's sustained power limit. Held at or under PL2. | number, `xmin` 0 | W | device | 90 | same | same |
| `pl2_min_w` | CPU short-term floor (PL2 min) | PL2 never goes under this, even when the budget does not fit. | number, `xmin` 0 | W | device | 90 | same | same |
| `pl2_max_w` | CPU short-term ceiling (PL2 max) | PL2 never goes over this. | number, `xmin` 0 | W | device | 110 | same | same |
| `split_w` | GPU share of the budget | Watts for each RTX card. Not set: the shares are read from `/etc/rtx-power.conf` and `/etc/rtx-power-ada.conf`. | `null_ok` object, exactly the two keys `nvml-gpu/blackwell_power_limit_w` and `nvml-gpu/ada_power_limit_w`, each number `xmin` 0 | W | device | `null` | same | same |
| `trips` | Over-temperature trips | A reading at or over its limit trips the board: every managed cooling key goes to full and the power budget is handed back. | map string → number | °C | device | `{}` | Board control · Thermal trips | same |
| `trip_hysteresis` | Trip clears this far below | A trip clears only after the reading falls this many degrees under its limit. | number, `min` 0 | °C | device | 5 | same | same |
| `trip_clear_ticks` | Ticks below before a trip clears | The reading must stay below for this many ticks in a row. | integer, `min` 1 | ticks | device | 3 | same | same |
| `inputs` | Readings a key depends on | For each managed key, the readings that must be readable. If one is missing the key goes to its safe state. | map string → list of string | — | device | `{}` | same | same |
| `tick_s` | Tick | How often the daemon reads and drives the board. | number, `min` 0.01 | s | daemon | 1.0 | Board control · Daemon | same |
| `tick_cap_s` | Longest allowed tick | The tick cannot be set over this. A budget key is put back within one tick. | number, `xmin` 0 | s | daemon | 5.0 | same | same |
| `refresh_s` | Actuator table refresh | How often a plugin's actuator table is read again. | number, `min` 0 | s | daemon | 5.0 | same | same |
| `vault_check_s` | Full config check | The stored config is decrypted and compared at most this often when its file has not changed. | number, `xmin` 0 | s | daemon | 60.0 | same | same |
| `journal_max_bytes` | Journal size | The journal rolls over to `journal.1` at this size. | integer, `xmin` 0 | bytes | daemon | 10485760 | same | same |
| `journal` | Journal file | Where the daemon appends its journal. Applies at once. | string | path | daemon | `/var/lib/boardctl/journal.jsonl` | Board control · Paths and access | same |
| `plugins_dir` | Plugins folder | The folder plugins are discovered in. Changing it releases every key and loads the plugins found there. | string | path | daemon | the installed `plugins` folder (`config.py:39`) | same | same |
| `socket` | Socket path | The Unix socket every client talks to. Applies when the daemon next starts. Every client must then use the new path. | string, `restart: true` | path | daemon | `/run/boardctl/boardctl.sock` | same | same |
| `write_group` | Write group | Members of this group may change the board. The membership check applies at once; the socket file's group applies when the daemon next starts. | string, `restart: true` | group | daemon | `boardctl` | same | same |
| `plugins` | Plugins | One entry per plugin: on or off, plus that plugin's own settings. | map string → object (`extra: keep`) | — | device | `{}` | Modules · Plugin settings (on and off stays on the Plugins page too) | Web module settings |
| `clients` | Client sections | Settings of the programs that run beside the daemon. The daemon never reads inside them. | map string → object (`extra: keep`), `max_json_chars` 65536 | — | per section | see §1.2 | Policy profiles; Modules | Web policy profiles; Web module settings |

As built at `ee07009`: the six map keys (`targets`, `overrides`, `trips`, `inputs`, `plugins`, `clients`) also carry `"keys": {"type": "string"}`, restating the old `_all` check that keys are strings; `clients` carries `kind` `device`; and the `trips` help says "cooling key", since the core may name no plugin (`test_core_names_no_plugin`).

Cross-key rules (`config.py:131-137`), stated as object rules on the core node: `tick_s` ≤ `tick_cap_s`; `pl2_min_w` ≤ `pl2_max_w`; `budget_min_w` ≤ `budget_w`.

### §1.2 Section keys

| Section | Key | Label | Type · check (source) | Unit | Kind | Default | Tab · panel | Web packet |
|---|---|---|---|---|---|---|---|---|
| `clients.policy` | `period_s` | Policy loop period | number 0.5–60, finite (`policy.py:88`) | s | daemon | 2 | Policy profiles | Web policy profiles |
| | `dwell_s` | Shortest time between changes | number 0–600, finite (`:90`) | s | daemon | 10 | same | same |
| | `profile` | Active profile | string, names a key of `profiles` (`:95`) | — | device | `default` | same | same |
| | `profiles` | Profiles | map name → map actuator key (`format: key`) → curve (`:97-101`, `:50-72`) | — | device | `{"default": {}}` | same | same |
| `clients.alerts` | `account_id` | Signal account id | string, `min_len` 1, required (`alerts.py:119`) | — | daemon | unset | Modules · Alerts | Web module settings |
| | `group_id` | Signal group id | string, `min_len` 1, required | — | daemon | unset | same | same |
| | `session` | Sender session | string, pattern `[A-Za-z0-9._-]+@[A-Za-z0-9._-]+`, required (`:123`) | — | daemon | unset | same | same |
| | `period_s` | Alert loop period | integer 5–86400 (`:115`) | s | daemon | 15 | same | same |
| | `min_gap_s` | Shortest gap between sends | integer, `min` 0 (`:117`) | s | daemon | 300 | same | same |
| `clients.drift` | `period_s` | Drift check period | integer 10–86400 (`drift.py:93`) | s | daemon | 60 | Modules · Firmware drift checks | same |
| | `checks` | Checks | list, `unique_by` `name`, of objects with exactly `name`, `path`, `regex` (`format: regex_one_group`), `expect`, `plugins` (list of string) (`:95-120`) | — | device | `[]` | same | same |
| `clients.ui` | `hide_fans` | Hidden fans | list of string | — | display | `[]` | Modules · Display | same |
| | `fan_rpm` | Fan speed range | map duty key → object with optional `min`, `max` numbers | rpm | display | `{}` | same | same |
| | `tui_*` (13 keys) | see §9 | see §9 | — | display | unset; the terminal falls back to today's values | Modules · Display (Terminal dashboard group) | same |
| `plugins.<any>` | `enabled` | On | boolean (R15) | — | device | unset; the plugin's own `default_enabled` | Plugins page switch; Modules · Plugin settings | Web module settings |
| `plugins.lanes` | `lanes` | LLM lanes | map name (`min_len` 1) → `any_of` [integer 1–65535, object `host` (`format: lane_host`), `port` integer 1–65535, optional `auth_file` (`format: abs_path`)] (`plugins/lanes/__init__.py:126-153`) | — | daemon | unset | Modules · Plugin settings | same |
| `plugins.nvbios` | `paths` | VBIOS swap paths | object, optional string fields `lib_dir`, `override`, `backup_dir`, `log`, `state`, `swap_conf`, `base_conf`, `swap_script`, and `addresses` (map string → string); no other field (`plugins/nvbios/__init__.py:190-203`) | path | device | unset | same | same |

Live document, read 2026-12-15 00:33 EST on the Ultra through `cli config show` (read-only): top-level keys `budget_w`, `clients`, `inputs`, `manage`, `pl1_w`, `pl2_max_w`, `plugins`, `split_w`, `targets`, `tick_s`, `trip_hysteresis`, `trips`; client sections `alerts`, `drift`, `policy`, `ui`; 21 plugin entries, of which `lanes` and `nvbios` carry settings. Every live key is in this census. The Ultra runs `7225a70`.

## §2 Schema node format

One format serves the core table in `config.py` and every section data file. A node is a JSON object. `B/schema.py` (new, a frozen leaf: stdlib only, no I/O, no state) evaluates it. The browser's `W/lib/config-schema.ts` evaluates the same nodes.

### §2.1 Node fields

| Field | On | Meaning |
|---|---|---|
| `type` | every node | one of `number`, `integer`, `string`, `boolean`, `object`, `map`, `list`, `tuple`, `any_of`, `json` |
| `null_ok` | any | `true`: JSON `null` passes with no further check |
| `min`, `max` | number, integer | inclusive bounds: passes iff `value >= min`, `value <= max` |
| `xmin` | number, integer | exclusive lower bound: passes iff `value > xmin` |
| `finite` | number | `true`: NaN and ±Infinity fail |
| `min_len` | string | least length |
| `pattern` | string | the whole string must match (Python `re.fullmatch`, JS `new RegExp("^(?:" + p + ")$")`); only syntax both engines share |
| `format` | string | one of `key`, `abs_path`, `lane_host`, `regex_one_group` (§2.3) |
| `fields` | object | field name → node |
| `required` | object | list of field names that must be present |
| `extra` | object | `"refuse"` (default): a field not in `fields` is a fault; `"keep"`: allowed, never checked, kept on every write |
| `rules` | object | list of cross-field rules (§2.4) |
| `keys` | map | a string node every key must pass (optional) |
| `values` | map | the node every value must pass |
| `max_json_chars` | map | `len(json.dumps(value, separators=(",", ":")))` must not exceed it |
| `items` | list | the node every item must pass |
| `items` | tuple | a list of nodes; the value must be a list of exactly that length |
| `min_items`, `max_items` | list | length bounds |
| `unique_by` | list of objects | field name whose value must not repeat |
| `rising_by` | list of tuples | index; that element must strictly increase down the list |
| `options` | any_of | list of nodes; the value passes if any option yields no fault |
| `label`, `help`, `unit`, `group`, `control`, `suggest`, `restart`, `kind`, `default`, `null_label` | any | presentation only, never checked (§8.2) |

Type tests, exactly: `number` = `isinstance(v, (int, float)) and not isinstance(v, bool)`; `integer` = `isinstance(v, int) and not isinstance(v, bool)`; `string` = `str`; `boolean` = `bool`; `object` and `map` = `dict`; `list` and `tuple` = `list`; `json` = anything. In TypeScript: `number` = `typeof v === "number"`; `integer` = `Number.isInteger(v)`; JSON has no NaN, so `finite` is checked as `Number.isFinite`.

### §2.2 Faults

A fault is `{"path": [...], "code": "<code>", "message": "<text>"}`. `path` is the list of segments from the document root: strings for object and map keys, integers for list indexes. Path text for people is the segments joined with ` › ` (space, U+203A, space). `message` is `"<path text>: <template>"`, or the template alone when the path is empty.

Codes and templates (`schema.FAULT_TEXT`, a dict; `{x}` is filled from the node):

| Code | Template | Raised when |
|---|---|---|
| `type` | `must be {type}` | the type test fails; `{type}` is `a number`, `a whole number`, `text`, `true or false`, `an object`, `a list`, `a list of {n} items` (tuple) |
| `min` | `must be at least {min}` | below `min` |
| `max` | `must be at most {max}` | above `max` |
| `xmin` | `must be more than {xmin}` | not above `xmin` |
| `finite` | `must be a finite number` | `finite` and not finite |
| `min_len` | `must not be empty` | shorter than `min_len` |
| `pattern` | `does not have the form {pattern}` | pattern mismatch |
| `format` | per format, §2.3 | format check fails |
| `required` | `is required` | a required field is absent; the path ends in the field name |
| `extra` | `is not a setting of this section` | a field not in `fields` under `extra: refuse`; the path ends in the field name |
| `min_items` | `needs at least {min_items} entries` | list too short |
| `max_items` | `takes at most {max_items} entries` | list too long |
| `unique` | `repeats the {unique_by} "{value}"` | `unique_by` value seen before; the path ends in the item index |
| `rising` | `must be higher than the entry before it` | `rising_by` not strictly increasing; the path ends in the item index |
| `no_option` | `matches none of the allowed forms` | no `any_of` option passes |
| `too_long` | `is longer than {max_json_chars} characters` | `max_json_chars` exceeded |
| `le` | `must not be more than {b}` | rule `le` fails; the path ends in field `a` |
| `key_of` | `must name one of {map}` | rule `key_of` fails; the path ends in `field` |
| `unknown_key` | `is not a config key` | a top-level key outside `DEFAULTS` |
| `secret_name` | `is named like a secret; secrets stay in the vault` | `config.secret_names` lists the path |
| `not_object` | `the config must be a JSON object` | the document is not an object (empty path) |

Fill values, exact (both checkers): `{b}` of `le` is the value of field `b` in the object (`tick_s: must not be more than 5`); `{map}` of `key_of` is the keys of the named map, sorted, joined with `, `; `{value}` of `unique` is the repeated value; every other placeholder is the node field of the same name. As built in `B/schema.py` at `ee07009`.

Evaluation order inside one node: `null_ok`, then type (a type fault ends that node), then the node's own bounds in the table order above, then children in document order, then `rules`. Every fault is collected; nothing stops at the first. A map key that fails `keys` reports at path + [key].

### §2.3 Formats

| Format | Passes when | Template | Browser |
|---|---|---|---|
| `key` | the string contains `/` | `must be a key like plugin/name` | checked |
| `abs_path` | `os.path.isabs(v)` (browser: starts with `/`) | `must be an absolute path` | checked |
| `lane_host` | `v == "localhost"`, or `ipaddress.IPv4Address(v)` parses and is loopback or inside `172.16.0.0/12` | `must be localhost or an address in 127.0.0.0/8 or 172.16.0.0/12` | checked (four decimal octets, first 127, or first 172 and second 16–31) |
| `regex_one_group` | `re.compile(v).groups == 1`; any compile error fails | `must be a regular expression with exactly one group` | not checked (R11); the check op reports it |

### §2.4 Rules

- `{"rule": "le", "a": "<field>", "b": "<field>"}`: fails when both fields are present, both passed their own node, and `a > b`.
- `{"rule": "key_of", "field": "<field>", "map": "<field>"}`: fails when `field` is a string, `map` is an object, and `field`'s value is not one of `map`'s keys.

### §2.5 Worked examples

The curve node (used inside `clients.policy`):

```json
{"type": "object", "required": ["input", "points"], "extra": "refuse", "fields": {
  "input": {"type": "string", "format": "key", "label": "Input reading", "suggest": "readings"},
  "points": {"type": "list", "min_items": 2, "max_items": 16, "rising_by": 0, "control": "curve_points", "label": "Points",
             "items": {"type": "tuple", "items": [{"type": "number", "finite": true}, {"type": "integer"}]}},
  "hysteresis": {"type": "number", "min": 0, "finite": true, "label": "Hysteresis", "default": 0},
  "hold_s": {"type": "number", "min": 0, "max": 3600, "label": "Hold before lowering", "unit": "s", "default": 0}}}
```

| Value | Faults (path · code) |
|---|---|
| `{"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]]}` | none |
| `{"input": "temp", "points": [[45, 77], [60, 128]]}` | `["input"]` · `format` |
| `{"input": "ec/temp_cpu", "points": [[45, 77]]}` | `["points"]` · `min_items` |
| `{"input": "ec/temp_cpu", "points": [[60, 77], [45, 128]]}` | `["points", 1]` · `rising` |
| `{"input": "ec/temp_cpu", "points": [[45, 77.5], [60, 128]]}` | `["points", 0, 1]` · `type` |
| `{"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "note": 1}` | `["note"]` · `extra` |
| `{"points": [[45, 77], [60, 128]]}` | `["input"]` · `required` |

Seen from the document root the first fault's path is `["clients", "policy", "profiles", "balanced", "ec/pwm1", "input"]` and its message is `clients › policy › profiles › balanced › ec/pwm1 › input: must be a key like plugin/name`.

A lane (`any_of`): `8080` passes option 1; `{"host": "172.30.88.20", "port": 8080}` passes option 2; `{"host": "10.0.0.5", "port": 8080}` yields one fault, `no_option`, at the lane's path.

## §3 Rule coverage: every refusal the code makes today, and the construct that states it

| Source | Refusal today | Construct | Browser |
|---|---|---|---|
| `config.py:72` | `tick_s` number ≥ 0.01 | `number`, `min` 0.01 | yes |
| `:73,74,76-80` | number > 0 | `number`, `xmin` 0 | yes |
| `:75` | `journal_max_bytes` int > 0 | `integer`, `xmin` 0 | yes |
| `:81-82` | `split_w` None or exactly two keys, each number > 0 | `null_ok` object, both `required`, `extra: refuse`, each `number` `xmin` 0 | yes |
| `:83` | `refresh_s` number ≥ 0 | `number`, `min` 0 | yes |
| `:84,93-95` | string | `string` | yes |
| `:85` | `plugins` dict of dicts | `map`, values `object` `extra: keep` | yes |
| `:86` | `manage` list of strings with `/` | `list`, items `string` `format: key` | yes |
| `:87-88` | dict of ints | `map`, values `integer` | yes |
| `:89` | `inputs` dict of lists of strings | `map`, values `list` of `string` | yes |
| `:90` | `trips` dict of numbers | `map`, values `number` | yes |
| `:91` | `trip_hysteresis` number ≥ 0 | `number`, `min` 0 | yes |
| `:92` | `trip_clear_ticks` int ≥ 1 | `integer`, `min` 1 | yes |
| `:96` | `clients` dict of dicts within 65536 chars | `map`, values `object` `extra: keep`, `max_json_chars` 65536 | yes |
| `:118-119` | not an object | code `not_object`, in `config.faults` | yes |
| `:120-122` | unknown top-level key | code `unknown_key`, in `config.faults` | yes |
| `:123-125` | a name like a secret | code `secret_name`, in `config.faults` (`secret_names` unchanged) | yes (same word rule) |
| `:131,134,136` | three cross-key rules | `rules` `le` ×3 on the core node | yes |
| `policy.py:52` | profile curve key holds `/` | `map` `keys` `string` `format: key` | yes |
| `:54` | curve has `input` and `points`, no other field | `required`, `extra: refuse` | yes |
| `:56` | `input` holds `/` | `format: key` | yes |
| `:59` | 2 to 16 points | `min_items` 2, `max_items` 16 | yes |
| `:61` | each point `[finite number, int]` | `tuple` of `number finite`, `integer` | yes |
| `:65` | x strictly increases | `rising_by` 0 | yes |
| `:68` | hysteresis finite number ≥ 0 | `number`, `min` 0, `finite` | yes |
| `:71` | `hold_s` 0–3600 | `number`, `min` 0, `max` 3600 | yes |
| `:84` | section is an object | section node `object` | yes |
| `:88,90` | `period_s` 0.5–60, `dwell_s` 0–600, finite | `number` `min`/`max` `finite` | yes |
| `:93` | `profiles` is an object, required | `map`, `required` | yes |
| `:95` | `profile` a string naming a profile, required | `string`, `required`, rule `key_of` | yes |
| `:98` | each profile maps keys to curves | `map` of `map` | yes |
| `alerts.py:112` | section is an object | `object` | yes |
| `:115` | `period_s` int 5–86400 | `integer` `min` 5 `max` 86400 | yes |
| `:117` | `min_gap_s` int ≥ 0 | `integer` `min` 0 | yes |
| `:119-121` | ids non-empty strings, required | `string` `min_len` 1, `required` | yes |
| `:123` | `session` is `name@host` | `string` `pattern`, `required` | yes |
| `drift.py:90` | section is an object | `object` | yes |
| `:93` | `period_s` int 10–86400 | `integer` `min` 10 `max` 86400 | yes |
| `:96` | `checks` is a list, required | `list`, `required` | yes |
| `:101` | check names unique | `unique_by` `name` | yes |
| `:108` | a check has exactly five fields | `required` ×5, `extra: refuse` | yes |
| `:110-112` | four string fields | `string` ×4 | yes |
| `:113` | `plugins` list of strings | `list` of `string` | yes |
| `:115-120` | regex compiles with one group | `format: regex_one_group` | no (R11) |
| `lanes/__init__.py:126-139` | a lane is an int port 1–65535 or an object with `host`, `port`, optional `auth_file`, no other field | `any_of` of `integer` and `object` | yes |
| `:133` | host is localhost, loopback or 172.16/12 | `format: lane_host` | yes |
| `:137` | `auth_file` absolute when present | `null_ok` `string` `format: abs_path` | yes |
| `:146-148` | lane names non-empty | `map` `keys` `string` `min_len` 1 | yes |
| `nvbios/__init__.py:190,202` | `paths` keys are `configure` argument names (any other raises `TypeError`, faulting the plugin) | `object` `extra: refuse` listing the nine names | yes |

Two places where today's code accepts by ignoring and the schema reports a fault at the write gate only: a malformed lane map (the plugin shows no lanes) and a malformed `clients.ui` entry (the UIs skip it). Both are the Problem Statement's "stored without a check" cases. The policy section's `OverflowError` wrapper (`policy.py:79`) needs no construct: `finite` and the type tests reject what it guards.

Not in any schema: a range the code does not check. `nvbios.paths` values are typed `string` because `configure` treats them as paths; that is a type, not a bound.

## §4 Section schemas as data

### §4.1 File format and discovery

A section schema file is one JSON object:

```json
{"section": ["clients", "policy"], "title": "Policy", "owner": "policy.py",
 "default": {"period_s": 2, "dwell_s": 10, "profile": "default", "profiles": {"default": {}}},
 "schema": { ...node... },
 "cases": [{"name": "live shape", "value": { ... }, "ok": true}, {"name": "x falls", "value": { ... }, "ok": false}]}
```

- `section`: exactly two segments; the first is `clients` or `plugins`.
- `default`: the section's value in the system default document, or `null` for "absent there".
- `schema`: the node for the section's value. For a `plugins` section it describes the fields other than `enabled`.
- `cases`: inputs with the expected verdict. The core-side test asserts the schema's verdict equals `ok`; the module's own test asserts the module's check gives the same `ok`. One table, two readers (R5).

Discovery, `config.sections(plugins_dir)` (new, in `config.py`): reads, in sorted order, `<dir of config.py>/*.schema.json`, then `<plugins_dir>/*/config.schema.json`. It returns `(found, skipped)`: `found` maps `(seg0, seg1)` to the parsed file object; `skipped` maps the file's base name (for a plugin, `<plugin dir name>/config.schema.json`) to a reason string. A file is skipped when it cannot be read, is not JSON, lacks a field above, has a `section` of the wrong shape, repeats a section already found (`"duplicate of <first file>"`), or `schema.check_node` refuses its `schema`. Nothing is cached; nothing is written. The core names no module: it globs.

| Situation | Check op | Schema op | Web |
|---|---|---|---|
| Section present, schema file found | section checked | listed in `sections` | tailored form |
| Section present, no schema file | not checked | not listed | raw JSON editor under "Other sections", with the line "No schema is installed for this section." |
| Section absent, schema file found | no fault | listed | form shows "Not configured" and a button "Add this section" that inserts the file's `default`, or `{}` when `default` is null |
| Schema file skipped | section not checked | named in `skipped` | amber banner on the Config page: "A schema file could not be read: <name> (<reason>). Its section is not checked." |
| Module removed with its schema file | as "no schema file" | as "no schema file" | as "no schema file" |

Every plugin entry also passes the built-in node `config.PLUGIN_ENTRY` = `{"type": "object", "extra": "keep", "fields": {"enabled": {"type": "boolean", "label": "On"}}}`. For a plugin with a schema file the two are merged for that entry: `fields` = the file's fields plus `enabled`; `required`, `extra` and `rules` from the file.

### §4.2 The six files (content is exact)

`B/policy.schema.json`:

```json
{"section": ["clients", "policy"], "title": "Policy", "owner": "policy.py",
 "default": {"period_s": 2, "dwell_s": 10, "profile": "default", "profiles": {"default": {}}},
 "schema": {"type": "object", "extra": "refuse", "required": ["profile", "profiles"],
  "rules": [{"rule": "key_of", "field": "profile", "map": "profiles"}],
  "fields": {
   "period_s": {"type": "number", "min": 0.5, "max": 60, "finite": true, "default": 2, "unit": "s", "kind": "daemon", "label": "Policy loop period", "help": "How often the policy reads the board and sends fan and clock values."},
   "dwell_s": {"type": "number", "min": 0, "max": 600, "finite": true, "default": 10, "unit": "s", "kind": "daemon", "label": "Shortest time between changes", "help": "After the policy changes a key it waits this long before changing it again."},
   "profile": {"type": "string", "kind": "device", "label": "Active profile", "help": "The profile whose curves drive the board now."},
   "profiles": {"type": "map", "kind": "device", "label": "Profiles", "help": "Named sets of curves. Only the active one drives the board.",
    "values": {"type": "map", "keys": {"type": "string", "format": "key"},
     "values": {"type": "object", "required": ["input", "points"], "extra": "refuse", "fields": {
      "input": {"type": "string", "format": "key", "label": "Input reading", "suggest": "readings", "help": "The reading the curve follows."},
      "points": {"type": "list", "min_items": 2, "max_items": 16, "rising_by": 0, "control": "curve_points", "label": "Points", "help": "Input value, then the value to set. Between two points the value follows a straight line.",
       "items": {"type": "tuple", "items": [{"type": "number", "finite": true}, {"type": "integer"}]}},
      "hysteresis": {"type": "number", "min": 0, "finite": true, "default": 0, "label": "Hysteresis", "help": "The input must fall this far before the value is lowered."},
      "hold_s": {"type": "number", "min": 0, "max": 3600, "default": 0, "unit": "s", "label": "Hold before lowering", "help": "The value is lowered only after the curve has asked for less for this long."}}}}}}},
 "cases": [
  {"name": "default", "ok": true, "value": {"period_s": 2, "dwell_s": 10, "profile": "default", "profiles": {"default": {}}}},
  {"name": "one curve", "ok": true, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "hysteresis": 4}}}}},
  {"name": "hold curve", "ok": true, "value": {"profile": "a", "profiles": {"a": {"xe-b70-power/gt_min_mhz": {"input": "xe-b70-power/busy", "points": [[0, 400], [1, 2800]], "hold_s": 30}}}}},
  {"name": "profile not in profiles", "ok": false, "value": {"profile": "b", "profiles": {"a": {}}}},
  {"name": "no profiles", "ok": false, "value": {"profile": "a"}},
  {"name": "period too low", "ok": false, "value": {"period_s": 0.1, "profile": "a", "profiles": {"a": {}}}},
  {"name": "dwell too high", "ok": false, "value": {"dwell_s": 601, "profile": "a", "profiles": {"a": {}}}},
  {"name": "curve key without slash", "ok": false, "value": {"profile": "a", "profiles": {"a": {"pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]]}}}}},
  {"name": "input without slash", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "temp", "points": [[45, 77], [60, 128]]}}}}},
  {"name": "one point", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77]]}}}}},
  {"name": "seventeen points", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[1,1],[2,1],[3,1],[4,1],[5,1],[6,1],[7,1],[8,1],[9,1],[10,1],[11,1],[12,1],[13,1],[14,1],[15,1],[16,1],[17,1]]}}}}},
  {"name": "x not rising", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[60, 77], [45, 128]]}}}}},
  {"name": "y not whole", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77.5], [60, 128]]}}}}},
  {"name": "extra curve field", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "note": 1}}}}},
  {"name": "negative hysteresis", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "hysteresis": -1}}}}},
  {"name": "hold too long", "ok": false, "value": {"profile": "a", "profiles": {"a": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128]], "hold_s": 3601}}}}}]}
```

One known difference, accepted and outside the cases: `policy.py` lets an unknown top-level field through (it reads only four); the schema's `extra: refuse` reports it at the write gate. No case tests it.

`B/alerts.schema.json`:

```json
{"section": ["clients", "alerts"], "title": "Alerts", "owner": "alerts.py", "default": null,
 "schema": {"type": "object", "extra": "refuse", "required": ["account_id", "group_id", "session"], "fields": {
  "account_id": {"type": "string", "min_len": 1, "kind": "daemon", "label": "Signal account id", "help": "The Signal account the alerts are sent from, as node-signal-mcp names it."},
  "group_id": {"type": "string", "min_len": 1, "kind": "daemon", "label": "Signal group id", "help": "The Signal group that receives the alerts."},
  "session": {"type": "string", "pattern": "[A-Za-z0-9._-]+@[A-Za-z0-9._-]+", "kind": "daemon", "label": "Sender session", "help": "The session name sent with each alert, as name@host."},
  "period_s": {"type": "integer", "min": 5, "max": 86400, "default": 15, "unit": "s", "kind": "daemon", "label": "Alert loop period", "help": "How often the sender reads the board's status."},
  "min_gap_s": {"type": "integer", "min": 0, "default": 300, "unit": "s", "kind": "daemon", "label": "Shortest gap between sends", "help": "Alerts raised inside this gap wait and go out together."}}},
 "cases": [
  {"name": "full", "ok": true, "value": {"account_id": "00000000-0000-4000-8000-000000000000", "group_id": "0000000000000000", "session": "infra@example-host", "period_s": 15, "min_gap_s": 300}},
  {"name": "defaults for the two periods", "ok": true, "value": {"account_id": "a", "group_id": "g", "session": "a@b"}},
  {"name": "no account", "ok": false, "value": {"group_id": "g", "session": "a@b"}},
  {"name": "empty group", "ok": false, "value": {"account_id": "a", "group_id": "", "session": "a@b"}},
  {"name": "session without host", "ok": false, "value": {"account_id": "a", "group_id": "g", "session": "infra"}},
  {"name": "period a float", "ok": false, "value": {"account_id": "a", "group_id": "g", "session": "a@b", "period_s": 15.5}},
  {"name": "period too low", "ok": false, "value": {"account_id": "a", "group_id": "g", "session": "a@b", "period_s": 4}},
  {"name": "negative gap", "ok": false, "value": {"account_id": "a", "group_id": "g", "session": "a@b", "min_gap_s": -1}}]}
```

`B/drift.schema.json`:

```json
{"section": ["clients", "drift"], "title": "Firmware drift checks", "owner": "drift.py", "default": {"period_s": 60, "checks": []},
 "schema": {"type": "object", "extra": "refuse", "required": ["checks"], "fields": {
  "period_s": {"type": "integer", "min": 10, "max": 86400, "default": 60, "unit": "s", "kind": "daemon", "label": "Drift check period", "help": "How often each check reads its file."},
  "checks": {"type": "list", "unique_by": "name", "kind": "device", "label": "Checks", "help": "Each check reads a version string from a file. If it differs from the recorded value, the listed plugins are turned off.",
   "items": {"type": "object", "extra": "refuse", "required": ["name", "path", "regex", "expect", "plugins"], "fields": {
    "name": {"type": "string", "label": "Name"},
    "path": {"type": "string", "label": "File", "help": "The file the version is read from."},
    "regex": {"type": "string", "format": "regex_one_group", "label": "Pattern", "help": "A regular expression with one group. The group is the version."},
    "expect": {"type": "string", "label": "Recorded value", "help": "The version this board was verified with."},
    "plugins": {"type": "list", "items": {"type": "string"}, "suggest": "plugins", "label": "Plugins to turn off", "help": "Turned off when the file reads another version. Leave empty to only report."}}}}}},
 "cases": [
  {"name": "no checks", "ok": true, "value": {"period_s": 60, "checks": []}},
  {"name": "one check", "ok": true, "value": {"checks": [{"name": "driver", "path": "/sys/module/nvidia/version", "regex": "^(\\S+)", "expect": "1.0", "plugins": ["nvml-gpu"]}]}},
  {"name": "no checks field", "ok": false, "value": {"period_s": 60}},
  {"name": "period too low", "ok": false, "value": {"period_s": 9, "checks": []}},
  {"name": "missing field", "ok": false, "value": {"checks": [{"name": "driver", "path": "/x", "regex": "^(\\S+)", "expect": "1.0"}]}},
  {"name": "extra field", "ok": false, "value": {"checks": [{"name": "driver", "path": "/x", "regex": "^(\\S+)", "expect": "1.0", "plugins": [], "note": 1}]}},
  {"name": "name twice", "ok": false, "value": {"checks": [{"name": "a", "path": "/x", "regex": "(a)", "expect": "1", "plugins": []}, {"name": "a", "path": "/y", "regex": "(a)", "expect": "1", "plugins": []}]}},
  {"name": "regex with no group", "ok": false, "value": {"checks": [{"name": "a", "path": "/x", "regex": "abc", "expect": "1", "plugins": []}]}},
  {"name": "regex with two groups", "ok": false, "value": {"checks": [{"name": "a", "path": "/x", "regex": "(a)(b)", "expect": "1", "plugins": []}]}},
  {"name": "regex that does not compile", "ok": false, "value": {"checks": [{"name": "a", "path": "/x", "regex": "(a", "expect": "1", "plugins": []}]}},
  {"name": "plugins not a list", "ok": false, "value": {"checks": [{"name": "a", "path": "/x", "regex": "(a)", "expect": "1", "plugins": "nvml-gpu"}]}}]}
```

`B/ui.schema.json` (owner: none; the web app and the terminal dashboard read it; `tui_*` fields are in §9.2 and belong in this file's `fields`):

```json
{"section": ["clients", "ui"], "title": "Display", "owner": "", "default": {"hide_fans": [], "fan_rpm": {}},
 "schema": {"type": "object", "extra": "refuse", "fields": {
  "hide_fans": {"type": "list", "items": {"type": "string"}, "suggest": "actuators", "default": [], "kind": "display", "label": "Hidden fans", "help": "Fans left out of the fan lists, by duty key. A GPU card still shows its own fan."},
  "fan_rpm": {"type": "map", "suggest": "actuators", "default": {}, "kind": "display", "label": "Fan speed range", "help": "The lowest and highest speed of a fan, by duty key. Shown beside its speed.",
   "values": {"type": "object", "extra": "refuse", "fields": {"min": {"type": "number", "unit": "rpm", "label": "Lowest"}, "max": {"type": "number", "unit": "rpm", "label": "Highest"}}}},
  "...tui fields of §9.2 go here...": null}},
 "cases": [
  {"name": "default", "ok": true, "value": {"hide_fans": [], "fan_rpm": {}}},
  {"name": "live shape", "ok": true, "value": {"hide_fans": ["ec/pwm4"], "fan_rpm": {"nvml-fan/ada_fan": {"max": 8000}, "nvml-fan/blackwell_fan": {"min": 3600, "max": 7600}}}},
  {"name": "hide entry not text", "ok": false, "value": {"hide_fans": [4]}},
  {"name": "range not an object", "ok": false, "value": {"fan_rpm": {"ec/pwm1": 5000}}},
  {"name": "unknown setting", "ok": false, "value": {"theme": "dark"}}]}
```

The line `"...tui fields of §9.2 go here...": null` is a placeholder in this spec only; the real file holds the thirteen `tui_*` fields of §9.2 in its place, and three more cases: `{"name": "tui default period", "ok": true, "value": {"tui_period_s": 2}}`, `{"name": "tui period zero", "ok": false, "value": {"tui_period_s": 0}}`, `{"name": "tui fan row without duty", "ok": false, "value": {"tui_fans": [{"label": "CPU Fan"}]}}`.

`B/plugins/lanes/config.schema.json`:

```json
{"section": ["plugins", "lanes"], "title": "LLM lanes", "owner": "plugins/lanes", "default": null,
 "schema": {"type": "object", "extra": "keep", "fields": {
  "lanes": {"type": "map", "kind": "daemon", "label": "Lanes", "help": "The llama.cpp servers whose health and load are shown. A name, then a port on this host or a host, port and key file.",
   "keys": {"type": "string", "min_len": 1},
   "values": {"type": "any_of", "options": [
    {"type": "integer", "min": 1, "max": 65535, "label": "Port on this host"},
    {"type": "object", "extra": "refuse", "required": ["host", "port"], "label": "Host, port and key file", "fields": {
     "host": {"type": "string", "format": "lane_host", "label": "Host"},
     "port": {"type": "integer", "min": 1, "max": 65535, "label": "Port"},
     "auth_file": {"type": "string", "format": "abs_path", "null_ok": true, "label": "Key file", "help": "A file whose first line is sent as the bearer key. The key itself is never stored here."}}}]}}}},
 "cases": [
  {"name": "no lanes field", "ok": true, "value": {"enabled": true}},
  {"name": "empty lanes", "ok": true, "value": {"lanes": {}}},
  {"name": "port lane", "ok": true, "value": {"lanes": {"a": 8080}}},
  {"name": "host lane", "ok": true, "value": {"lanes": {"a": {"host": "172.30.88.20", "port": 8080, "auth_file": "/data/llm/secrets/api-keys"}}}},
  {"name": "port zero", "ok": false, "value": {"lanes": {"a": 0}}},
  {"name": "port true", "ok": false, "value": {"lanes": {"a": true}}},
  {"name": "lan host", "ok": false, "value": {"lanes": {"a": {"host": "10.0.0.5", "port": 8080}}}},
  {"name": "relative key file", "ok": false, "value": {"lanes": {"a": {"host": "localhost", "port": 8080, "auth_file": "keys"}}}},
  {"name": "extra lane field", "ok": false, "value": {"lanes": {"a": {"host": "localhost", "port": 8080, "tls": true}}}},
  {"name": "empty name", "ok": false, "value": {"lanes": {"": 8080}}},
  {"name": "lanes not an object", "ok": false, "value": {"lanes": [8080]}}]}
```

`B/plugins/nvbios/config.schema.json`:

```json
{"section": ["plugins", "nvbios"], "title": "VBIOS swap", "owner": "plugins/nvbios", "default": null,
 "schema": {"type": "object", "extra": "keep", "fields": {
  "paths": {"type": "object", "extra": "refuse", "kind": "device", "label": "Paths", "help": "Where the VBIOS swap finds its files. A path left out keeps the plugin's built-in value.", "fields": {
   "lib_dir": {"type": "string", "label": "Image folder", "default": "/usr/lib/firmware/nvidia/615.71.10/vbios-override/"},
   "override": {"type": "string", "label": "Module override file", "default": "/etc/modprobe.d/nvidia-vbios-override.conf"},
   "backup_dir": {"type": "string", "label": "Backup folder", "default": "/root/config-backups"},
   "log": {"type": "string", "label": "Swap log", "default": "/var/log/rtx-power.log"},
   "state": {"type": "string", "label": "State file", "default": "/var/lib/boardctl/nvbios/state.json"},
   "swap_conf": {"type": "string", "label": "Swap settings file", "default": "/var/lib/boardctl/nvbios/swap.conf"},
   "base_conf": {"type": "string", "label": "Base settings file", "default": "/etc/rtx-power.conf"},
   "swap_script": {"type": "string", "null_ok": true, "label": "Swap script", "help": "The script that swaps a card live. Not set: no live swap."},
   "addresses": {"type": "map", "values": {"type": "string"}, "label": "Card addresses", "help": "Card name, then its PCI address.", "default": {"blackwell": "0000:02:00.0", "ada": "0000:03:00.0"}}}}}},
 "cases": [
  {"name": "no paths", "ok": true, "value": {"enabled": true}},
  {"name": "live shape", "ok": true, "value": {"enabled": true, "paths": {"swap_script": "/opt/rtx-power/scripts/swap-live.sh"}}},
  {"name": "all nine names", "ok": true, "value": {"paths": {"lib_dir": "/a/", "override": "/b", "backup_dir": "/c", "log": "/d", "state": "/e/state.json", "swap_conf": "/f", "base_conf": "/g", "swap_script": "/h", "addresses": {"blackwell": "0000:02:00.0"}}}},
  {"name": "unknown path name", "ok": false, "value": {"paths": {"firmware": "/x"}}}]}
```

### §4.3 Module-side verdict, per section (what "the module's check gives the same `ok`" means)

| Section | Module test file | Module verdict for a case value `v` |
|---|---|---|
| `clients.policy` | `B/test_policy.py` | ok iff `policy.check_config(v)` does not raise `policy.ConfigError` |
| `clients.alerts` | `B/test_alerts.py` | ok iff `alerts.check_config({"clients": {"alerts": v}})[0] is not None` |
| `clients.drift` | `B/test_drift.py` | ok iff `drift.parse_config(v)` does not raise `drift.ConfigError` |
| `plugins.lanes` | `B/plugins/lanes/test_lanes.py` | with `m = v.get("lanes", {})`: ok iff `m == {}` or the plugin module's `_lanes_from(m)` is not empty |
| `plugins.nvbios` | `B/plugins/nvbios/test_nvbios.py` | with `p = v.get("paths", {})`: ok iff `set(p)` is a subset of the parameter names of `NvbiosPlugin.configure` (read with `inspect.signature`, minus `self`) |
| `clients.ui` | none (no module) | core-side only |

Each module test is one test method named `test_schema_cases_agree_with_this_module`. It opens its own schema file by a path built from `__file__`, loops over `cases` with `subTest(name=case["name"])`, and asserts the verdict above equals `case["ok"]`. It imports nothing from `config.py` or `schema.py`.

## §5 Daemon ops and the write gate

### §5.1 Ops (all read ops: no write permission needed; added to `api.py` `_do` before the `WRITE_OPS` test)

| Op | Request | Reply (inside `{"ok": true, ...}`) | Core method |
|---|---|---|---|
| `config_schema` | `{"op": "config_schema"}` | `{"core": <core node>, "plugin_entry": <PLUGIN_ENTRY>, "sections": [<file object without "cases">, ...], "skipped": {<name>: <reason>}, "fault_text": <FAULT_TEXT plus the format templates under keys "format:<name>">, "defaults": <config.defaults()>}`; `sections` sorted by `section` | `Core.config_schema()` |
| `config_check` | `{"op": "config_check", "doc": <any JSON>}` | `{"faults": [<fault>, ...], "blocking": [<fault>, ...]}`; nothing is stored, applied or journaled | `Core.config_check(doc)` |
| `config_defaults` | `{"op": "config_defaults"}` | `{"doc": <system default document>}` | `Core.config_defaults()` |
| `config_versions` | `{"op": "config_versions"}` | `{"versions": [<version header>, ...], "error": <str or null>}`, newest first | `Core.config_versions()` |
| `config_version` | `{"op": "config_version", "id": "<id>"}` | `{"id", "ts", "source", "outside", "sig", "doc"}`; a bad or unknown id is `Refused("refused: no config version <id>")`; an unreadable file is `Refused("refused: config version <id> is unreadable")` | `Core.config_version(id)` |

A missing `doc` or `id` field answers `missing field 'doc'` through the existing `KeyError` path. Request size: the socket handler reads one line of at most 65536 bytes (`api.py:125`), and the bridge refuses a longer encoded line with 413; so a document over about 64 KiB can be neither checked nor written. That limit exists today for `config_put`; nothing here changes it. The live document is under 8 KiB compact.

The core node (`config.SCHEMA`) is `{"type": "object", "extra": "refuse", "fields": {<24 keys per §1.1>}, "rules": [{"rule": "le", "a": "tick_s", "b": "tick_cap_s"}, {"rule": "le", "a": "pl2_min_w", "b": "pl2_max_w"}, {"rule": "le", "a": "budget_min_w", "b": "budget_w"}]}`. Each field node carries `label`, `help`, `unit`, `kind`, `group` and `default` from §1.1 (`default` equals `DEFAULTS[key]`; `plugins_dir` carries no `default`, since its value is the install path, and `config_schema`'s `defaults` reply gives it). `group` values: `managed`, `budget`, `trips`, `daemon`, `paths`, `plugins`, `clients`, as the panels of §1.1 (`inputs` is `trips`). `socket` and `write_group` carry `"restart": true`. `split_w` carries `"null_label": "Read the shares from the rtx-power files"`.

`config.py` functions (exact names and signatures):

| Function | Behaviour |
|---|---|
| `CHECKS` | stays a dict of 24 one-argument predicates, now built from `SCHEMA`: `CHECKS[key] = lambda v, n=node, k=key: not schema.faults(n, v, [k])` |
| `check(raw)` | unchanged behaviour and unchanged message texts (`config must be a JSON object`, `unknown key(s): ...`, `key(s) named like a secret: ...`, `bad value for <key>`, the three cross-key texts); it still raises at the first fault, in today's order |
| `faults(raw, sections=None)` | every fault, never raises. Not an object: one `not_object` fault. Else, in this order: one `unknown_key` per key outside `DEFAULTS` (sorted); one `secret_name` per path from a new helper `secret_paths(raw)`, which walks exactly as `secret_names` does but returns each hit as a list of segments (`secret_names` itself is unchanged); the faults of `schema.faults(SCHEMA, {**defaults(), **known}, [])` where `known` is `raw` minus unknown keys, with `extra` faults dropped; then, when `sections` is given (the `found` map of §4.1), for each `clients` or `plugins` entry of `raw` that is an object: the faults of its section node at path `[seg0, seg1]` (a plugin entry always gets `PLUGIN_ENTRY`, merged per §4.1) |
| `blocking(old_raw, new_raw, sections)` | `[f for f in faults(new_raw, sections) if (tuple(f["path"]), f["code"]) not in {(tuple(g["path"]), g["code"]) for g in faults(old_raw, sections)}]`; `old_raw` of `None` counts as `{}` |
| `sections(plugins_dir)` | §4.1 |
| `default_document(sections)` | §5.3 |

`Core` methods: `config_schema()` returns the reply of the table, calling `config.sections(self.cfg["plugins_dir"])`; `config_check(doc)` returns `{"faults": config.faults(doc, found), "blocking": config.blocking(self.doc, doc, found)}`; `config_defaults()` returns `{"doc": config.default_document(found)}`. Each takes `self.lock`. In file mode (`self.store is None`) all three still answer; `self.doc` is the checked config there.

### §5.2 The write gate (R2, R3)

| Path | Core faults | Section faults |
|---|---|---|
| Load (`_reload`, `_reload_vault`, boot fallback) | `config.check`, as today | never checked |
| `config_put` | `config.check` inside `_commit`, as today | before `_commit`: `bad = config.blocking(self.doc, doc, found)`; if `bad`, `raise self._refuse(f"refused: the config has {len(bad)} new fault(s): {bad[0]['message']}", source)`; nothing is written |
| persisted `set`, `clear`, `plugin` | as today | not checked (they cannot change a section, and `plugin` writes a boolean) |
| CLI `config edit`, `set`, `import` with the daemon up | through `config_put` | through `config_put` |
| CLI with the daemon down (`cli._write` direct store write) | `config_mod.check`, as today | `config_mod.blocking(store.read() or {}, new, config_mod.sections(config_mod.check(new)["plugins_dir"])[0])`; any → print `boardctl: refused: the config has <n> new fault(s): <first message>` to stderr, return 1 |
| CLI `config check FILE` (new subcommand) | prints one line per fault message from `config_mod.faults(doc, found)`; exit 0 with `boardctl: no faults` when none, else exit 1; reads only | same |

### §5.3 The system default document (`config.default_document(sections)`)

It is `config.defaults()`, then for every found section whose file has a non-null `default`: `doc[seg0][seg1] = deepcopy(default)`. With the six files of §4.2 the result is the 24 built-in values with `clients = {"drift": {"period_s": 60, "checks": []}, "policy": {"period_s": 2, "dwell_s": 10, "profile": "default", "profiles": {"default": {}}}, "ui": {"hide_fans": [], "fan_rpm": {}}}` and `plugins = {}`.

Why this is "system and device defaults" (operator ruling, 22:09 EST): `manage` is empty, so boardctl claims no key and writes nothing; `targets`, `overrides`, `trips` and `inputs` are empty; the one policy profile holds no curve; drift holds no check; alerts is absent. Every fan, limit, clock and VBIOS stays with its BIOS, firmware or driver. The budget numbers (`budget_w` 285 and the four beside it) stay at their built-in values and do nothing while `manage` lacks the four budget keys (R6). `plugins = {}` puts each plugin on its own `default_enabled`.

Kind of each default, as the tracker's stop condition asks: `device` keys default to "not managed" (`manage`, `targets`, `overrides`, `trips`, `inputs`, `split_w`, `plugins`, curves, drift checks, `nvbios.paths`) or to an inert built-in number (the five budget keys, `trip_hysteresis`, `trip_clear_ticks`); `daemon` keys take `DEFAULTS` or the module's own constant (`policy` 2 and 10, `alerts` 15 and 300, `drift` 60: the schema `default` of each equals that constant, and a test pins it); `display` keys default to nothing hidden.

What a reset of the whole config changes on a board like today's live one, which the web shows before Confirm (§8.7): every managed key is released to its BIOS, firmware or driver; stored targets and clock offsets are dropped; the power budget guard stops; the over-temperature trip is removed; the policy drives nothing; alerts stop; drift checks stop; fan display settings are cleared; every plugin returns to its built-in on or off state (on: `cpu`, `ec`, `hwmon-ro`, `nic`, `nvml-fan`, `storage`, `watchdog`, `xe-b70`; off: `amt`, `cpu-freq`, `cpu-power`, `cpu-power-mmio`, `ecoflow`, `igpu`, `lanes`, `nvbios`, `nvml-gpu`, `powerwatch`, `thermal`, `xe-b70-oc`, `xe-b70-power`).

"At default" for one field: with `d` = the default document's value at the field's path if it has one, else the node's `default` if declared, else "none": the field is at default when it is absent and `d` is "none" or the node declares a `default`, or when its value deep-equals `d`. Reset of one field: set it to the default document's value at its path; if the default document has no value there, remove the key.

### §5.4 Fixtures and the shared fault table

Fake ids for every fixture: account `00000000-0000-4000-8000-000000000000`, group `0000000000000000`, session `infra@example-host`. No fixture holds the live ids.

`B/config_live_like.json` (new, written by the main agent, not a builder, from a fresh read-only `cli config show` on the Ultra, with only `clients.alerts.account_id`, `group_id` and `session` replaced by the fake ids): the must-pass fixture. If its key set differs from §1's live census, stop.

`B/config_faults.json` (new): `{"cases": [{"name": str, "base": "default" | "live", "patch": [[<path>, <value>] | [<path>]], "faults": [{"path": [...], "code": str}], "web": bool}]}`. `base` names the starting document (`default` = `default_document`, `live` = `config_live_like.json`); each patch entry sets the value at a path, or removes it when it has no value; `faults` is the exact expected set of (path, code) from `config.faults`; `web: false` marks a case the browser does not report (only `regex_one_group`). Required cases (the builder writes at least these 25):

| name | base | patch | faults (path · code) | web |
|---|---|---|---|---|
| default is clean | default | none | none | true |
| live is clean | live | none | none | true |
| tick too small | default | `[["tick_s"], 0.001]` | `["tick_s"]` · `min` | true |
| tick not a number | default | `[["tick_s"], "1"]` | `["tick_s"]` · `type` | true |
| tick over its cap | default | `[["tick_s"], 9]` | `["tick_s"]` · `le` | true |
| budget zero | default | `[["budget_w"], 0]` | `["budget_w"]` · `xmin` (rule `le` is skipped: `budget_w` failed its own node) | true |
| budget under its floor | default | `[["budget_w"], 100]` | `["budget_min_w"]` · `le` | true |
| pl2 crossed | default | `[["pl2_min_w"], 200]` | `["pl2_min_w"]` · `le` | true |
| journal size a float | default | `[["journal_max_bytes"], 1.5]` | `["journal_max_bytes"]` · `type` | true |
| split with one key | default | `[["split_w"], {"nvml-gpu/ada_power_limit_w": 80}]` | `["split_w", "nvml-gpu/blackwell_power_limit_w"]` · `required` | true |
| manage entry without slash | default | `[["manage"], ["pwm1"]]` | `["manage", 0]` · `format` | true |
| target not whole | default | `[["targets"], {"ec/pwm1": 1.5}]` | `["targets", "ec/pwm1"]` · `type` | true |
| trip clear ticks zero | default | `[["trip_clear_ticks"], 0]` | `["trip_clear_ticks"]` · `min` | true |
| unknown top key | default | `[["colour"], 1]` | `["colour"]` · `unknown_key` | true |
| secret name | default | `[["clients", "ui", "api_token"], "x"]` | `["clients", "ui", "api_token"]` · `secret_name`; `["clients", "ui", "api_token"]` · `extra` | true |
| two faults at once | default | `[["tick_s"], "1"]`, `[["trip_clear_ticks"], 0]` | `["tick_s"]` · `type`; `["trip_clear_ticks"]` · `min` | true |
| policy profile missing | live | `[["clients", "policy", "profile"], "gone"]` | `["clients", "policy", "profile"]` · `key_of` | true |
| curve x falls | live | `[["clients", "policy", "profiles", "balanced", "ec/pwm1", "points"], [[60, 77], [45, 128]]]` | `[..., "points", 1]` · `rising` | true |
| alerts session bad | live | `[["clients", "alerts", "session"], "infra"]` | `["clients", "alerts", "session"]` · `pattern` | true |
| alerts id removed | live | `[["clients", "alerts", "group_id"]]` | `["clients", "alerts", "group_id"]` · `required` | true |
| drift regex two groups | live | `[["clients", "drift", "checks", 0, "regex"], "(a)(b)"]` | `["clients", "drift", "checks", 0, "regex"]` · `format` | false |
| ui unknown setting | live | `[["clients", "ui", "theme"], "dark"]` | `["clients", "ui", "theme"]` · `extra` | true |
| lane on a lan host | live | `[["plugins", "lanes", "lanes", "x"], {"host": "10.0.0.5", "port": 1}]` | `["plugins", "lanes", "lanes", "x"]` · `no_option` | true |
| plugin switch not boolean | live | `[["plugins", "ec", "enabled"], "yes"]` | `["plugins", "ec", "enabled"]` · `type` | true |
| section with no schema | default | `[["clients", "mystery"], {"anything": [1, 2]}]` | none | true |

`[..., "points", 1]` abbreviates the patch path plus `1`.

## §6 Config versions

New file `B/versions.py` (core code; stdlib only; functions, no class; every function takes the directory, so tests pass a temp dir):

| Name | Signature | Behaviour |
|---|---|---|
| `VERSIONS_MAX` | `50` | the ring's size |
| `DIR` | `"var/lib/boardctl/config-versions"` | under the core's `root`, beside `LAST_GOOD` |
| `ID_RE` | `re.compile(r"\d{13}-[0-9a-f]{12}\Z")` | the only ids accepted; guards the path |
| `newest_sig(directory)` | → `str` or `None` | the `sig` of the newest readable version; `None` when there is none |
| `record(directory, doc, sig, source, outside, now)` | → `id` or `None` | `None` (nothing written) when `sig == newest_sig(directory)`. Else writes `<id>.json` with `id = f"{int(now * 1000):013d}-{sig[:12]}"` and content `json.dumps({"id", "ts": now, "source", "outside", "sig", "doc"}, sort_keys=True)`: directory made with mode 0700, file written to `<id>.json.tmp` with mode 0600 then `os.replace`. Then deletes the oldest files beyond `VERSIONS_MAX` (by file name order). Raises `OSError` on failure |
| `listing(directory)` | → list of headers, newest first | a header is `{"id", "ts", "source", "outside", "sig", "bytes"}` (`bytes` = file size); a file that cannot be read or parsed gives `{"id": <from its name>, "unreadable": true}`; files whose name does not match `ID_RE` + `.json` are ignored; a missing directory gives `[]` |
| `read(directory, version_id)` | → the stored object | raises `KeyError` when the id fails `ID_RE` or the file is absent; `ValueError` when it is unreadable or not the stored shape |

`now` is wall time (`time.time()`); `sig` is the store's signature (sha256 hex of the entry text, `config.py:243`).

Core hooks (store mode only; in file mode nothing is recorded and both ops answer with an empty list and `"error": null`):

| # | State or event | What happens | Test name (in `B/test_versions.py`) |
|---|---|---|---|
| V1 | none stored, the daemon loads an entry (`_good`) | recorded: `source` `"found at start"`, `outside` false | `test_first_load_records_found_at_start` |
| V2 | entry unchanged at start: loaded `sig` equals `newest_sig` | nothing recorded | `test_unchanged_entry_records_nothing` |
| V3 | entry changed outside the daemon: `_good` loads a `sig` that differs from `newest_sig` | recorded: `source` `"outside the daemon"`, `outside` true | `test_outside_change_is_recorded_and_marked` |
| V4 | `config_put` succeeds | recorded: `source` = the op's source (`"uid <n>"`), `outside` false | `test_config_put_records_with_its_source` |
| V5 | a persisted `set`, `clear` or `plugin` writes the entry (`_commit`) | recorded: `source` `"daemon"`, `outside` false | `test_persisted_set_records_as_daemon` |
| V6 | ring part full | the new file is added, none deleted | `test_part_full_ring_keeps_all` |
| V7 | ring full (50 files) | the new file is written, then the oldest is deleted; 50 remain | `test_full_ring_drops_the_oldest` |
| V8 | write failed (`OSError`) | the config write stands and is applied; `self._note("versions", f"config version not saved: {exc.strerror}")` journals it once; `config_versions` answers `"error"` with that text until a later record succeeds (then `self._note("versions", None)`) | `test_failed_version_write_keeps_the_config` |
| V9 | file unreadable | listed with `"unreadable": true`; `config_version` on it is refused; it still counts toward the 50 | `test_unreadable_version_is_listed_and_refused` |
| V10 | the document names a secret (`config.secret_names(doc)` non-empty) | nothing recorded (the check runs in the core before `record`) | `test_secret_named_doc_writes_no_version` |
| V11 | `_commit` whose store write raises | nothing recorded | `test_refused_write_records_nothing` |
| V12 | a bad id (`../x`, empty, wrong shape) | `Refused("refused: no config version <id>")`, no file opened | `test_bad_id_opens_no_file` |

Wiring, exact: `Core._record_version(self, doc, sig, source, outside)` does V8 and V10 and calls `versions.record(os.path.join(self.root, versions.DIR), doc, sig, source, outside, time.time())`; it is skipped when `self.store is None` or `sig` is not a `str`. `_commit(self, doc, version_source="daemon", **where)` calls it after `self.sig` is read, with `self.sig`. `config_put` passes `version_source=source`. `_good` calls it in store mode before returning, with `source` `"found at start"` when `versions.newest_sig(...)` is `None`, else `"outside the daemon"` and `outside=True`; `record` itself makes V2 a no-op. Restore is not a daemon op: the web sends a `config_put` of the old document (tracker decision 2026-12-14).

## §7 Bridge and web routes

`B/web/bridge.py`: `OPS` gains `config_schema`, `config_check`, `config_defaults`, `config_versions`, `config_version` (13 ops). Its docstring line "B2 only the seven ops reach the socket" becomes "B2 only the ops in OPS reach the socket". Nothing else in the bridge changes: `forward` already passes any op in `OPS`.

`W/lib/bridge.ts`: `DAEMON_OPS` gains the same five, after `"journal"`; the comment above `daemonCall` that reads "Only the seven ops are allowed through." becomes "Only the ops in DAEMON_OPS are allowed through."

| Web route | Method | File | Sends | Notes |
|---|---|---|---|---|
| `/api/board/config/schema` | GET | `W/app/api/board/config/schema/route.ts` | `daemonCall({ op: "config_schema" })` | |
| `/api/board/config/check` | POST | `W/app/api/board/config/check/route.ts` | `daemonCall({ op: "config_check", doc: body.doc })` | body must be a JSON object with a `doc` field, else 400 `{"ok": false, "error": "body must be a JSON object with doc"}` |
| `/api/board/config/defaults` | GET | `W/app/api/board/config/defaults/route.ts` | `daemonCall({ op: "config_defaults" })` | |
| `/api/board/config/versions` | GET | `W/app/api/board/config/versions/route.ts` | no `id` query: `daemonCall({ op: "config_versions" })`; with `?id=<id>`: `daemonCall({ op: "config_version", id })` | `id` is passed as given; the daemon validates it |

Each route copies the shape of `W/app/api/board/status/route.ts`: `sessionUserFromRequest(request)` first, 401 `{ ok: false, error: "unauthorized" }` without a session, then `NextResponse.json(reply.body, { status: reply.status })`. The existing `/api/board/config` (GET, the stored document and its signature from the bridge's vault read) and `/api/board/write` (POST) are unchanged. `config_check` is a read op and never goes through `/api/board/write`.

The MCP server's tool table (`B/mcp/server.py`) and the terminal dashboard's `OPS` (`B/tui.py:85`) do not change.

## §8 Web app

### §8.1 The Config page

One page, `/config`, replaces the read-only view. Top to bottom:

1. Page header `Config` with the stale chip, as today.
2. Banners (MUI `Alert`, only when they apply), in this order:
   - severity `warning`, one per skipped schema file: `A schema file could not be read: <name> (<reason>). Its section is not checked.`
   - severity `warning`, when the stored document has faults: `The stored config has <n> fault(s). They do not block other changes.` followed by the fault messages as a list.
   - severity `info`, when edits were dropped on a replay: `<n> change(s) no longer apply and were dropped: <path text>, <path text>.`
3. Tabs (MUI `Tabs`, local state, first tab open): `Board control`, `Policy profiles`, `Modules`, `Versions and defaults`.
4. The open tab's body (§8.7).
5. The change bar: a `Paper` fixed to the bottom of the content area, shown only when there is at least one edit. Left text: `<n> change(s)`, and when faults block, ` · <m> fault(s)` in the error colour. Buttons: `Discard` (text button) and `Review changes` (contained). `Review changes` reads `Checking…` and is disabled while the check runs; it is disabled while faults block.
6. The review dialog (§8.5) and the one `WriteNotice`.

Nothing is sent by editing. The only write this page makes is the one `config_put` behind Confirm in the review dialog. Set, Clear, plugin switches and the curve dialog on the other pages keep working as they do today and are not touched.

The stored document is sparse: it holds only the keys someone set (the live one holds 12 of 24). A key absent from it is shown at its default with the `default` badge, and stays absent on a write unless edited.

### §8.2 Controls: one row per schema type (`W/components/config/Field.tsx`)

Every control renders inside a wrapper `div` carrying `data-config-path={JSON.stringify(path)}`. Above or beside it: the `label` (the last path segment when the node has none). Under it: `help` as secondary caption text, then the range text, then each fault message at exactly this path in the error colour. On the right: a `default` chip (outlined, small) when the field is at default (§5.3), else a `Reset` text button whose `aria-label` is `Reset <label> to default`.

| # | Node | Control | Details |
|---|---|---|---|
| C1 | `number` | MUI `TextField`, `inputMode: "decimal"` | `unit` as end adornment. Text that is not a number keeps the old value and shows `Enter a number.` under the field. Empty text on a field that is not required removes the key |
| C2 | `integer` | `TextField`, `inputMode: "numeric"` | as C1; text with a decimal point shows `Enter a whole number.` |
| C3 | `string` | `TextField` | with `suggest`: MUI `Autocomplete` `freeSolo` over the suggestion list |
| C4 | `boolean` | MUI `Switch` | label to its right |
| C5 | any node with `null_ok` | a `Checkbox` labelled `null_label` (default `Not set`) above the inner control | checked: value is `null` and the inner control is hidden |
| C6 | `list` of `string`, `number` or `integer` | `Autocomplete` `multiple` `freeSolo` (chips) | with `suggest`: options from that list; numbers parsed as C1 |
| C7 | `list` of `object` or `tuple` | a table: one row per item, a cell per field or tuple element, buttons `Move up`, `Move down`, `Remove`; under it `Add` | `Add` appends the item node's blank value: `""` for string, `0` for number and integer, `false` for boolean, `[]` for list, `{}` for map and json, `null` for a `null_ok` node; for an object, each `required` field at its own blank value and no other field; for a tuple, each element's blank value; for `any_of`, the first option's |
| C8 | `map` | a table: key cell (`TextField`, or `Autocomplete` with `suggest`), value cell (the value node's control), `Remove`; under it a key box and `Add` | adding an existing key shows `That name is already used.` and adds nothing; rows in the document's own key order |
| C9 | `object` | each field of `fields` in declared order as its own `Field`; fields present in the value but not in `fields` (under `extra: keep`) in one C12 box labelled `Other fields` | |
| C10 | `tuple` | the elements side by side, each its own control, no labels | |
| C11 | `any_of` | a `Select` labelled `Form` listing each option's `label`, then that option's control | the option shown is the first whose faults are empty for the current value, else the first; switching option sets that option's blank value (as C7 `Add`) |
| C12 | `json`, or any section with no schema | `TextField` `multiline`, monospace, holding `JSON.stringify(value, null, 2)` | text that does not parse keeps the old value and shows `Not valid JSON.` |

Range text, from the node (`rangeText(node)` in `config-schema.ts`), empty when none apply: `min` and `max` → `<min> to <max>`; only `min` → `at least <min>`; only `max` → `at most <max>`; `xmin` → `more than <xmin>`; then ` <unit>` when the node has one. Example: `0.5 to 60 s`.

Suggestion lists (`suggestions` prop): `actuators` = the keys of `list.actuators`; `readings` = the keys of `list.readings`; `plugins` = the keys of `status.plugins`. A suggestion is a convenience: any text is accepted.

Presentation fields: `group` (panel a core key belongs to), `control` (`"curve_points"`: the policy tab draws the curve editor; `Field` itself draws it as C7), `restart` (§8.7 start-bound), `kind` (`device` shows the caption `Reaches the board.` after the help text; other kinds show nothing).

### §8.3 `W/lib/config-schema.ts` (pure; exact exports)

```ts
export type Seg = string | number;
export type Path = Seg[];
export type Fault = { path: Path; code: string; message: string };
export type SchemaNode = { type: string } & Record<string, unknown>;
export type SectionFile = { section: [string, string]; title: string; owner: string; default: unknown; schema: SchemaNode };
export type SchemaReply = { core: SchemaNode; plugin_entry: SchemaNode; sections: SectionFile[]; skipped: Record<string, string>; fault_text: Record<string, string>; defaults: Record<string, unknown> };
export function schemaOf(body: unknown): SchemaReply | null;            // null when a field is missing or mistyped
export function pathText(path: Path): string;                            // segments joined with " › "
export function faultsOf(node: SchemaNode, value: unknown, path: Path, text: Record<string, string>): Fault[];  // §2, minus regex_one_group
export function docFaults(schema: SchemaReply, doc: unknown): Fault[];   // mirrors config.faults (§5.1), same order
export function nodeAt(schema: SchemaReply, path: Path): SchemaNode | null;
export function labelAt(schema: SchemaReply, path: Path): string;        // each segment's node label, else the segment, joined with " › "
export function getAt(doc: unknown, path: Path): unknown;                // undefined when absent
export function setAt(doc: unknown, path: Path, value: unknown): unknown;   // a copy; missing parents become {}
export function removeAt(doc: unknown, path: Path): unknown;             // a copy
export function deepEqual(a: unknown, b: unknown): boolean;
export function defaultAt(schema: SchemaReply, defaultsDoc: unknown, path: Path): { has: boolean; value: unknown };
export function atDefault(schema: SchemaReply, defaultsDoc: unknown, doc: unknown, path: Path): boolean;
export function rangeText(node: SchemaNode): string;
export function leafPaths(schema: SchemaReply): Path[];                  // every core key except plugins and clients as [key] (22 at this spec); then every field of every section as [seg0, seg1, field]
```

`nodeAt` resolves `["plugins", name, ...]` through the merged plugin node of §4.1 and `["clients", name, ...]` through that section's schema; a section with no schema resolves to `{ type: "json" }`. The secret-name rule is the one in `config.py`: lower-case the name, split on anything that is not `a-z` or `0-9`, and it is a secret name when a piece is `password`, `token`, `secret` or `key`.

### §8.4 The draft (`W/lib/config-draft.ts` pure, `W/components/config/useConfigDraft.ts` hook)

The draft is a list of edits over the stored document (R10).

```ts
export type Edit = { path: Path; op: "set"; value: unknown } | { path: Path; op: "remove" };
export type Phase = "clean" | "changed" | "checking" | "faulted";
export type DraftState = { base: unknown; expect: unknown; edits: Edit[]; server: Fault[] | null; checking: boolean; dropped: Edit[] };
export type DraftEvent =
  | { type: "loaded"; base: unknown; expect: unknown }   // first load, or a reload: edits replay on the new base
  | { type: "edit"; edit: Edit }
  | { type: "replace"; doc: unknown }                    // import, restore, reset everything: edits become diffEdits(base, doc)
  | { type: "discard" }
  | { type: "check_started" } | { type: "check_done"; faults: Fault[] } | { type: "check_failed" }
  | { type: "saved" };                                   // edits become []; the hook then reloads the stored document
export const EMPTY_DRAFT: DraftState;
export function applyEdits(base: unknown, edits: Edit[]): { doc: unknown; dropped: Edit[] };
export function addEdit(base: unknown, edits: Edit[], edit: Edit): Edit[];
export function diffEdits(base: unknown, doc: unknown): Edit[];
export function blockingOf(faults: Fault[], baseFaults: Fault[]): Fault[];   // faults whose (JSON path, code) is not in baseFaults
export function phaseOf(state: DraftState, blocking: Fault[]): Phase;
export function reduceDraft(state: DraftState, event: DraftEvent): DraftState;
```

- `applyEdits`: applies edits in order on a copy. A `set` creates missing parent objects. An edit is dropped (returned in `dropped`, not applied) when a parent on its path exists and is neither an object nor a list, or when a list index is past the list's end. A `remove` of an absent key applies as nothing and is not dropped.
- `addEdit`: removes every earlier edit at the same path or beneath it, appends the new one, then removes every edit that leaves the document equal to `base` (apply and compare with `deepEqual`); so changing a field back to its stored value returns the draft to `clean`.
- `diffEdits`: walks both documents; two plain objects recurse per key; anything else that differs is one `set` at that path (a list is replaced whole); a key only in `base` is one `remove`.
- A `loaded` event with a non-empty `edits` replays them on the new base and records what `applyEdits` dropped in `dropped`; any other event clears `dropped`.

Draft state table (each row is one test in `W/tests/config-draft.test.ts`, named `D<n> <first cell>`):

| # | Event or state | Phase after | What the page shows |
|---|---|---|---|
| D1 | loaded, no edits | `clean` | no change bar |
| D2 | an edit that makes the document differ, no blocking fault | `changed` | bar `1 change`, `Review changes` enabled |
| D3 | an edit that adds a blocking fault found in the browser | `faulted` | bar `1 change · 1 fault`, `Review changes` disabled, the message under the field |
| D4 | `check_started` | `checking` | button reads `Checking…`, disabled |
| D5 | `check_done` with no blocking fault | `changed` | the review dialog opens |
| D6 | `check_done` with a blocking fault | `faulted` | the fault under its field; a fault with no field on the open tab is listed in the bar's fault list |
| D7 | `check_failed` | `changed` | the hook calls `notify("The check could not run. Nothing was sent.", false)`; the dialog does not open |
| D8 | an edit after a check | recomputed from the browser's faults; `server` becomes `null` | |
| D9 | an edit that returns the document to the stored one | `clean` | no change bar |
| D10 | `discard` | `clean` | no change bar |
| D11 | `replace` with a document | `changed` or `faulted` by its faults | bar counts the edits |
| D12 | `loaded` with a new base while edits exist | edits replayed; `dropped` holds what no longer applies | the dropped banner when `dropped` is not empty |
| D13 | a fault that the stored document already has | not counted as blocking | the stored-faults banner |

`phaseOf`: `checking` when `state.checking`; else `clean` when `edits` is empty; else `faulted` when `blocking` is not empty; else `changed`. `blocking` is computed by the hook as `blockingOf(local ∪ server, baseFaults)` where `local = docFaults(schema, doc)`, `baseFaults = docFaults(schema, base)`, and `server` is the last `config_check` reply's `faults` (empty when `null`); two faults are the same when their JSON path and code match.

The hook, exact shape:

```ts
export type ConfigDraft = {
  loading: boolean; stale: boolean;
  schema: SchemaReply | null; defaultsDoc: unknown; status: unknown; list: unknown;
  base: unknown; expect: unknown; doc: unknown; edits: Edit[]; dropped: Edit[];
  phase: Phase; faults: Fault[]; blocking: Fault[]; baseFaults: Fault[];
  suggestions: { actuators: string[]; readings: string[]; plugins: string[] };
  set(path: Path, value: unknown): void; remove(path: Path): void; reset(path: Path): void;
  replace(doc: unknown): void; discard(): void;
  notice: { text: string; ok: boolean } | null; notify(text: string, ok: boolean): void; clearNotice(): void;
  check(): Promise<boolean>;   // true: no blocking fault, the dialog may open
  saved(): void; reload(): void;
};
export function useConfigDraft(): ConfigDraft;
```

It reads `/api/board/config` with `usePoll(url, null)` (through `configOf` of `lib/pages-model.ts`: `base` = its `doc`, `expect` = its `expect`), `/api/board/config/schema` and `/api/board/config/defaults` with `usePoll(url, null)`, and `/api/board/status` and `/api/board/list` with `usePoll(url)`. The schema is `schemaOf(body)` of the schema route's body; `defaultsDoc` is the defaults route's `body.doc`. `loading` is true until the config, schema and defaults have each answered once. `stale` is true when any of the five is stale. `check()` dispatches `check_started`, POSTs `{ doc }` as JSON to `/api/board/config/check`, and dispatches `check_done` with the reply's `faults`, or `check_failed` when the fetch throws, the status is not 2xx, the body has `ok: false`, or the body's `faults` is not an array. `reset(path)` is `set(path, d.value)` when `defaultAt(schema, defaultsDoc, path).has`, else `remove(path)`. `notice` is plain hook state: `notify` sets it and `clearNotice` nulls it; the page draws it, and every component that says "notice" in this spec calls `draft.notify(text, ok)` with `ok` true unless the text reports a failure. A stored document that is absent (`doc: null` from the route) or is not a plain object is treated as `{}`. The hook never throws on a malformed body: a schema body `schemaOf` refuses leaves `schema` `null` (then `faults`, `blocking` and `baseFaults` are `[]`); a defaults body without an object `doc` leaves `defaultsDoc` `{}`; `suggestions` lists are `[]` when status or list is not the expected shape.

### §8.5 Review, Confirm and send (`W/lib/config-diff.ts`, `W/components/config/ConfigChanges.tsx`)

```ts
export type ChangeRow = { path: Path; label: string; kind: "changed" | "added" | "removed"; before: string; after: string };
export function showValue(v: unknown): string;   // undefined → "—"; string → itself; number, boolean, null → String(v); list or object → compact JSON, cut at 80 characters with "…"
export function changeRows(schema: SchemaReply, before: unknown, after: unknown): ChangeRow[];
export function changeWarnings(schema: SchemaReply, before: unknown, after: unknown): string[];
```

`changeRows` walks as `diffEdits` does (objects recurse, anything else is one row), sorted by path text; `label` is `labelAt(schema, path)`.

`changeWarnings`, in this order, each only when it applies:

| When | Text |
|---|---|
| a key is in `before.manage` and not in `after.manage` | `Released to its BIOS, firmware or driver: <keys, comma separated>.` |
| a key of `before.trips` is not in `after.trips` | `Over-temperature trip removed for: <readings>.` |
| `plugins_dir` differs | `Changing the plugins folder releases every managed key and reloads every plugin.` |
| `socket` differs | `The socket path applies when the daemon next starts. Every client must then use the new path.` |
| `write_group` differs | `The write group's hold on the socket file applies when the daemon next starts.` |
| a `clients.<name>` object is in `before` and not in `after` | `<Title or name> settings are removed, so it stops.` |
| `after` deep-equals the system default document | `This is the system default. boardctl will manage nothing: every fan, limit and clock returns to its BIOS, firmware or driver. Alerts, drift checks and the over-temperature trip stop.` |

The dialog (`ConfigChanges`, default export, props `{ open: boolean; draft: ConfigDraft; onClose: () => void }`; it reports through `draft.notify`): title `Review changes`; the warnings in one `Alert` severity `warning`; a table with columns `Setting`, `Now stored`, `After saving` (one row per `ChangeRow`; `removed` rows read `removed` in the last column in secondary colour); buttons `Cancel` and `Confirm`.

Send state table (each row one test in `W/tests/pages/config-page.test.tsx`, named `S<n> <state>`):

| # | State | How it is entered | What happens |
|---|---|---|---|
| S1 | previewing | `check()` resolved true | the dialog is open; nothing has been sent |
| S2 | sending | Confirm clicked | exactly one `sendBoardWrite(canonicalJson({ op: "config_put", doc: draft.doc, expect: draft.expect }))`; both buttons disabled; a second click sends nothing (the `useRef` guard of `PreviewConfirm`) |
| S3 | sent | the reply is ok | the dialog closes; `draft.saved()`; `draft.notify("Config saved.", true)` |
| S4 | refused | the reply is not ok and `isStaleRefusal(error)` is false | the dialog stays open and shows `Not saved: <error>` in the error colour; the edits are kept; only `Close` is offered |
| S5 | stale signature | the reply is not ok and `isStaleRefusal(error)` is true | the dialog closes; `draft.reload()`; the edits replay on the new document (D12); `draft.notify("The config changed since it was read. Your changes are kept. Review them again.", false)` |
| S6 | cancelled | Cancel, or closing the dialog while previewing | the dialog closes; nothing is sent; the edits are kept |

One more test, `no write before Confirm`: across D1 to D13, S1 and S6 the fake fetch records zero POSTs to `/api/board/write`.

### §8.6 Who owns which key (`W/lib/config-sections.ts`, exact)

```ts
export type Tab = "board" | "policy" | "modules" | "baseline";
export const TABS: { id: Tab; label: string }[] = [
  { id: "board", label: "Board control" }, { id: "policy", label: "Policy profiles" },
  { id: "modules", label: "Modules" }, { id: "baseline", label: "Versions and defaults" } ];
export const CORE_GROUPS: { group: string; title: string; keys: string[] }[] = [
  { group: "managed", title: "Managed keys and targets", keys: ["manage", "targets", "overrides"] },
  { group: "budget", title: "Power budget", keys: ["budget_w", "budget_min_w", "pl1_w", "pl2_min_w", "pl2_max_w", "split_w"] },
  { group: "trips", title: "Thermal trips", keys: ["trips", "trip_hysteresis", "trip_clear_ticks", "inputs"] },
  { group: "daemon", title: "Daemon", keys: ["tick_s", "tick_cap_s", "refresh_s", "vault_check_s", "journal_max_bytes"] },
  { group: "paths", title: "Paths and access", keys: ["journal", "plugins_dir", "socket", "write_group"] } ];
export function ownerTab(path: Path): Tab;
```

`ownerTab`: `["clients", "policy", ...]` → `policy`; any other `["clients", ...]` and any `["plugins", ...]` → `modules`; a first segment found in `CORE_GROUPS` → `board`; anything else → `modules`. No key belongs to `baseline`. The walk test (§P13) fails when a core key is in no group and is not `plugins` or `clients`.

Section components, all `export default function X({ draft }: { draft: ConfigDraft })`: `W/components/config/sections/Core.tsx`, `Policy.tsx`, `Modules.tsx`, `Baseline.tsx`. `W/components/views/Config.tsx` imports exactly these four and nothing else from `sections/`. Web config confirm creates each as a short generic form (§P9); the four page packets each replace the whole body of their one file.

### §8.7 Tab bodies

Every panel is the existing `Panel` component. Field wording comes from the schema; the strings below are the ones the schema does not carry.

**Board control** (`sections/Core.tsx`, five panels in `CORE_GROUPS` order):

1. Managed keys and targets (`W/components/config/core/ManagedKeys.tsx`). Intro line: `boardctl drives only the keys listed here. Everything else stays with its BIOS, firmware or driver.` A table, one row per key in the union of `manage`, the keys of `targets` and the keys of `overrides`, sorted: columns `Key`, `Managed` (a `Switch`), `Stored target` (C2 control; blank means none), `Now` (the key's value in `list.actuators`, or `—`), `Range` (`<min>–<max> <unit>` from `list.actuators`, or `—`). For the four power budget keys (`BUDGET_GROUP` in `lib/pages-model.ts`) the `Stored target` cell reads `set by the power budget` and a fifth column `Budget override` holds the C2 control for `overrides[key]`; other rows leave that column empty. Switching one budget key on or off switches all four; caption under the table: `The four power budget keys are managed together.` Under the table: an `Autocomplete` over `suggestions.actuators` minus the keys listed, labelled `Add a key`, which appends the key to `manage`. A target outside the shown range shows the neutral caption `outside the range the device reports` and is not a fault. The `Managed` switch edits only `manage`; clearing the target box removes that key from `targets`.
2. Power budget (`core/PowerBudget.tsx`). `Field` for `budget_w`, `budget_min_w`, `pl1_w`, `pl2_min_w`, `pl2_max_w`. For `split_w`: a `RadioGroup` with `Read the shares from the rtx-power files` (value `null`) and `Set the shares here` (two C1 boxes labelled `Blackwell` and `Ada`, unit `W`, for the two keys of §1.1; choosing it starts both at `0`, which shows the `more than 0` fault until filled). When `manage` lacks any of the four budget keys, an `Alert` severity `info`: `The power budget is not active: its four keys are not managed.` When the shares are set: caption `Blackwell <b> W + Ada <a> W + PL2 up to <pl2_max_w> W = <sum> W of the <budget_w> W budget.`
3. Thermal trips (`core/Trips.tsx`). Intro: `When a reading reaches its limit, every managed fan goes to full and the power budget is handed back.` A table for `trips`: `Reading` (`Autocomplete` over `suggestions.readings`), `Limit` (C1, unit `°C`), `Now` (from `list.readings`), `Remove`; `Add a trip` beneath. `Field` for `trip_hysteresis` and `trip_clear_ticks`. A table for `inputs`: `Key` (`Autocomplete` over the keys of `manage`), `Readings it needs` (C6 over `suggestions.readings`), `Remove`; `Add a key` beneath.
4. Daemon (`core/DaemonSettings.tsx`, first panel). `Field` for the five keys of group `daemon`.
5. Paths and access (`core/DaemonSettings.tsx`, second panel). `Field` for `journal`, `plugins_dir`, `socket`, `write_group`. `socket` and `write_group` also show the start-bound chip and text from `startBound` (`W/lib/config-core.ts`):

```ts
export function startBound(key: "socket" | "write_group", base: unknown, doc: unknown, status: unknown, defaults: Record<string, unknown>): { chip: string | null; text: string | null };
```

With `saved` = `base[key]` when present else `defaults[key]`; `draft` = `doc[key]` when present else `defaults[key]`; `serving` = `status.serving[key]` when `status.serving` is an object holding a string there, else unknown. First matching row wins:

| # | State | Chip | Text |
|---|---|---|---|
| SB1 | serving value unknown | `applies at restart` | `The daemon does not report the value it is using.` |
| SB2 | `draft` differs from `saved` (an unsaved edit) | `applies at restart` | `Takes effect when the daemon next starts.` |
| SB3 | `saved` differs from `serving` (saved and pending) | `pending restart` | `Saved: <saved>. In use until the daemon restarts: <serving>.` and, for `socket` only, ` Every client must then use the new path.` |
| SB4 | `saved` equals `serving` | none | none |
| SB5 | the daemon restarted and `serving` now equals `saved` | none | none (the same inputs as SB3 with `serving` updated) |

The chip is a small MUI `Chip`, colour `warning` for `pending restart`, `default` otherwise.

**Policy profiles** (`sections/Policy.tsx`). When `clients.policy` is absent: the line `The policy is not configured, so it drives nothing.` and a button `Set up the policy` that sets the section to the schema file's `default`. Otherwise:

- Profile bar (`W/components/config/policy/ProfileBar.tsx`): a `Select` labelled `Active profile` (changes `profile`), a `Select` labelled `Editing` (which profile's curves are shown; local state; starts on the active one), and buttons `New`, `Copy`, `Rename`, `Delete`. `New`, `Copy` and `Rename` open a small dialog with one text box labelled `Profile name` and buttons `Cancel` and `Save`.
- `Field` for `period_s` and `dwell_s`.
- Curves (`policy/ProfileCurves.tsx`): one card per curve of the profile being edited, sorted by key. Card title: the key. In the card: `Input reading` (C3 over `suggestions.readings`), the existing `CurveEditor` (`W/components/CurveEditor.tsx`, unchanged; props `label` = the key, `points`, `bounds` = `boundsOf(draft.list, key)` from `lib/pages-model.ts`, `onChange`, `unit` = `list.actuators[key].unit`) when `boundsOf` is not null, else the C7 table for `points`; `Field` for `hysteresis` and `hold_s`; a button `Remove curve`. Under the cards: an `Autocomplete` over `suggestions.actuators` minus the profile's keys, labelled `Add a curve`, which inserts `newCurve(bounds)` from `lib/curve-config.ts`, or, when `boundsOf` is null, the literal `{ input: "", points: [[40, 0], [80, 100]] }`. The new curve's empty input shows the `must be a key like plugin/name` fault until a reading is chosen. A curve on a key outside `manage` shows the caption `Not managed, so this curve drives nothing.`

Profile operations (`W/lib/config-policy.ts`, pure; each takes the policy section value and returns `{ value: unknown } | { error: string }`):

| # | Function | Allowed when | Result | Error text otherwise |
|---|---|---|---|---|
| PP1 | `switchProfile(policy, name)` | `name` is a profile | `profile = name` | `No such profile.` |
| PP2 | `addProfile(policy, name)` | `name` is not empty and not a profile | `profiles[name] = {}` | empty: `Name the profile.`; taken: `A profile named <name> already exists.` |
| PP3 | `copyProfile(policy, from, name)` | as PP2, and `from` is a profile | `profiles[name]` = a deep copy of `profiles[from]` | as PP2; `No such profile.` |
| PP4 | `renameProfile(policy, from, name)` | as PP3 | the key is renamed in place, order kept; when `profile === from` it becomes `name` | as PP3 |
| PP5 | `deleteProfile(policy, name)` | `name` is a profile and is not the active one | the key is removed | `Switch to another profile before deleting the active one.`; `No such profile.` |
| PP6 | `setCurve(policy, profileName, key, curve)` | `profileName` is a profile | `profiles[profileName][key] = curve` | `No such profile.` |
| PP7 | `removeCurve(policy, profileName, key)` | `profileName` is a profile | the key is removed (absent: unchanged) | `No such profile.` |

Each result is written with one `draft.set(["clients", "policy"], value)`. The only profile can never be deleted, because it is the active one.

**Modules** (`sections/Modules.tsx`, five panels):

1. Alerts (`W/components/config/modules/AlertsForm.tsx`). Absent: `Alerts are not configured, so nothing is sent.` and `Set up alerts`, which sets the section to `{ account_id: "", group_id: "", session: "" }`. Present: `Field` for the five keys and a text button `Remove alerts` (removes the section). Caption: `The Signal bearer stays in the vault and is never shown here.`
2. Firmware drift checks (`modules/DriftChecks.tsx`). Absent: `No drift checks are configured.` and `Set up drift checks` (sets the schema file's `default`). Present: `Field` for `period_s`; one card per check with `Field` for its five fields and `Remove check`; `Add a check` appends `{ name: "", path: "", regex: "", expect: "", plugins: [] }`. Caption: `A check can only turn plugins off. Turn them back on from the Plugins page.`
3. Display (`modules/DisplayForm.tsx`). `Field` for `hide_fans` and `fan_rpm`. An MUI `Accordion`, closed at first, titled `Terminal dashboard`, holding a `Field` for each `tui_*` key in §9.2 order, with the line `These settings change the terminal dashboard only. A setting left at default uses the dashboard's built-in value.`
4. Plugin settings (`modules/PluginSettings.tsx`). One `Accordion` per plugin name in the union of `status.plugins` and the keys of `plugins`, sorted. Summary: the name and its state chip (`StatePill`). Inside: a `Field` for `["plugins", name, "enabled"]` using the merged plugin node; when a schema section exists for the plugin, a `Field` for each of its fields; other keys of the entry in one C12 box labelled `Other fields`. Caption at the top of the panel: `A switch here is saved with your other changes. The Plugins page switches at once.`
5. Other sections. For each `clients.<name>` in the document that no schema file describes: a C12 box titled `<name>` with `No schema is installed for this section.` The panel is not rendered when there is none.

**Versions and defaults** (`sections/Baseline.tsx`, three panels):

1. Past configs (`W/components/config/baseline/VersionList.tsx`). Reads `/api/board/config/versions` with `usePoll(url, null)` and a `Reload` button. When the reply's `error` is a string: `Alert` severity `warning` with `Past configs are not being saved: <error>`. Empty list: `No past config is stored yet.` Otherwise a table: `Saved` (the `ts` as `YYYY-MM-DD HH:mm:ss` in `America/New_York` followed by ` ET`), `Changed by` (the `source`; plus a `Chip` `outside the daemon` when `outside`), `Size` (`<bytes> B`), and buttons `Compare` and `Restore`. An unreadable row shows its id and `unreadable` and has no buttons. `Compare` fetches `/api/board/config/versions?id=<id>` and opens `CompareView` (`baseline/CompareView.tsx`): a dialog titled `Saved <when> compared with the stored config`, with the `changeRows(schema, version.doc, draft.base)` table under columns `Setting`, `In that version`, `Stored now`, and a `Close` button. `Restore` fetches the same and calls `draft.replace(version.doc)`, then notice `That version is loaded into your changes. Review and confirm to store it.`
2. System default. Intro: `The system default manages nothing: every fan, limit and clock stays with its BIOS, firmware or driver.` A table with one row per `CORE_GROUPS` entry and per schema section (`title`), each with a `Reset` button: for a core group, `draft.reset([key])` for each of its keys; for a section, `draft.reset(section)`. Below it a button `Reset everything to the system default`, which calls `draft.replace(draft.defaultsDoc)`. Both show the notice `Loaded into your changes. Review and confirm to store it.`
3. Export and import (`baseline/ImportExport.tsx`). `Export` downloads the stored document (`draft.base`) as `boardctl-config-<YYYYMMDD-HHmm>.json`, text `JSON.stringify(sortKeys(base), null, 2)`, through a `Blob` and a temporary `a[download]`. `Import` is a file input accepting `.json`: text that does not parse, or parses to something that is not a plain object, shows the notice `That file is not a JSON object. Nothing was loaded.`; otherwise `draft.replace(doc)` and the `Loaded into your changes…` notice. Neither sends.

Pure helpers for this tab live in `W/lib/config-baseline.ts` (`ts` is seconds since the epoch, as the daemon's `time.time()`; both time helpers format in `America/New_York` with `Intl.DateTimeFormat`): `export function versionWhen(ts: number): string`, `export function exportName(now: Date): string`, `export function parseImport(text: string): { doc: Record<string, unknown> } | { error: string }`, `export function sortKeys(v: unknown): unknown`.

## §9 Terminal dashboard: fully config driven

### §9.1 Every display value fixed in `B/tui.py` today

| Constant (`tui.py`) | What it fixes | Verdict | Config key |
|---|---|---|---|
| `THERMALS` (`:100`) | the six sensors of the thermals pane | setting | `tui_thermals` |
| `BTOP_SENSORS` (`:1161`) | the two sensors the wide screen adds | setting | `tui_sensors` |
| `POWER` (`:108`) | the five rows of the power pane | setting | `tui_power` |
| `FANS` (`:115`) | the seven rows of the fans pane | setting | `tui_fans` |
| `GPUS` (`:124`), `GPU_CARDS` (`:1162`) | the RTX rows of the GPU pane, compact and wide | setting | `tui_gpus` |
| the B70 literals at `:1039`, `:1054-1055`, `:1336-1342` | the B70 line of the GPU pane | setting | `tui_b70` |
| `_BOARD_KEYS` (`:1160`) | the readings summed as board draw | setting | `tui_board_draw` |
| the literals at `:980`, `:1045`, `:1210` | EcoFlow input, Ada offset states, CPU package temperature | setting | `tui_readings` |
| `TEMP_WARN_C`, `TEMP_HOT_C` (`:1681-1682`) | temperature colour bands | setting | `tui_temp_warn_c`, `tui_temp_hot_c` |
| `BAR_WARN`, `BAR_HOT` (`:1683-1684`) | bar colour bands | setting | `tui_bar_warn`, `tui_bar_hot` |
| the `1.0` in `new_state` (`:398`) and `--period` (`:1946`) | the refresh time at start | setting | `tui_period_s` |
| `clients.ui.hide_fans` | read today (`:997`) | setting, already obeyed | `hide_fans` |
| `clients.ui.fan_rpm` | not read today | setting | `fan_rpm` |
| `PERIODS` (`:67`) | the steps of the `+` and `-` keys | fixed: a key-step ladder, not a display value | — |
| `HISTORY_LEN`, `JOURNAL_LEN`, `JOURNAL_POLL` | buffer sizes | fixed: memory bounds | — |
| `BTOP_MIN_W`, `BTOP_MIN_H`, `PROC_MIN_W`, `SPARK_W`, `BAR_W`, `CPU_CELL`, `ACT_KEY_CAP`, `PLUGIN_COLS`, `ACT_HEADER`, `PLUGIN_HEADER` | cell and column sizes, headers | fixed: layout the tests pin cell by cell | — |
| `SPARK`, `FRAME_CHARS`, `ROLES`, `FOOTERS`, `HELP_LINES`, `TABS` | glyphs, colour roles, key help | fixed: the program's own text | — |
| `BUDGET` (`:87`), `DRIVEN_KINDS`, `CURVE_FIELDS`, `CURVE_MAX_POINTS`, `OPS` | the daemon's own rules | fixed: they mirror the daemon, not a display choice | — |
| `CPU_PACKAGE_POWER`, `_CPU_UTIL`, `_CPU_FREQ`, `cpu/load.*`, `cpu/util.total_pct` | reading-name families parsed by pattern | fixed (R13) | — |
| `TIMEOUT_S`, `REPLY_CAP`, `MAX_REASON`, `MAX_FILTER` | socket and input limits | fixed: not display | — |

### §9.2 The thirteen `tui_*` fields (they go in `B/ui.schema.json` `fields`, in this order; no field name contains the word `key`, `token`, `secret` or `password`, which `config.check` would refuse)

```json
"tui_period_s": {"type": "number", "xmin": 0, "default": 1.0, "unit": "s", "kind": "display", "label": "Refresh time at start", "help": "How often the dashboard polls when it opens. The + and - keys still change it while it runs."},
"tui_temp_warn_c": {"type": "number", "default": 80, "unit": "°C", "kind": "display", "label": "Temperature shown as warm from", "help": "A temperature at or over this is drawn in the warning colour."},
"tui_temp_hot_c": {"type": "number", "default": 90, "unit": "°C", "kind": "display", "label": "Temperature shown as hot from", "help": "A temperature at or over this is drawn in the alarm colour."},
"tui_bar_warn": {"type": "number", "default": 0.7, "kind": "display", "label": "Bar shown as busy from", "help": "A bar filled to this fraction or more is drawn in the warning colour."},
"tui_bar_hot": {"type": "number", "default": 0.9, "kind": "display", "label": "Bar shown as full from", "help": "A bar filled to this fraction or more is drawn in the alarm colour."},
"tui_thermals": {"type": "list", "kind": "display", "label": "Thermal sensors", "help": "The sensors of the thermals pane, in order. The first six are drawn. A reading may end in * to show the hottest match.",
  "items": {"type": "object", "extra": "refuse", "required": ["label", "reading"], "fields": {"label": {"type": "string", "label": "Label"}, "reading": {"type": "string", "label": "Reading", "suggest": "readings"}}},
  "default": [{"label": "CPU pkg", "reading": "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4"}, {"label": "Blackwell", "reading": "nvml-fan/blackwell_temp"}, {"label": "NVMe0", "reading": "hwmon-ro/nvme.nvme0.temp1"}, {"label": "Ada", "reading": "nvml-fan/ada_temp"}, {"label": "B70", "reading": "hwmon-ro/xe.0000:89:00.0.temp*"}, {"label": "EC sys2", "reading": "ec/temp_board2"}]},
"tui_sensors": {"type": "list", "kind": "display", "label": "Extra sensors on the wide screen", "help": "Drawn after the thermal sensors on the wide screen. The first eight of both lists together are drawn.",
  "items": {"type": "object", "extra": "refuse", "required": ["label", "reading"], "fields": {"label": {"type": "string", "label": "Label"}, "reading": {"type": "string", "label": "Reading", "suggest": "readings"}}},
  "default": [{"label": "NVMe1", "reading": "hwmon-ro/nvme.nvme1.temp1"}, {"label": "DIMM max", "reading": "hwmon-ro/spd5118.*.temp1"}]},
"tui_power": {"type": "list", "kind": "display", "label": "Power rows", "help": "The rows of the power pane: a name, the limit reading and the draw reading.",
  "items": {"type": "object", "extra": "refuse", "required": ["label", "limit", "draw"], "fields": {"label": {"type": "string", "label": "Label"}, "limit": {"type": "string", "label": "Limit reading", "suggest": "actuators"}, "draw": {"type": "string", "label": "Draw reading", "suggest": "readings"}}},
  "default": [{"label": "Blackwell", "limit": "nvml-gpu/blackwell_power_limit_w", "draw": "nvml-gpu/blackwell_power_draw_w"}, {"label": "Ada", "limit": "nvml-gpu/ada_power_limit_w", "draw": "nvml-gpu/ada_power_draw_w"}, {"label": "CPU PL1", "limit": "cpu-power/pl1_w", "draw": "cpu/rapl.package-0.power_w"}, {"label": "CPU PL2", "limit": "cpu-power/pl2_w", "draw": "cpu/rapl.package-0.power_w"}, {"label": "B70", "limit": "xe-b70-power/power_cap_w", "draw": "xe-b70-power/power_draw_w"}]},
"tui_fans": {"type": "list", "kind": "display", "label": "Fan rows", "help": "The rows of the fans pane. Speed reading may be left unset for a fan with no tachometer.",
  "items": {"type": "object", "extra": "refuse", "required": ["label", "duty", "unit", "idle"], "fields": {"label": {"type": "string", "label": "Label"}, "rpm": {"type": "string", "null_ok": true, "label": "Speed reading", "suggest": "readings"}, "duty": {"type": "string", "label": "Duty", "suggest": "actuators"}, "unit": {"type": "string", "pattern": "pwm|pct", "label": "Duty unit", "help": "pwm: 0 to 255. pct: 0 to 100."}, "idle": {"type": "string", "pattern": "bios|factory|service", "label": "Word when not claimed"}}},
  "default": [{"label": "CPU Fan", "rpm": "ec/fan_cpu", "duty": "ec/pwm1", "unit": "pwm", "idle": "bios"}, {"label": "SYS Fan 1", "rpm": "ec/fan_sys1", "duty": "ec/pwm2", "unit": "pwm", "idle": "bios"}, {"label": "SYS Fan 2", "rpm": "ec/fan_sys2", "duty": "ec/pwm3", "unit": "pwm", "idle": "bios"}, {"label": "PCIE", "rpm": null, "duty": "ec/pwm4", "unit": "pwm", "idle": "bios"}, {"label": "B70", "rpm": "xe-b70/fan_rpm", "duty": "xe-b70/fan", "unit": "pwm", "idle": "factory"}, {"label": "Blackwell", "rpm": "nvml-fan/blackwell_fan_rpm", "duty": "nvml-fan/blackwell_fan", "unit": "pct", "idle": "service"}, {"label": "Ada", "rpm": "nvml-fan/ada_fan_rpm", "duty": "nvml-fan/ada_fan", "unit": "pct", "idle": "service"}]},
"tui_gpus": {"type": "list", "kind": "display", "label": "RTX card rows", "help": "One row per RTX card in the GPU pane.",
  "items": {"type": "object", "extra": "refuse", "required": ["label", "util", "temp", "limit", "draw", "gfx_clock", "mem_clock", "gfx_offset", "mem_offset", "differ"], "fields": {"label": {"type": "string", "label": "Label"}, "util": {"type": "string", "label": "Utilization reading"}, "temp": {"type": "string", "label": "Temperature reading"}, "limit": {"type": "string", "label": "Power limit reading"}, "draw": {"type": "string", "label": "Power draw reading"}, "gfx_clock": {"type": "string", "label": "Graphics clock reading"}, "mem_clock": {"type": "string", "label": "Memory clock reading"}, "gfx_offset": {"type": "string", "label": "Graphics offset reading"}, "mem_offset": {"type": "string", "label": "Memory offset reading"}, "differ": {"type": "string", "label": "Offset states differ reading"}}},
  "default": [{"label": "Blackwell", "util": "powerwatch/powerwatch.bw_util", "temp": "nvml-fan/blackwell_temp", "limit": "nvml-gpu/blackwell_power_limit_w", "draw": "nvml-gpu/blackwell_power_draw_w", "gfx_clock": "nvml-gpu/blackwell_gfx_clock_mhz", "mem_clock": "nvml-gpu/blackwell_mem_clock_mhz", "gfx_offset": "nvml-gpu/blackwell_gfx_offset_mhz", "mem_offset": "nvml-gpu/blackwell_mem_offset_mhz", "differ": "nvml-gpu/blackwell_offset_states_differ"}, {"label": "Ada", "util": "powerwatch/powerwatch.ada_util", "temp": "nvml-fan/ada_temp", "limit": "nvml-gpu/ada_power_limit_w", "draw": "nvml-gpu/ada_power_draw_w", "gfx_clock": "nvml-gpu/ada_gfx_clock_mhz", "mem_clock": "nvml-gpu/ada_mem_clock_mhz", "gfx_offset": "nvml-gpu/ada_gfx_offset_mhz", "mem_offset": "nvml-gpu/ada_mem_offset_mhz", "differ": "nvml-gpu/ada_offset_states_differ"}]},
"tui_b70": {"type": "object", "extra": "refuse", "kind": "display", "label": "B70 line", "help": "The readings of the B70 line in the GPU pane.",
  "fields": {"label": {"type": "string", "label": "Label", "default": "B70"}, "busy": {"type": "string", "label": "Busy reading", "default": "xe-b70-power/busy_pct"}, "temps": {"type": "list", "items": {"type": "string"}, "label": "Temperature readings", "help": "The hottest is shown.", "default": ["xe-b70/temp_pkg", "xe-b70/temp_vram"]}, "draw": {"type": "string", "label": "Power draw reading", "default": "xe-b70-power/power_draw_w"}, "cap": {"type": "string", "label": "Power cap reading", "default": "xe-b70-power/power_cap_w"}, "gfx_clock": {"type": "string", "label": "Clock reading", "default": "xe-b70-power/gt_act_mhz"}, "fan": {"type": "string", "label": "Fan duty reading", "help": "A 0 to 255 duty.", "default": "xe-b70/fan"}}},
"tui_board_draw": {"type": "list", "items": {"type": "string"}, "suggest": "readings", "kind": "display", "label": "Board draw readings", "help": "Summed for the board draw graph.", "default": ["nvml-gpu/blackwell_power_draw_w", "nvml-gpu/ada_power_draw_w", "cpu/rapl.package-0.power_w"]},
"tui_readings": {"type": "object", "extra": "refuse", "kind": "display", "label": "Single readings", "help": "Readings the dashboard shows on its own lines.",
  "fields": {"cpu_temp": {"type": "string", "label": "CPU package temperature", "default": "hwmon-ro/thermal.x86_pkg_temp.thermal_zone4"}, "ecoflow_input": {"type": "string", "label": "EcoFlow input power", "default": "ecoflow/input_watts"}, "ada_states_covered": {"type": "string", "label": "Ada offset states covered", "default": "nvml-gpu/ada_offset_states_covered"}}}
```

Every `default` above equals the value in `tui.py` at `7225a70`. The schema is the check for these new keys; the terminal treats a value that fails it as absent (§9.3).

### §9.3 How the terminal reads them (`B/tui.py`)

One new pure function, `display(status)`, returns a dict with one entry per setting, each taken from `status["clients"]["ui"]` when present and well formed, else from the constant it replaces. "Well formed" is checked by small local predicates in `tui.py` (it imports neither `config.py`'s schema functions nor the schema file): a number setting must be an `int` or `float` that is not a `bool` (and above 0 for `tui_period_s`); a list setting must be a list in which every item is a dict holding every required field as a string (`rpm` may be `None`; `unit` one of `pwm`, `pct`; `idle` one of `bios`, `factory`, `service`); `tui_b70` and `tui_readings` are merged field by field over their defaults, taking only string fields (and for `temps` only a list of strings). A malformed setting falls back whole to its constant; it never raises and never blanks the pane.

| Setting | Read where | Rule |
|---|---|---|
| `tui_thermals` | `_thermal_rows` | the first 6 rows; fewer rows leave blank cells |
| `tui_thermals` + `tui_sensors` | `_btop_thermal_rows` | the first 8 of the two lists joined; fewer leave blank cells |
| `tui_power` | `_power_items`, `_power_rows`, `_btop_power_rows` | one row per entry; the sum line's rule (which rows count toward the budget) is unchanged: a row counts when its `limit` is the Blackwell, Ada or CPU PL2 limit key (`_SUM_LIMITS`), the three that `budget.py` sums; CPU PL1 is in `BUDGET` but not in the sum |
| `tui_fans` | `_fan_rows`, `_btop_fan_rows` | one row per entry not in `hide_fans`; the pane's height is the list's length |
| `fan_rpm` | the same two | when `fan_rpm[duty]["max"]` is a number and the fan has a speed reading, the speed cell reads `<rpm>/<max>` (whole numbers, no unit) if that fits its 9 cells, else it stays `<rpm> rpm`. `min` is shown by the web app only: the cell has no room for it |
| `tui_gpus` | `_gpu_rows`, `_btop_gpu_rows` | one row (wide: one stats row and one graph row) per entry |
| `tui_b70` | the B70 line in both, and `_fan_percent` | each literal replaced by its field |
| `tui_board_draw` | wherever `_BOARD_KEYS` is read | the list replaces the tuple |
| `tui_readings` | `:980`, `:1045`, `:1210` | each literal replaced by its field |
| `tui_temp_warn_c`, `tui_temp_hot_c`, `tui_bar_warn`, `tui_bar_hot` | the colouring pass at `:1745-1760` | the four constants replaced |
| `tui_period_s` | new pure function `start_period(arg, status)`: returns `arg` when it is not `None`, else `display(status)["tui_period_s"]` | `main`: `--period` default becomes `None`, and the positive check becomes `if args.period is not None and args.period <= 0`. `_run(stdscr, client, store, host, period, want_color=False)` keeps its signature; `period` may now be `None`: it sets `state["period"] = 1.0 if period is None else period`, and when `period is None` it sets `state["period"] = start_period(None, status)` once, on the first status reply it gets, and never again. `+` and `-` step from whatever `state["period"]` holds, along `PERIODS`, as today |

Each function named in the table gains one trailing keyword argument, `display=None`; inside, `d = display if display is not None else globals()["display"]({})` is not the form: name the parameter `disp` to avoid shadowing, so the signature tail is `disp=None` and the body starts `disp = display({}) if disp is None else disp`. Every existing call without it keeps today's output. `render` computes `disp = display(status)` once per frame and passes `disp=disp` to each. Module constants stay as the fallback values and keep their names, so existing tests that import them still pass. The set of modes that send `config_put` does not change: the curve form and take control on Set, exactly as at `7225a70`. No new mode, key binding, form or tab is added.

### §9.4 Wording notes that bind §8 and §4.1 together

- The third tab's label is `Modules`; §1's "Modules · <panel>" names that tab and its panel.
- §4.1's `Add this section` button and `Not configured` line are what `GenericSection` (§P7) shows. The tailored panels of §8.7 use their own wording instead (`Set up the policy`, `Set up alerts`, `Set up drift checks`).
- Wrappers. Every control a page packet builds without `Field` (a table, a radio group, a card list, a select) is wrapped in an element carrying `data-config-path={JSON.stringify(path)}` where `path` is the config path of the whole setting it edits: the core key (`["targets"]`, `["trips"]`, `["split_w"]`) or the section field (`["clients", "policy", "profiles"]`, `["clients", "drift", "checks"]`). A row or cell inside may carry its own deeper path as well. A panel that shows a section's set-up button, because the section is absent, carries the section's path (`["clients", "policy"]`).
- Covered. One rule, used by every test that asks whether a setting has a control: a leaf path `P` is covered when some wrapper's path equals `P` or is a prefix of `P`. A wrapper deeper than `P` does not cover it.
- The walk (§P13) runs on the live fixture, where every section is present. Web versions and baseline merges last of the four page packets; in its own worktree the other three tabs are still §P9's generic forms, which cover every leaf through `GenericSection`, so the walk is green there. The main agent reruns the walk after the last page merge, and that run is the verdict.
- Dates and times shown to a person are US Eastern.
- Existing helpers the web packets import, never edit (exact): `Panel` (named) from `@/components/views/Panel`; `LoadingBlock`, `StaleChip`, `EmptyState` from `@/components/kit/states`; `StatePill` from `@/components/kit/chips`; `SectionHeader` from `@/components/kit/SectionHeader`; `ConfigIcon` from `@/components/kit/icons`; `WriteNotice` (default; props `text: string | null`, `ok: boolean`, `onClose`) from `@/components/WriteNotice`; `sendBoardWrite(body: string): Promise<{ ok: boolean; status: number; error: string | null }>` from `@/components/useBoardWrite`; `usePoll(url, everyMs)` from `@/components/usePoll`, returning `{ data, stale, reload }`; `canonicalJson` from `@/lib/board-model`; `configOf`, `isStaleRefusal`, `boundsOf(list, key): Bounds | null` and `BUDGET_GROUP` from `@/lib/pages-model`; `newCurve(bounds: Bounds)` and type `Curve` from `@/lib/curve-config`; type `Bounds` (`{ min, max }`) from `@/lib/curve`; `CurveEditor` (default) from `@/components/CurveEditor`. The page header copies the header of the `Config.tsx` it replaces (`SectionHeader` with `ConfigIcon`, `StaleChip` fed `draft.stale`).
- A profile-name dialog shows a `config-policy` error as the text box's helper text and stays open. A refused `Delete` calls `draft.notify(<error>, false)`.

## §P Packets

Order: P2 → P3 → P4 → P5 → P6 → P7 → P8 → P9, one at a time. Then P10, P11, P12 and P13 may build at once, each in its own worktree: their file lists are pairwise disjoint except `README.md`, where each replaces only its own paragraph (P9 lays the four paragraphs down). P14 shares no file with any web packet except its own `README.md` paragraph and may build beside any packet after P3. Merges go one at a time with the full suite rerun after each; a `README.md` merge conflict is resolved by keeping both paragraphs.

Every packet section below starts from §0. Its "Read" line names the only other sections its builder needs. "Tests" lists each acceptance test by name with its input and expected result; a builder may add tests but must not rename or drop these. Python tests are `unittest.TestCase` methods in the named file (the repo's style); web tests are vitest `it(...)` titles.

README text: each packet adds or replaces exactly the paragraph named, inside "## Board management center (boardctl)". A new paragraph goes directly after the paragraph named as its anchor, with one blank line each side. The text given is exact.

Page tests (P9 to P13). A page test renders its component inside a small wrapper that calls `useConfigDraft()` and passes the result as `draft`. `fetch` is faked with `serve(routes, writes)` from `W/tests/pages/fixtures.tsx` (read, never edited), with `routes` = its `ROUTES` plus `"/api/board/config": { ok: true, doc: <fixture live>, expect: "sig-1" }`, `"/api/board/config/schema": { ok: true, ...<fixture schema> }`, `"/api/board/config/defaults": { ok: true, doc: <fixture defaults> }`, and for P13 `"/api/board/config/versions"`. "Default fixture" means the same with `doc` = the fixture's `defaults`. `serve` answers every URL but `/api/board/write`, whatever the method, with `routes[url] ?? {}` and status 200, reading `routes` at call time; so a test adds `"/api/board/config/check": { ok: true, faults: [], blocking: [] }` to `routes`, changes a reply mid-test by assigning to its `routes` object, and keys a query URL by its whole string (`"/api/board/config/versions?id=<id>"`). A URL not in `routes` answers `{}`. The third argument of `serve` is the reply to every write. To count or inspect calls, use the `vi.fn` that `serve` returns. The fixture file is `W/tests/fixtures/config-fixture.json` (§Z).

Common stop conditions (every packet): repo HEAD is not the last receipted commit when the packet starts; a file outside the packet's list is needed; the full suite is red and the cause is outside the packet's files; a rule in this spec contradicts the code's behaviour at HEAD; a ceiling is reached before the outcome is complete.

### §P2 Daemon config schema

Ceilings: 7 files, 800 changed lines, 50 commands. Read: §1.1, §2, §3 (the `config.py` rows), §4.1 (the file object shape, the `found` map and the `PLUGIN_ENTRY` merge; `config.sections` itself is P3's), §5.1.

Files: `B/schema.py` (new), `B/test_schema.py` (new), `B/config.py`, `B/api.py`, `B/core.py`, `B/test_config_schema.py` (new), `README.md`.

Build:
1. `B/schema.py`, a frozen leaf: imports only from `re`, `json`, `math`, `os.path`, `ipaddress`; top level holds only imports, constants, `def`s. Exact names:
   - `TYPES = ("number", "integer", "string", "boolean", "object", "map", "list", "tuple", "any_of", "json")`
   - `FAULT_TEXT`: dict, code → template, every row of §2.2 except `format`, plus keys `"format:key"`, `"format:abs_path"`, `"format:lane_host"`, `"format:regex_one_group"` holding the §2.3 templates.
   - `TYPE_WORDS = {"number": "a number", "integer": "a whole number", "string": "text", "boolean": "true or false", "object": "an object", "map": "an object", "list": "a list", "tuple": "a list of {n} items"}`
   - `path_text(path)` → segments joined with `" › "`, each through `str`.
   - `fault(path, code, **fill)` → `{"path": list(path), "code": code, "message": ...}`; for code `format` the template key is `"format:" + fill["format"]`.
   - `faults(node, value, path=())` → list of faults, per §2.1 to §2.4. Never raises on any JSON value. A `rising_by` check compares only items that are lists long enough with number elements; others are skipped (their own node reports them). `unique_by` skips items that are not objects or lack the field.
   - `check_node(node)` → `None` when the node is well formed, else a reason string. Refuses: not a dict; `type` missing or not in `TYPES`; `format` not one of the four; a `rules` entry whose `rule` is not `le` or `key_of`; `pattern` that `re.compile` rejects; `fields` not a dict; `items` of a tuple not a list; `options` not a list; and any child node (`fields` values, `keys`, `values`, `items`, `options`) that `check_node` refuses, as `"<child>: <reason>"`.
2. `B/config.py`: add `SCHEMA` (§5.1; every field of §1.1 with `label`, `help`, `unit` where the table has one, `kind`, `group`, `default`), `PLUGIN_ENTRY` (§4.1), `secret_paths(raw)`, `faults(raw, sections=None)` (§5.1) and rebuild `CHECKS` from `SCHEMA` (§5.1). Delete the hand-written lambdas and the helpers `_is_num`, `_is_int`, `_all` if nothing else uses them. `check`, `defaults`, `secret_names`, `load`, `VaultStore` keep their behaviour and texts. `SCHEMA` is built after `DEFAULTS`; `default` values are read from `DEFAULTS`, not retyped.
3. `B/core.py`: `self.serving = None` in `Core.__init__`; `status()` gains `"serving": self.serving`; new method `config_schema(self)` returning, under `self.lock`, `{"core": config.SCHEMA, "plugin_entry": config.PLUGIN_ENTRY, "sections": [], "skipped": {}, "fault_text": schema.FAULT_TEXT, "defaults": config.defaults()}` (P3 fills `sections` and `skipped`).
4. `B/api.py`: op `config_schema` in `_do`, beside the other read ops, returning `{"ok": True, **core.config_schema()}`; in `serve`, after the chown block, `core.serving = {"socket": path, "write_group": core.cfg["write_group"]}`.
5. `README.md`: new paragraph after `**Config** (`config.py`)`: `**Config schema** (`schema.py`, `config.SCHEMA`). Every core key has one schema row: its type, range, unit, default, help text and panel. The load checks (`config.CHECKS`) are built from those rows, so a row and its check cannot disagree. `config.faults(doc)` lists every fault of a document as `{path, code, message}`, where `path` is a list of segments. The read op `config_schema` serves the rows, and `status.serving` reports the `socket` and `write_group` the running daemon started with.`

State model: none — pure functions and one value set once at serve time.

Tests, `B/test_schema.py` (class `SchemaTests`):

| Test | Input | Expected |
|---|---|---|
| `test_each_code` | one `subTest` per row of the table below | the exact list of (path, code) |
| `test_worked_examples` | the seven rows of §2.5 | the faults shown there |
| `test_message_text` | `faults({"type": "number"}, "x", ["clients", "policy", "period_s"])`; and the same with `path=()` | `clients › policy › period_s: must be a number`; `must be a number` |
| `test_all_faults_are_collected` | object node with two bad fields | two faults, in field order |
| `test_never_raises` | each of `None`, `True`, `1`, `"x"`, `[]`, `{}`, `[[1]]`, `{"a": {"b": []}}` against each node of the `test_each_code` table | returns a list |
| `test_check_node` | `{}`, `{"type": "nope"}`, `{"type": "string", "format": "nope"}`, `{"type": "object", "rules": [{"rule": "nope"}]}`, `{"type": "string", "pattern": "("}`, `{"type": "object", "fields": {"a": {"type": "nope"}}}`; and the §2.5 curve node | a string each; `None` for the curve node |
| `test_leaf_imports_stdlib_only` | `ast.parse` of `schema.py` | every imported module name is in `{"re", "json", "math", "os", "os.path", "ipaddress"}`; no top-level statement other than import, assign, function def, docstring |

`test_each_code` rows (node · value · faults as path:code; path `[]` is the root):

| Node | Value | Faults |
|---|---|---|
| `{"type":"number"}` | `True` | `[]`:type |
| `{"type":"integer"}` | `1.0` | `[]`:type |
| `{"type":"string"}` | `1` | `[]`:type |
| `{"type":"boolean"}` | `0` | `[]`:type |
| `{"type":"object"}` | `[]` | `[]`:type |
| `{"type":"list","items":{"type":"string"}}` | `{}` | `[]`:type |
| `{"type":"tuple","items":[{"type":"number"},{"type":"integer"}]}` | `[1]` | `[]`:type |
| `{"type":"number","min":1}` | `0` | `[]`:min |
| `{"type":"number","max":1}` | `2` | `[]`:max |
| `{"type":"number","xmin":0}` | `0` | `[]`:xmin |
| `{"type":"number","finite":true}` | `float("inf")` | `[]`:finite |
| `{"type":"string","min_len":1}` | `""` | `[]`:min_len |
| `{"type":"string","pattern":"[a-z]+@[a-z]+"}` | `"a@"` | `[]`:pattern |
| `{"type":"string","format":"key"}` | `"pwm1"` | `[]`:format |
| `{"type":"string","format":"abs_path"}` | `"x/y"` | `[]`:format |
| `{"type":"string","format":"lane_host"}` | `"10.0.0.5"`; passes: `"localhost"`, `"127.0.0.1"`, `"172.30.88.20"` | `[]`:format; none |
| `{"type":"string","format":"regex_one_group"}` | `"(a)(b)"`, `"("`, `"a"`; passes: `"v(\\d+)"` | `[]`:format each; none |
| `{"type":"object","required":["a"],"fields":{"a":{"type":"number"}}}` | `{}` | `["a"]`:required |
| `{"type":"object","fields":{}}` | `{"b":1}` | `["b"]`:extra |
| `{"type":"object","extra":"keep","fields":{}}` | `{"b":1}` | none |
| `{"type":"list","min_items":2,"items":{"type":"number"}}` | `[1]` | `[]`:min_items |
| `{"type":"list","max_items":1,"items":{"type":"number"}}` | `[1,2]` | `[]`:max_items |
| `{"type":"list","unique_by":"name","items":{"type":"object","extra":"keep","fields":{}}}` | `[{"name":"a"},{"name":"a"}]` | `[1]`:unique |
| `{"type":"list","rising_by":0,"items":{"type":"tuple","items":[{"type":"number"},{"type":"number"}]}}` | `[[2,0],[1,0]]` | `[1]`:rising |
| `{"type":"any_of","options":[{"type":"integer"},{"type":"string"}]}` | `1.5`; passes: `1`, `"a"` | `[]`:no_option; none |
| `{"type":"map","values":{"type":"number"},"max_json_chars":5}` | `{"abc":1}` | `[]`:too_long |
| `{"type":"map","keys":{"type":"string","min_len":1},"values":{"type":"number"}}` | `{"":1}` | `[""]`:min_len |
| `{"type":"object","fields":{"a":{"type":"number"},"b":{"type":"number"}},"rules":[{"rule":"le","a":"a","b":"b"}]}` | `{"a":2,"b":1}`; `{"a":"x","b":1}`; `{"a":2}` | `["a"]`:le; `["a"]`:type only; none |
| `{"type":"object","fields":{"p":{"type":"string"},"m":{"type":"map","values":{"type":"json"}}},"rules":[{"rule":"key_of","field":"p","map":"m"}]}` | `{"p":"x","m":{"y":1}}` | `["p"]`:key_of |
| `{"type":"number","null_ok":true}` | `None` | none |
| `{"type":"json"}` | `{"a":[1,"x",None]}` | none |

Tests, `B/test_config_schema.py` (class `ConfigSchemaTests`):

| Test | Input | Expected |
|---|---|---|
| `test_every_default_key_has_a_schema_field` | `config.DEFAULTS`, `config.SCHEMA["fields"]` | equal key sets (24) |
| `test_checks_are_built_from_the_schema` | for each key and each of `DEFAULTS[key]`, `None`, `"x"`, `-1`, `1.5`, `[]`, `{}` | `CHECKS[key](v) == (not schema.faults(SCHEMA["fields"][key], v, [key]))`; and `inspect.getsource(config)` holds no `lambda v: _is_num` |
| `test_defaults_pass` | `config.faults({})`; `config.faults(config.defaults())` | `[]` both |
| `test_check_texts_unchanged` | `config.check` on `[]`; `{"x": 1}`; `{"clients": {"ui": {"api_token": "x"}}}`; `{"tick_s": "1"}`; `{"tick_s": 9}` | `ConfigError` texts exactly as at `7225a70` for those inputs: read them from `config.check` at HEAD before editing and paste them into the test |
| `test_faults_order_and_codes` | `{"zz": 1, "tick_s": "1", "trip_clear_ticks": 0}` | codes in order `unknown_key`, `type`, `min`; paths `["zz"]`, `["tick_s"]`, `["trip_clear_ticks"]` |
| `test_faults_not_object` | `[]` | one fault, path `[]`, code `not_object` |
| `test_rules_see_defaults` | `{"tick_s": 9}` | one fault `["tick_s"]`:`le` |
| `test_secret_paths` | `{"clients": {"ui": {"api_token": "x"}}}` | `[["clients", "ui", "api_token"]]`; and `config.faults` of it holds a `secret_name` fault at that path |
| `test_plugin_entry_checked_only_with_sections` | `{"plugins": {"ec": {"enabled": "yes"}}}` with `sections=None`, then `sections={}` | `[]`; then one fault `["plugins", "ec", "enabled"]`:`type` |
| `test_section_node_applied` | `{"clients": {"x": {"n": "a"}}}` with `sections={("clients", "x"): {"section": ["clients", "x"], "schema": {"type": "object", "fields": {"n": {"type": "number"}}}}}` | one fault `["clients", "x", "n"]`:`type` |
| `test_presentation_matches_census` | every field of `SCHEMA["fields"]` | has `label`, `help`, `kind` in (`device`, `daemon`, `display`), `group` in the seven of §5.1; `default == DEFAULTS[key]` for all but `plugins_dir`, which has none; `socket` and `write_group` have `restart` true |
| `test_config_schema_op` | `Api._do`/`reply` with `{"op": "config_schema"}` and a uid with no write permission (build the core and api as `test_core.py` does) | `ok` true; keys `core`, `plugin_entry`, `sections`, `skipped`, `fault_text`, `defaults`; `json.dumps` of the reply succeeds |
| `test_status_reports_serving` | a core before `api.serve`; then after `api.serve` on a temp socket path | `status()["serving"]` is `None`; then `{"socket": <that path>, "write_group": <cfg value>}` |

If a detail is missing: do what `config.check` does at HEAD for that input, and record it. Stops: the common ones; any existing test in `test_config_vault.py` or `test_core.py` that can only pass by changing which values `CHECKS` accepts.

### §P3 Section schemas as data

Ceilings: 15 files, 1400 changed lines, 50 commands. Read: §2, §3 (module rows), §4, §9.2.

Files: `B/policy.schema.json`, `B/alerts.schema.json`, `B/drift.schema.json`, `B/ui.schema.json`, `B/plugins/lanes/config.schema.json`, `B/plugins/nvbios/config.schema.json` (all new, content exactly §4.2 with the §9.2 fields in `ui.schema.json`), `B/config.py`, `B/core.py`, `B/test_section_schemas.py` (new), `B/test_policy.py`, `B/test_alerts.py`, `B/test_drift.py`, `B/plugins/lanes/test_lanes.py`, `B/plugins/nvbios/test_nvbios.py`, `README.md`.

Build:
1. The six files. Each is one JSON object, indented two spaces, keys in the order `section`, `title`, `owner`, `default`, `schema`, `cases`.
2. `B/config.py`: `sections(plugins_dir, core_dir=None)` per §4.1; `core_dir` defaults to the folder of `config.py` and exists so tests can point at a temp folder. Required fields of a file: `section`, `title`, `default`, `schema` (`owner` and `cases` optional). A missing or unreadable `plugins_dir` yields no plugin files and no error. Skip reasons, exact: `"unreadable: <strerror>"`, `"not JSON"`, `"missing field <name>"`, `"bad section"`, `"duplicate of <first file's name>"`, `"bad schema: <check_node reason>"`.
3. `B/core.py`: `config_schema()` now calls `found, skipped = config.sections(self.cfg["plugins_dir"])` and returns `"sections": [{k: v for k, v in f.items() if k != "cases"} for f in sorted(found.values(), key=lambda f: f["section"])]` and `"skipped": skipped`.
4. One new test method in each of the five module test files, per §4.3, plus in `test_policy.py`, `test_alerts.py` and `test_drift.py` a second method `test_schema_defaults_match_this_module`: the file's `schema.fields.period_s.default` equals the module's `DEFAULT_PERIOD_S`; policy also `dwell_s` = `DEFAULT_DWELL_S`; alerts also `min_gap_s` = `DEFAULT_GAP_S`.
5. `README.md`: new paragraph after `**Config schema**`: `**Section schemas** (`*.schema.json`). The settings of a client module or a plugin are described by a data file that sits beside it: `policy.schema.json`, `alerts.schema.json`, `drift.schema.json`, `ui.schema.json`, and `config.schema.json` in a plugin's folder. The core finds them by file name and names no module. A file that cannot be read is skipped and named by the `config_schema` op; a section with no file is stored unchecked. Each file carries test cases that both the core's test and the module's own test read.` And directly after `**Fan display settings**` one new paragraph: `**Terminal display settings.** Described when the terminal dashboard packet lands.`

State model: the "Situation" table of §4.1 (five rows).

Tests, `B/test_section_schemas.py` (class `SectionSchemaTests`):

| Test | Input | Expected |
|---|---|---|
| `test_six_files_are_found` | `config.sections(<repo plugins dir>)` | `found` keys are exactly the six sections of §4.2; `skipped == {}` |
| `test_cases_match_the_schema_verdict` | every `cases` entry of every found file | `case["ok"] == (not schema.faults(file["schema"], case["value"], []))`; each file has at least one `ok: true` and one `ok: false` case |
| `test_defaults_pass_their_schema` | each file's non-null `default` | no fault |
| `test_schema_file_shape` | each file | keys ⊆ the six; `section` is a two-item list starting `clients` or `plugins`; `check_node(schema)` is `None` |
| `test_ui_file_holds_the_tui_fields` | `ui.schema.json` | its `fields` keys are `hide_fans`, `fan_rpm` and the thirteen `tui_*` names of §9.2, in that order |
| `test_no_field_is_named_like_a_secret` | every field name at any depth of every file | `config.secret_names({name: 1}) == []` |
| `test_broken_files_are_skipped_and_named` | a temp `core_dir` holding `a.schema.json` = `{`, `b.schema.json` lacking `schema`, `c.schema.json` with `section: ["x"]`, `d.schema.json` and `e.schema.json` both for `["clients", "d"]`, `f.schema.json` with `schema: {"type": "nope"}` | `found` has only `("clients", "d")`; `skipped` has `a`, `b`, `c`, `e`, `f` file names with the reasons of step 2 |
| `test_missing_plugins_dir_is_not_an_error` | `config.sections("/nonexistent")` | the four core-side sections found; `skipped == {}` |
| `test_removing_a_file_removes_only_its_section` | copy the four core-side files to a temp `core_dir` without `policy.schema.json`; `config.faults({"clients": {"policy": {"period_s": "x"}}}, found)` | no fault; the other three sections still found |
| `test_plugin_file_merges_with_enabled` | `config.faults({"plugins": {"nvbios": {"enabled": "x", "paths": {"nope": "/a"}}}}, found)` | faults `["plugins","nvbios","enabled"]`:type and `["plugins","nvbios","paths","nope"]`:extra |
| `test_config_schema_op_lists_sections` | `core.config_schema()` | six `sections`, sorted by `section`, none holding `cases` |
| `test_core_imports_no_module` | `ast.parse` of `config.py`, `core.py`, `api.py`, `schema.py` | no import of a name in `policy`, `alerts`, `drift`, `tui`, `history`, `web`, `plugins`; the only string constants holding `schema.json` are `"*.schema.json"` and `"config.schema.json"` |

Module tests (five): `test_schema_cases_agree_with_this_module`, per §4.3.

If a detail is missing: a schema states what the module's own check does at HEAD; where they differ on a case, that is a stop, not a choice. Stops: the common ones; a module check the node format cannot state; a case where schema and module disagree.

### §P4 Config check and defaults ops

Ceilings: 9 files, 800 changed lines, 50 commands. Read: §5 (all), §4.1.

Files: `B/config.py`, `B/core.py`, `B/api.py`, `B/cli.py`, `B/config_faults.json` (new), `B/config_live_like.json` (new; the main agent writes it before dispatch, the builder only reads it), `B/test_config_faults.py` (new), `B/test_config_vault.py`, `README.md`.

Build: `config.blocking` and `config.default_document` (§5.1, §5.3); `Core.config_check`, `Core.config_defaults` (§5.1); ops `config_check` and `config_defaults` in `api._do` beside the read ops; the `config_put` gate and the two CLI rows of §5.2; `B/config_faults.json` with the 25 cases of §5.4. In `Core`, `found` is `config.sections(self.cfg["plugins_dir"])[0]`, read fresh on each call. CLI: parser line `csub.add_parser("check").add_argument("file")`, beside the other `csub` parsers. In `cli.config_main` the branch `if args.csub == "check":` is the first statement after the docstring, before any `store` call, so it needs no vault. It reads `args.file` (`-` reads `sys.stdin`); text that is not JSON prints `boardctl: not JSON: <error>` to stderr and returns 1. Else `found = config_mod.sections(doc["plugins_dir"] if isinstance(doc, dict) and isinstance(doc.get("plugins_dir"), str) else config_mod.defaults()["plugins_dir"])[0]`, then it prints each `message` of `config_mod.faults(doc, found)` on its own stdout line and returns 1, or prints `boardctl: no faults` and returns 0. The docstring's `show | edit | set | import` gains `| check`. README, new paragraph after `**Section schemas**`: `**Config check and defaults.** The read op `config_check` takes a document and answers every fault in it and which of them are new against the stored config; it stores nothing. `config_put` and the CLI's direct write refuse a document that adds a fault, and leave a fault that was already stored alone. The read op `config_defaults` answers the system default document: `manage` empty, no target, no trip, one empty policy profile, no drift check, no alerts. Under it boardctl drives nothing, so every fan, limit and clock stays with its BIOS, firmware or driver. `boardctl config check FILE` lists a file's faults without writing.`

State model: the write-gate table of §5.2 (six rows).

Tests, `B/test_config_faults.py` (class `ConfigFaultTests`; build cores as `test_core.py` does, in store mode with its fake store; unless a row says otherwise the stored document is `config_live_like.json` and `plugins_dir` is the repo's `B/plugins`):

| Test | Input | Expected |
|---|---|---|
| `test_fault_table` | each case of `config_faults.json`: start from its base, apply its patch | `{(tuple(f["path"]), f["code"]) for f in config.faults(doc, found)}` equals the case's `faults` set |
| `test_table_holds_the_required_cases` | the file | the 25 names of §5.4 are present; exactly one case has `web: false` |
| `test_default_document_is_clean` | `config.faults(config.default_document(found), found)` | `[]` |
| `test_default_document_manages_nothing` | `config.default_document(found)` | `manage == []`, `targets == {}`, `overrides == {}`, `trips == {}`, `inputs == {}`, `split_w is None`, `plugins == {}`, `clients["policy"]["profiles"] == {"default": {}}`, `clients["drift"]["checks"] == []`, `"alerts" not in clients` |
| `test_live_like_is_clean_and_holds_no_live_id` | `config_live_like.json` | no fault; `account_id`, `group_id`, `session` equal the fake ids of §5.4; its top-level key set equals §1's live census |
| `test_check_never_stores` | `core.config_check` on a clean document, then on `{"tick_s": "x"}` | the fake store's write count is unchanged; `core.doc` and `core.cfg` unchanged; no journal line added |
| `test_check_reports_only_new_faults_as_blocking` | stored doc with `clients.ui.theme = "dark"`; check the same doc plus `tick_s = "x"` | `faults` holds both; `blocking` holds only `["tick_s"]`:type |
| `test_config_put_refuses_a_new_fault` | `config_put` of the stored doc plus `clients.policy.profile = "gone"`, right signature | `Refused` whose text starts `refused: the config has 1 new fault(s): clients › policy › profile:`; store write count unchanged |
| `test_config_put_keeps_an_old_fault` | stored doc already holds `clients.ui.theme = "dark"`; `config_put` of it plus `tick_s = 2` | accepted; `core.cfg["tick_s"] == 2` |
| `test_persisted_set_is_not_gated` | stored doc holds the old fault above; a persisted `set` as `test_core.py` does one | accepted |
| `test_ops_answer_without_write_permission` | `config_check` and `config_defaults` through the api with a uid outside the write group | `ok` true; `config_defaults` reply `doc` equals `default_document(found)` |
| `test_check_needs_a_doc` | `{"op": "config_check"}` | `ok` false, error `missing field 'doc'` |

`B/test_config_vault.py`, three new methods in its CLI test class: `test_cli_check_file_lists_faults` (a temp file holding `{"tick_s": "x"}` → return 1, stdout holds `tick_s: must be a number`); `test_cli_check_file_clean` (`{}` → return 0, stdout `boardctl: no faults`); `test_direct_write_refuses_a_new_section_fault` (daemon down, `_write` of a doc whose `clients.policy.profile` names no profile → return 1, stderr starts `boardctl: refused: the config has 1 new fault(s)`, store unchanged).

If a detail is missing: the daemon refuses and writes nothing. Stops: the common ones; `config_live_like.json` absent, or its key set differing from §1's census; the default document failing its own check.

### §P5 Config versions

Ceilings: 5 files, 700 changed lines, 50 commands. Read: §6, §5.1 (the two version ops).

Files: `B/versions.py` (new), `B/test_versions.py` (new), `B/core.py`, `B/api.py`, `README.md`.

Build: §6 exactly. `Core.config_versions(self)` → `{"versions": versions.listing(dir), "error": self._versions_error}` where `self._versions_error` (set in `__init__` to `None`) holds the V8 text or `None`; in file mode `{"versions": [], "error": None}`. `Core.config_version(self, version_id)` maps `KeyError` to `Refused("refused: no config version <id>")` and `ValueError` to `Refused("refused: config version <id> is unreadable")`; in file mode every id is refused as "no config version". `<id>` in a refusal is `str(version_id)[:40]`. Ops `config_versions` and `config_version` (field `id`) in `api._do` beside the read ops. `versions.py` imports only the standard library and nothing from the package. README, new paragraph after `**Config check and defaults**`: `**Config versions** (`versions.py`). Each time the stored config changes, the daemon keeps the new document under `var/lib/boardctl/config-versions/`, newest 50, with the time, who changed it, and whether it changed outside the daemon. The read ops `config_versions` and `config_version` list them and return one. A restore is an ordinary `config_put` of an old document. A version file holds no secret: a document that names one is never recorded. If a version cannot be written the config change still stands and the fault is journaled.`

State model: the V1–V12 table of §6.

Tests, `B/test_versions.py`: the twelve named in §6, each driving the row's state and asserting its "What happens" cell, plus: `test_listing_is_newest_first` (three records with rising `now` → ids in falling order); `test_record_writes_private_files` (dir mode `0o700`, file mode `0o600`, no `.tmp` left); `test_file_mode_answers_empty` (`store=None` core → `{"versions": [], "error": None}` and a refused `config_version`); `test_versions_imports_stdlib_only` (`ast`: no relative import); `test_ops_answer_without_write_permission`. V8 is driven by making the versions directory a regular file. V7 writes 50 files with `versions.record` and distinct `sig` values, then one more.

If a detail is missing: the config write always wins over the version write. Stops: the common ones; a hook point of §6 that does not exist at HEAD under that name.

### §P6 Bridge and web routes

Ceilings: 10 files, 600 changed lines, 40 commands. Read: §7, §5.1 (request and reply shapes).

Files: `B/web/bridge.py`, `B/web/test_bridge.py`, `W/lib/bridge.ts`, `W/tests/helpers.ts`, `W/tests/board.test.ts`, `W/app/api/board/config/schema/route.ts`, `W/app/api/board/config/check/route.ts`, `W/app/api/board/config/defaults/route.ts`, `W/app/api/board/config/versions/route.ts` (four new), `README.md`.

Build: §7 exactly. `W/tests/helpers.ts`: `DAEMON_OPS` gains the five names after `"journal"`; `WRITE_OPS` is unchanged. The check route reads the body with `await request.json()` inside `try`; a throw, a non-object, or an object without an own `doc` property is the 400 of §7. README: in the `**API**` paragraph nothing changes; new paragraph after `**Config versions**`: `**Web bridge ops.** The web bridge forwards thirteen ops: the eight it had and the five config read ops. The web app serves them at `/api/board/config/schema`, `/check`, `/defaults` and `/versions`, each behind a session.`

State model: none — stateless pass-through.

Tests. `B/web/test_bridge.py`: `test_ops_are_the_thirteen` (`len(b.OPS) == 13` and the five names are in it); the existing loop over `b.OPS` covers forwarding. `W/tests/board.test.ts`: rename the eight-ops test to `only the thirteen daemon ops and only the four write ops ever reach the bridge` with both lengths 13 and `WRITE_OPS` 4; retitle `daemonCall refuses an op outside the eight without a bridge call` to `daemonCall refuses an op outside the thirteen without a bridge call` (body unchanged); and add:

| Test | Input | Expected |
|---|---|---|
| `config schema route needs a session` (and the same title for `check`, `defaults`, `versions`: four tests) | the route's handler with no session cookie | 401, body `{ ok: false, error: "unauthorized" }`, `bridge.daemonCalls` length unchanged |
| `config schema route sends config_schema` | GET with a session | last daemon call body `{ op: "config_schema" }`, status 200 |
| `config defaults route sends config_defaults` | GET with a session | `{ op: "config_defaults" }` |
| `config check route sends the doc` | POST `{ doc: { tick_s: 2 } }` with a session | `{ op: "config_check", doc: { tick_s: 2 } }` |
| `config check route refuses a body without doc` | POST `{}`; POST text `nope` | 400, body `{ ok: false, error: "body must be a JSON object with doc" }`, no daemon call |
| `config check route is not a write` | POST `{ doc: {} }` with a session | the last `bridge.daemonCalls` entry has `op` `config_check`, and `WRITE_OPS` does not contain `config_check` |
| `config versions route lists` | GET, no query | `{ op: "config_versions" }` |
| `config versions route reads one` | GET `?id=1765771200000-0123456789ab` | `{ op: "config_version", id: "1765771200000-0123456789ab" }` |

If a detail is missing: copy `W/app/api/board/status/route.ts`. Stops: the common ones; a need to change `bridge.forward`, the write route or any auth file.

### §P7 Web config controls

Ceilings: 7 files, 1000 changed lines, 40 commands. Read: §2, §4.1 (the section file shape and the `PLUGIN_ENTRY` merge), §5.1 (the `config_schema` reply and the `config.faults` row, which `docFaults` mirrors), §5.3 ("at default"), §8.2, §8.3, §9.4.

Files: `W/lib/config-schema.ts`, `W/components/config/Field.tsx`, `W/components/config/GenericSection.tsx`, `W/tests/config-schema.test.ts`, `W/tests/config-field.test.tsx`, `W/tests/fixtures/config-fixture.json` (new; the main agent writes it before dispatch: `{"schema": <a config_schema reply from a core at the P6 commit>, "defaults": <its config_defaults doc>, "live": <B/config_live_like.json>}`; the builder only reads it), `README.md`.

Build: `config-schema.ts` per §8.3, plus:

```ts
export type FieldHost = { schema: SchemaReply | null; defaultsDoc: unknown; doc: unknown; faults: Fault[];
  suggestions: { actuators: string[]; readings: string[]; plugins: string[] };
  set(path: Path, value: unknown): void; remove(path: Path): void; reset(path: Path): void };
```

`Field.tsx`: `export default function Field({ host, path, node, label }: { host: FieldHost; path: Path; node?: SchemaNode; label?: string })`. `node` defaults to `nodeAt(host.schema, path)`, `label` to the node's `label` or the last segment; the value is `getAt(host.doc, path)`; an absent value shows the default (`defaultAt`) in the control. It renders the C-row for the node (§8.2) and calls `host.set`, `host.remove` or `host.reset`. Nested rows (C7 to C11) render child `Field`s with the child path and node. `GenericSection.tsx`: `export default function GenericSection({ host, path, title }: { host: FieldHost; path: Path; title: string })`: a `Panel` titled `title`; when the value at `path` is absent and a schema section exists: the line `Not configured` and the button `Add this section` (sets the section file's `default`, or `{}` when it is null); otherwise one `Field` for `path`. README, new paragraph after `**Web bridge ops**`: `**Web config controls.** The web app draws every config field from the served schema: one control per schema type, the unit and allowed range under it, a `default` mark when the field holds its default, and a reset beside it when it does not.`

State model: none — controlled inputs; the value lives in the host.

Tests, `W/tests/config-field.test.tsx`, one per §8.2 row, each rendering `Field` with a fake host that records calls:

| Test | Input | Expected |
|---|---|---|
| `C1 number` | node of `tick_s`, type `2.5` | `set(["tick_s"], 2.5)`; unit `s` and `at least 0.01 s` shown; typing `abc` calls nothing and shows `Enter a number.` |
| `C2 integer` | node of `trip_clear_ticks`, type `1.5` | no call; `Enter a whole number.` |
| `C3 string with suggestions` | curve `input` node, suggestions `readings: ["ec/temp_cpu"]` | the option is offered; free text `x/y` calls `set` with it |
| `C4 boolean` | `PLUGIN_ENTRY.fields.enabled`, click | `set(path, true)` |
| `C5 null_ok` | `split_w` with a value; tick the `Read the shares from the rtx-power files` box | `set(["split_w"], null)`; inner control hidden |
| `C6 list of strings` | `hide_fans`, add `ec/pwm4` | `set(["clients","ui","hide_fans"], ["ec/pwm4"])` |
| `C7 list of objects` | drift `checks` with one item; click `Add`, then `Remove` on row 1, then `Move down` on row 0 of two | set with two items (new item all defaults); set with one; set with order swapped |
| `C8 map` | `trips` `{}`; add key `ec/temp_cpu`; add it again | set `{"ec/temp_cpu": 0}`; second add calls nothing and shows `That name is already used.` |
| `C9 object` | path `["plugins", "ec"]`, node `{"type": "object", "extra": "keep", "fields": {"enabled": {"type": "boolean", "label": "On"}}}`, value `{"enabled": true, "foo": 1}` | the `On` switch, then an `Other fields` box whose text is `{\n  "foo": 1\n}`; typing `{"foo": 2}` there calls `set(["plugins", "ec"], {"enabled": true, "foo": 2})` |
| `C10 tuple` | a curve point `[45, 77]`, change the second box to `80` | set `[45, 80]` |
| `C11 any_of` | a lane holding `8080` | `Form` select shows the first option; choosing the second sets `{"host": "", "port": 0}` |
| `C12 json` | a section with no schema; type `{"a": 1}`; type `{` | set `{a: 1}`; then no call and `Not valid JSON.` |
| `default mark and reset` | `tick_s` absent; then `tick_s: 2` | `default` chip; then a `Reset Tick to default` button whose click calls `reset(["tick_s"])` |
| `fault text shows under its field` | host faults `[{path: ["tick_s"], code: "min", message: "tick_s: must be at least 0.01"}]` | the message is in the field's wrapper |
| `wrapper carries the path` | any field | `[data-config-path='["tick_s"]']` exists |

`W/tests/config-schema.test.ts`: `schemaOf accepts the fixture and refuses a reply missing core`; `pathText joins with ›`; `faultsOf matches the worked examples` (§2.5's seven rows); `faultsOf skips regex_one_group` (`"(a)(b)"` → none); `docFaults is clean for the default and live fixtures`; `docFaults reports unknown_key and secret_name` (`{colour: 1}`, `{clients: {ui: {api_token: "x"}}}`); `setAt creates parents and copies` (the input is not mutated); `removeAt drops the key`; `nodeAt resolves a plugin entry, a section field and an unknown section` (third is `{type: "json"}`); `atDefault follows §5.3` (absent with a declared default → true; equal to the default document → true; different → false); `rangeText rows` (the four forms of §8.2); `leafPaths lists the 22 core keys other than plugins and clients, and every section field` (it holds neither `["plugins"]` nor `["clients"]`).

If a detail is missing: use the plainest MUI control already used in `W/components/SetDialog.tsx`. Stops: the common ones; a control that needs a package not in `package.json`.

### §P8 Web config draft

Ceilings: 5 files, 600 changed lines, 40 commands. Read: §8.3 (types), §8.4, §5.4 (the fault table's format), §9.4 (the helper imports), §P "Page tests" (the fake `fetch` and the fixture; `/api/board/status` and `/api/board/list` answer with `STATUS` and `LIST` of `W/tests/pages/fixtures.tsx`, which is read, never edited).

Files: `W/lib/config-draft.ts`, `W/components/config/useConfigDraft.ts`, `W/tests/config-draft.test.ts`, `W/tests/config-faults.test.ts`, `README.md`.

Build: §8.4 exactly. `ConfigDraft` satisfies `FieldHost` (§P7), so a section passes `draft` as `host`. README, new paragraph after `**Web config controls**`: `**Web config draft.** Edits are kept in the browser as a list of changes over the stored config. The browser checks them against the served schema as you type, and asks the daemon's `config_check` before any preview. Faults the stored config already has are shown but do not block.`

State model: the D1–D13 table of §8.4.

Tests, `W/tests/config-draft.test.ts`: thirteen tests titled `D1 loaded, no edits` … `D13 a fault that the stored document already has` (the row's first cell), each feeding `reduceDraft` the row's events from `EMPTY_DRAFT` (base: the fixture's `live`) and asserting `phaseOf` and the state the row names (D12: `dropped` holds the edit whose parent became a number; D9: `edits` is `[]`). Plus: `applyEdits drops an edit under a scalar parent`; `addEdit replaces an edit beneath the same path`; `diffEdits replaces a list whole and removes a missing key`; `blockingOf compares path and code`; `hook loads and reports clean` (fake `fetch` answering the five URLs from the fixture → `loading` false, `phase` `clean`); `hook check posts the doc` (one POST to `/api/board/config/check` with body `{ doc }`; reply faults at `["tick_s"]` → resolves `false`, phase `faulted`); `hook check failure keeps the draft` (fetch rejects → resolves `false`, phase `changed`); `hook survives malformed bodies` (each of `null`, `[]`, `"x"`, `0`, `{ ok: false }`, `{ doc: 3, expect: 4 }` answered on all five URLs → no throw, `schema` is `null`, `base` is `{}`, `phase` is `clean`). `W/tests/config-faults.test.ts` reads `../../../config_faults.json` (that is `B/config_faults.json`) and the fixture: one test per case titled `fault table: <name>`; for `web: true` the set of (path, code) from `docFaults` equals the case's `faults`; for `web: false` it equals the case's `faults` minus those with code `format`.

If a detail is missing: keep the user's edits and block the send. Stops: the common ones; a `web: true` case where `docFaults` and the table disagree (fix `config-schema.ts` is outside this packet's list: stop).

### §P9 Web config confirm

Ceilings: 12 files, 1000 changed lines, 40 commands. Read: §8.1, §8.3, §8.4, §8.5, §8.6, §9.4, §P7 (`Field`, `GenericSection`), §P "Page tests".

Files: `W/lib/config-diff.ts`, `W/lib/config-sections.ts`, `W/components/config/ConfigChanges.tsx`, `W/components/views/Config.tsx` (rewritten), `W/components/config/sections/Core.tsx`, `Policy.tsx`, `Modules.tsx`, `Baseline.tsx` (four new), `W/tests/config-diff.test.ts`, `W/tests/pages/config-page.test.tsx`, `W/tests/pages/alerts-config.test.tsx`, `README.md`.

Build: §8.1, §8.5, §8.6. The four section files at this packet are generic: `Core.tsx` renders, per `CORE_GROUPS` entry, a `Panel` titled with the group title holding a `Field` per key; `Policy.tsx` renders `<GenericSection host={draft} path={["clients", "policy"]} title="Policy" />`; `Modules.tsx` renders a `GenericSection` for `["clients", "alerts"]`, `["clients", "drift"]`, `["clients", "ui"]`, each plugin entry in the document, and each other `clients` section; `Baseline.tsx` renders a `Panel` titled `Versions and defaults` holding the line `Built in a later packet.`. `Config.tsx` calls `useConfigDraft()` once, draws `<WriteNotice text={draft.notice?.text ?? null} ok={draft.notice?.ok ?? true} onClose={draft.clearNotice} />`, and while `draft.loading` shows `LoadingBlock`. The send in S2 calls `sendBoardWrite` directly; the `useBoardWrite` hook is not used. `Config.tsx` never throws: when `draft.loading` is false and `draft.schema` is `null` it renders only the page header and an `Alert` severity `warning` reading `The config schema could not be read, so editing is off.`; `W/tests/pages/malformed.test.tsx` (not in this packet's list, not edited) must stay green.

`W/tests/pages/alerts-config.test.tsx` holds seven tests of the old read-only JSON view (R17: that view is replaced, so its tests go with it). The Alerts tests in the file are untouched. For the seven, in file order, with `CFG` = this packet's page-test routes:

| Existing test title | Action |
|---|---|
| `Config fetches on mount and again only when Reload is pressed` | replace the body and retitle `Config fetches the stored config once on mount`: `serve(CFG, [])`, render, await the `Board control` tab, wait 30 ms; the fake `fetch` saw exactly one GET of `/api/board/config` (count the calls of the `vi.fn` that `serve` returns) |
| `page 8 Config: one section per top-level key, whole document in the page` | replace the body and retitle `page 8 Config: four tabs, and the stored tick in its field`: render with `CFG`; the four tab names of §8.1 exist; the element with `data-config-path='["tick_s"]'` holds an input whose value is `5` |
| `Config: no entry reads no config entry` | replace the body and retitle `Config: no entry edits from the defaults`: `"/api/board/config": { ok: true, doc: null, expect: null }`; the `Board control` tab exists and the `tick_s` wrapper shows the `default` chip |
| `Config: a loading block before the first reply, and colours the JSON tokens` | replace the body and retitle `Config: a loading block before the first reply`: `serve(CFG, [])`, render, `screen.getByLabelText("loading")` is truthy at once |
| `Config: a key opens by default only when its value is not an object, and clients shows its key count` | delete |
| `Config: a non-object document is one JSON block` | replace the body and retitle `Config: a non-object document edits from the defaults`: `doc: [1, 2]`; the `Board control` tab exists; no throw |
| `JSON strings are green and literals violet` | delete |

Remove imports the file no longer uses. README, after `**Web config draft**`, five paragraphs: `**Web config page.** The Config page edits the whole stored config. Nothing is sent while you edit. `Review changes` lists every change as before and after, with what it will release or stop; `Confirm` sends one `config_put`. If the config changed since it was read, the page reloads it and keeps your changes for another review.` then `**Web config: board control.** Described when its packet lands.`, `**Web config: policy profiles.** Described when its packet lands.`, `**Web config: modules.** Described when its packet lands.`, `**Web config: versions and defaults.** Described when its packet lands.`

State model: the S1–S6 table of §8.5.

Tests, `W/tests/pages/config-page.test.tsx` (render `Config` with the fixture behind a fake `fetch`; edit by typing into the `tick_s` field):

| Test | Input | Expected |
|---|---|---|
| `S1 previewing` | change `tick_s` to 2, click `Review changes` | one POST to the check route; dialog `Review changes` open with a row `Tick` · `5` · `2` (the live fixture's value first); no POST to `/api/board/write` |
| `S2 sending` | click `Confirm` twice | exactly one POST to `/api/board/write`, body op `config_put`, `doc.tick_s` 2, `expect` the fixture's signature |
| `S3 sent` | write reply ok | dialog closed, notice `Config saved.`, change bar gone |
| `S4 refused` | write reply `{ ok: false, error: "refused: bad value for tick_s" }` | dialog open with `Not saved: refused: bad value for tick_s`; change bar still shows `1 change` |
| `S5 stale signature` | `serve(routes, writes, { ok: false, error: "the config entry changed since it was read; nothing was written, read it again" })`; before clicking `Confirm` the test assigns `routes["/api/board/config"]` a reply whose `doc` has `budget_w` 300 and whose `expect` is `"sig-2"` | notice `The config changed since it was read. Your changes are kept. Review them again.`; the `tick_s` field still shows 2; a second review shows only the `Tick` row |
| `S6 cancelled` | open the dialog, click `Cancel` | no write POST; `1 change` still shown |
| `no write before Confirm` | load, edit two fields, discard, edit, review, cancel | zero POSTs to `/api/board/write` |
| `faults block the review` | set `tick_s` to 0.001 | bar reads `1 change · 1 fault`; `Review changes` disabled; `must be at least 0.01` under the field |
| `a daemon-only fault blocks after the check` | check reply faults `[{path: ["clients","drift","checks",0,"regex"], code: "format", message: "…"}]` | no dialog; the fault message is shown |
| `check failure sends nothing` | `routes["/api/board/config/check"] = { ok: false, error: "x" }` | notice `The check could not run. Nothing was sent.`; no dialog |
| `stored faults are shown and do not block` | fixture document with `clients.ui.theme = "dark"`, edit `tick_s` | the stored-faults banner; `Review changes` enabled |
| `skipped schema banner` | schema reply with `skipped: {"x.schema.json": "not JSON"}` | `A schema file could not be read: x.schema.json (not JSON). Its section is not checked.` |
| `four tabs` | load | tabs `Board control`, `Policy profiles`, `Modules`, `Versions and defaults`; the first selected |
| `schema unreadable turns editing off` | the schema route answers `{ ok: false }` | `The config schema could not be read, so editing is off.`; no tab; no throw |

`W/tests/config-diff.test.ts`: `changeRows lists changed, added and removed`; `showValue forms` (`undefined` → `—`, a long list cut at 80 with `…`); one test per `changeWarnings` row titled `warns: <first words of the text>` (seven), each with the smallest before and after that triggers it; `no warning for a plain number change`; `ownerTab routes every leaf path` (no path of `leafPaths` maps to `baseline`); `CORE_GROUPS holds 22 keys once each` (all core keys but `plugins` and `clients`).

If a detail is missing: do what `W/components/PreviewConfirm.tsx` does. Stops: the common ones; a need to change `useBoardWrite.ts`, `PreviewConfirm.tsx` or the write route.

### §P10 Web core settings

Ceilings: 8 files, 1200 changed lines, 50 commands. Read: §1.1, §8.2, §8.3, §8.4 (the `ConfigDraft` shape), §8.6, §8.7 "Board control", §9.4, §P7 (`Field`, `FieldHost`), §P "Page tests".

Files: `W/components/config/sections/Core.tsx` (body replaced), `W/components/config/core/ManagedKeys.tsx`, `PowerBudget.tsx`, `Trips.tsx`, `DaemonSettings.tsx` (four new), `W/lib/config-core.ts` (new), `W/tests/pages/config-core.test.tsx` (new), `README.md`.

Build: §8.7 "Board control". Each new component is `export default function X({ draft }: { draft: ConfigDraft })`; `DaemonSettings.tsx` exports both panels as one component. `config-core.ts` exports `startBound` (§8.7) and `managedRows(doc: unknown, list: unknown): { key: string; managed: boolean; target: number | null; override: number | null; now: string; range: string; budget: boolean }[]` (the table rows, sorted by key; `now` is `String(list.actuators[key].value)` or `—`; `range` is `<min>–<max> <unit>` from the same entry or `—`; `budget` is true for a key of `BUDGET_GROUP`). README: replace the `**Web config: board control.**` paragraph with `**Web config: board control.** One tab holds what boardctl drives: the managed keys with their stored targets, the power budget and its shares, the over-temperature trips, the daemon's timings, and its paths. `socket` and `write_group` can be edited; the page says they apply when the daemon next starts and shows the value still in use until then.`

State model: the SB1–SB5 table of §8.7.

Tests, `W/tests/pages/config-core.test.tsx`:

| Test | Input | Expected |
|---|---|---|
| `SB1 serving value unknown` | `startBound("socket", {}, {}, {}, { socket: "/run/boardctl/boardctl.sock" })` | chip `applies at restart`, text `The daemon does not report the value it is using.` |
| `SB2 unsaved edit` | base `{}`, doc `{ socket: "/run/b.sock" }`, serving the default | chip `applies at restart`, text `Takes effect when the daemon next starts.` |
| `SB3 saved and pending` | base and doc `{ socket: "/run/b.sock" }`, serving the default | chip `pending restart`, text `Saved: /run/b.sock. In use until the daemon restarts: /run/boardctl/boardctl.sock. Every client must then use the new path.`; for `write_group` the same without the last sentence |
| `SB4 saved equals serving` | base, doc and serving all the default | chip `null`, text `null` |
| `SB5 restarted and equal again` | the SB3 inputs with serving `/run/b.sock` | chip `null`, text `null` |
| `managed switch edits only manage` | render with the live fixture; switch `ec/pwm1` off | `draft.doc.manage` lacks it; `targets` unchanged |
| `budget keys switch together` | switch `cpu-power/pl2_w` off | all four `BUDGET_GROUP` keys leave `manage` |
| `target outside the reported range is not a fault` | set a target above the row's range | the neutral caption; no fault |
| `budget inactive notice` | default fixture | `The power budget is not active: its four keys are not managed.` |
| `shares sum line` | `split_w` set to 200 and 80, `pl2_max_w` 170, `budget_w` 400 | `Blackwell 200 W + Ada 80 W + PL2 up to 170 W = 450 W of the 400 W budget.` |
| `trip add and remove` | add a trip for `ec/temp_cpu` at 95, then remove it | `trips` gains then loses the key |
| `every core key has a control` | render with the live fixture | each key of `CORE_GROUPS` is covered (§9.4): a wrapper whose `data-config-path` is exactly `[key]` exists |

If a detail is missing: render the field with `Field`. Stops: the common ones.

### §P11 Web policy profiles

Ceilings: 7 files, 1300 changed lines, 50 commands. Read: §2.5, §8.2, §8.3, §8.4 (the `ConfigDraft` shape), §8.7 "Policy profiles", §9.4, §P7 (`Field`, `FieldHost`), §P "Page tests".

Files: `W/components/config/sections/Policy.tsx` (body replaced), `W/components/config/policy/ProfileBar.tsx`, `ProfileCurves.tsx` (new), `W/lib/config-policy.ts` (new), `W/tests/config-policy.test.ts`, `W/tests/pages/config-policy.test.tsx` (new), `README.md`.

Build: §8.7 "Policy profiles". `CurveEditor.tsx`, `lib/curve.ts` and `lib/curve-config.ts` are read, never edited; `boundsOf` comes from `lib/pages-model.ts` and `newCurve` from `lib/curve-config.ts`, as they are. README: replace the `**Web config: policy profiles.**` paragraph with `**Web config: policy profiles.** One tab manages the policy: its loop timings, which profile is active, and every profile's curves. Profiles can be added, copied, renamed and deleted; the active one cannot be deleted. A curve is drawn with the same editor as the dashboards and can be set for any profile, not only the active one.`

State model: the PP1–PP7 table of §8.7.

Tests, `W/tests/config-policy.test.ts`: seven tests titled `PP1 switchProfile` … `PP7 removeCurve`, each asserting the allowed result and every error text of its row, on `{ profile: "a", profiles: { a: { "ec/pwm1": C }, b: {} } }`; plus `rename keeps key order and follows the active profile`; `copy is deep` (changing the copy's points leaves the source); `no function mutates its input`. `W/tests/pages/config-policy.test.tsx`: `not configured shows the set-up button` (default fixture minus `clients.policy` → the line and button; click sets the schema default); `active profile select edits profile`; `editing select does not edit the config` (no edit recorded); `delete is refused for the active profile` (the error text shown; no edit); `new profile` (dialog, name `night` → `profiles.night` is `{}`); `add a curve` (choose `ec/pwm4` → the profile gains it with `newCurve` output); `remove curve`; `curve on an unmanaged key shows the caption`; `curve fields carry their path` (`data-config-path` of `["clients","policy","profiles","balanced","ec/pwm1","input"]` exists); `every policy path has a control` (live fixture; `["clients","policy","period_s"]`, `dwell_s`, `profile` and `profiles` are each covered, §9.4).

If a detail is missing: do what `W/components/CurveDialog.tsx` does for the same field. Stops: the common ones; a need to change `CurveEditor.tsx`.

### §P12 Web module settings

Ceilings: 7 files, 1200 changed lines, 50 commands. Read: §1.2, §4.1 (the situation table), §8.2, §8.3, §8.4 (the `ConfigDraft` shape), §8.6, §8.7 "Modules", §9.2, §9.4, §P7 (`Field`, `FieldHost`), §P "Page tests".

Files: `W/components/config/sections/Modules.tsx` (body replaced), `W/components/config/modules/AlertsForm.tsx`, `DriftChecks.tsx`, `DisplayForm.tsx`, `PluginSettings.tsx` (new), `W/tests/pages/config-modules.test.tsx` (new), `README.md`.

Build: §8.7 "Modules". The "Other sections" panel lives in `Modules.tsx`. README: replace the `**Web config: modules.**` paragraph with `**Web config: modules.** One tab holds the settings of everything beside the core: alerts, firmware drift checks, the display settings of both UIs, and each plugin's switch and own settings. A section with no schema file is edited as JSON. The Signal bearer and the EcoFlow login stay in the vault and are never shown.`

State model: the "Situation" table of §4.1, as the web column reads.

Tests, `W/tests/pages/config-modules.test.tsx`: `alerts absent shows set up` (click → section is the three empty ids; three `must not be empty`/`does not have the form` faults block); `alerts remove` (section removed); `alerts bearer caption shown`; `drift add and remove a check` (new check has the five fields); `drift absent shows set up`; `display edits hide_fans and fan_rpm`; `terminal dashboard group lists thirteen settings` (thirteen `data-config-path` wrappers under `["clients","ui","tui_…"]`); `plugin switch edits enabled` (`["plugins","ec","enabled"]`); `plugin with a schema shows its fields` (`lanes` → the `lanes` map control); `plugin extra keys go to Other fields`; `unknown client section gets a JSON box` (document with `clients.mystery` → box titled `mystery` and the no-schema line); `no Other sections panel when none`; `every module path has a control` (live fixture; each path of `leafPaths` whose `ownerTab` is `modules` is covered, §9.4).

If a detail is missing: render the field with `Field`. Stops: the common ones; any control that would show or accept a vault secret.

### §P13 Web versions and baseline

Ceilings: 8 files, 1200 changed lines, 50 commands. Read: §5.3, §6 (the header shape), §8.3, §8.4 (the `ConfigDraft` shape), §8.5 (`changeRows`), §8.6, §8.7 "Versions and defaults", §9.4, §P7 (`Field`, `FieldHost`), §P "Page tests".

Files: `W/components/config/sections/Baseline.tsx` (body replaced), `W/components/config/baseline/VersionList.tsx`, `CompareView.tsx`, `ImportExport.tsx` (new), `W/lib/config-baseline.ts` (new), `W/tests/pages/config-baseline.test.tsx`, `W/tests/config-walk.test.tsx` (new; `.tsx` because it renders the tabs), `W/vitest.config.mts` (`testTimeout: 15000`, added at build: a whole-tab page test passed 5 s on a loaded host), `README.md`.

Build: §8.7 "Versions and defaults". README: replace the `**Web config: versions and defaults.**` paragraph with `**Web config: versions and defaults.** One tab lists the past configs the daemon kept, compares any of them with the stored config, and restores one. It resets a section, a group or the whole config to the system default, and exports or imports the config as a JSON file. Restore, reset and import only load your changes; nothing is stored until `Confirm`.`

State model: none of its own — every action is a `draft.replace` or `draft.reset`, governed by the D and S tables.

Tests, `W/tests/pages/config-baseline.test.tsx`: `empty list` (`versions: []` → `No past config is stored yet.`); `version rows` (two headers → time as `YYYY-MM-DD HH:mm:ss ET`, source, `outside the daemon` chip on the marked one, `<bytes> B`); `unreadable row has no buttons`; `versions error banner` (`error: "config version not saved: No space left on device"` → `Past configs are not being saved: …`); `compare shows the difference` (version doc with `tick_s` 1 against base 5 → row `Tick` · `1` · `5`); `restore loads the draft and sends nothing` (edits equal `diffEdits(base, version.doc)`; the notice; zero write POSTs); `reset one group` (`Daemon` → the five keys reset); `reset everything` (`draft.doc` deep-equals the default document; zero write POSTs); `export names and sorts` (`exportName(new Date("2026-12-15T05:30:00Z"))` → `boardctl-config-20261215-0030.json`; `sortKeys` orders keys at every depth); `import refuses a non-object` (`[1]` and `{` → the notice, no edit); `import loads the draft`. `W/tests/config-walk.test.tsx`: `no key lacks a control`: render `Core`, `Policy` and `Modules` with the live fixture; for every path of `leafPaths(schema)`, `ownerTab(path)` is not `baseline` and that tab's render covers the path (§9.4); and `a new core key with no group fails the walk` (a schema copy with an extra core field `zz` → the walk reports `zz`).

If a detail is missing: load into the draft, never send. Stops: the common ones; the walk test failing on a key (the owning page packet fixes it, not this one).

### §P14 Terminal UI config driven

Ceilings: 3 files, 900 changed lines, 40 commands. Read: §9.1, §9.2 (the defaults), §9.3.

Files: `B/tui.py`, `B/test_tui.py`, `README.md`.

Build: §9.3 exactly. `display(status)` and `start_period(arg, status)` are the only new public functions; neither raises. README: replace the `**Terminal display settings.**` paragraph with `**Terminal display settings** (`clients.ui`, `tui_*`). The terminal dashboard takes its sensor, power, fan and GPU rows, its colour bands and its starting refresh time from thirteen `tui_*` settings, edited on the web Config page. A setting that is absent or malformed falls back to the built-in table, so a bad value never blanks a pane. The terminal dashboard has no config editor.`

State model: none — a pure read of status on every frame.

Tests, `B/test_tui.py`, new class `DisplayConfigTests` (build models with the file's `fixture()` and render with `tui.render(dict(model, ui=state), 160, 50)` and at 100 by 30 for the compact screen, as the existing tests do; put settings in the model's `status["clients"]["ui"]`):

| Test | Input | Expected |
|---|---|---|
| `test_display_defaults_equal_the_constants` | `tui.display({})` | each entry equals its constant (§9.1) |
| `test_tui_thermals` | one sensor `{"label": "ZZ temp", "reading": <a reading in the fixture>}` | `ZZ temp` is drawn; `CPU pkg` is not |
| `test_tui_sensors` | one extra sensor labelled `ZZ extra` | drawn on the 160-wide screen |
| `test_tui_power` | one row labelled `ZZ power` | drawn; `Blackwell` power row gone |
| `test_tui_fans` | one row labelled `ZZ fan` over `ec/pwm1` | drawn; the pane has one fan row |
| `test_tui_gpus` | one card labelled `ZZ card` with the Blackwell readings | drawn; `Ada` card row gone |
| `test_tui_b70` | `{"label": "ZZ b70"}` | the B70 line reads `ZZ b70`; its other readings unchanged |
| `test_tui_board_draw` | `["cpu/rapl.package-0.power_w"]` | the board draw value equals that one reading |
| `test_tui_readings` | `{"cpu_temp": <another reading in the fixture>}` | the CPU temperature shown is that reading's value |
| `test_tui_temp_bands` | `tui_temp_warn_c` 10, `tui_temp_hot_c` 20 | a 15 °C cell takes the warn role and a 25 °C cell the hot role (assert on roles as the existing colour tests do) |
| `test_tui_bar_bands` | `tui_bar_warn` 0.1, `tui_bar_hot` 0.2 | a bar at 0.15 takes the warn role, at 0.25 the hot role |
| `test_tui_period` | `st = {"clients": {"ui": {"tui_period_s": 2.0}}}` | `tui.start_period(None, st) == 2.0`; `tui.start_period(0.5, st) == 0.5`; `tui.start_period(None, {}) == 1.0`; `tui.start_period(None, {"clients": {"ui": {"tui_period_s": 0}}}) == 1.0` |
| `test_fan_rpm_max` | `fan_rpm: {"ec/pwm1": {"max": 5000}}` | that fan's speed cell reads `<rpm>/5000` |
| `test_hide_fans_still_hides` | `hide_fans: ["ec/pwm4"]` | the PCIE row is gone |
| `test_malformed_setting_falls_back` | each of `tui_thermals: "x"`, `[{"label": 1}]`, `tui_period_s: 0`, `tui_fans: [{"label": "a", "duty": "ec/pwm1", "unit": "volts", "idle": "bios"}]`, `tui_b70: []` | the render equals the render with no settings; no exception |
| `test_wide_render_with_settings` | every setting set to its §9.2 default explicitly, 160 by 50 | the lines equal the render with no settings |
| `test_config_put_modes_unchanged` | scan `tui.py` for `"config_put"` senders as the existing mode tests do | the same modes as at `7225a70`: the curve form and take control |

If a detail is missing: fall back to the constant. Stops: the common ones; a setting that needs a key §9.2 does not hold; more than 900 changed lines (split: land `display()` and the row tables first, the colour bands and period second, and say so in the receipt).

## §Z What the main agent does between packets

1. Before P4: write `B/config_live_like.json` from a fresh read-only `boardctl config show` on the Ultra, replacing only `clients.alerts.account_id`, `group_id`, `session` with the fake ids of §5.4. Read-only; no live value changes. It lands in P4's commit.
2. Before P7: write `W/tests/fixtures/config-fixture.json` by building a store-mode `Core` in a temp root the way `B/test_core.py` does, with `plugins_dir` set to the repo's `B/plugins`, and dumping `{"schema": core.config_schema(), "defaults": core.config_defaults()["doc"], "live": <B/config_live_like.json>}` with `json.dumps(..., indent=1, sort_keys=True)`. It lands in P7's commit. If P3 or P4 change later, regenerate it in the packet that changes them.
3. After every packet: the full suite (§0), the one-hunk mutations, the receipt.
4. Ceilings this spec relies on, to be logged in the tracker as `Ceiling amended:` lines: Section schemas as data 12 → 15 files and 900 → 1400 lines; Config check and defaults ops 7 → 9 files; Web config controls 6 → 7 files and 700 → 1000 lines; Web config confirm 5 → 12 files and 600 → 1000 lines.

## §Y Findings outside this effort (reported, not fixed)

- The live drift check `boardctl-commit` expects commit `0c9e1a4`, while the Ultra runs `7225a70` (read 2026-12-15 00:33 EST). Its owner decides; this spec changes no live value.
- The web dashboards keep their own row tables and colour bands in code (R12). Making them config driven is not in this tracker.
- The Docker image builds from `W/` only, so `B/config_faults.json` and the schema files are not in it; only tests read them from the web side.
