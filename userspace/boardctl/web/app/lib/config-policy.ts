// Policy profile operations (spec §8.7, PP1 to PP7). Pure: each takes the clients.policy value and returns the
// whole new value or the error text the page shows. Nothing here mutates its input or sends anything.

export type PolicyResult = { value: unknown } | { error: string };

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);

/** The profiles table of a policy value, or an empty table when it has none. */
function profilesOf(policy: unknown): Obj {
  const profiles = isObj(policy) ? policy.profiles : undefined;
  return isObj(profiles) ? profiles : {};
}

function hasProfile(policy: unknown, name: string): boolean {
  return Object.prototype.hasOwnProperty.call(profilesOf(policy), name);
}

/** A deep copy of the policy value, so the caller's object is never changed. */
function copyOf(policy: unknown): Obj {
  return structuredClone(isObj(policy) ? policy : {}) as Obj;
}

/** The error for a name a new profile may not take (PP2), or null when it may. */
function freeNameError(policy: unknown, name: string): string | null {
  if (name === "") return "Name the profile.";
  if (hasProfile(policy, name)) return `A profile named ${name} already exists.`;
  return null;
}

/** PP1: make `name` the active profile. */
export function switchProfile(policy: unknown, name: string): PolicyResult {
  if (!hasProfile(policy, name)) return { error: "No such profile." };
  return { value: { ...copyOf(policy), profile: name } };
}

/** PP2: add an empty profile `name`. */
export function addProfile(policy: unknown, name: string): PolicyResult {
  const error = freeNameError(policy, name);
  if (error !== null) return { error };
  const next = copyOf(policy);
  next.profiles = { ...profilesOf(next), [name]: {} };
  return { value: next };
}

/** PP3: add a deep copy of profile `from` under the name `name`. */
export function copyProfile(policy: unknown, from: string, name: string): PolicyResult {
  const error = freeNameError(policy, name);
  if (error !== null) return { error };
  if (!hasProfile(policy, from)) return { error: "No such profile." };
  const next = copyOf(policy);
  const profiles = profilesOf(next);
  next.profiles = { ...profiles, [name]: structuredClone(profiles[from]) };
  return { value: next };
}

/** PP4: rename profile `from` to `name` in place, keeping the key order; the active name follows it. */
export function renameProfile(policy: unknown, from: string, name: string): PolicyResult {
  const error = freeNameError(policy, name);
  if (error !== null) return { error };
  if (!hasProfile(policy, from)) return { error: "No such profile." };
  const next = copyOf(policy);
  const renamed = Object.entries(profilesOf(next)).map(([key, value]) => [key === from ? name : key, value] as const);
  next.profiles = Object.fromEntries(renamed);
  if (next.profile === from) next.profile = name;
  return { value: next };
}

/** PP5: remove profile `name`. The active profile cannot be removed. */
export function deleteProfile(policy: unknown, name: string): PolicyResult {
  if (!hasProfile(policy, name)) return { error: "No such profile." };
  if (isObj(policy) && policy.profile === name) {
    return { error: "Switch to another profile before deleting the active one." };
  }
  const next = copyOf(policy);
  const profiles = { ...profilesOf(next) };
  delete profiles[name];
  next.profiles = profiles;
  return { value: next };
}

/** PP6: set the curve for `key` in profile `profileName`. */
export function setCurve(policy: unknown, profileName: string, key: string, curve: unknown): PolicyResult {
  if (!hasProfile(policy, profileName)) return { error: "No such profile." };
  const next = copyOf(policy);
  const profiles = profilesOf(next);
  profiles[profileName] = { ...(isObj(profiles[profileName]) ? profiles[profileName] : {}), [key]: structuredClone(curve) };
  return { value: next };
}

/** PP7: remove the curve for `key` from profile `profileName`. An absent key leaves the value unchanged. */
export function removeCurve(policy: unknown, profileName: string, key: string): PolicyResult {
  if (!hasProfile(policy, profileName)) return { error: "No such profile." };
  const next = copyOf(policy);
  const profiles = profilesOf(next);
  const table = { ...(isObj(profiles[profileName]) ? profiles[profileName] : {}) };
  delete table[key];
  profiles[profileName] = table;
  return { value: next };
}
