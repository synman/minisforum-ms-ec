// One copy of each piece of server state per process. Next.js may bundle a module once per route or layer, and a
// module-level value would then exist once per bundle: a cookie signed by one route would fail verify in another, and
// a challenge stored by options would be missing in verify. globalThis under a registered symbol is shared by them all.
export function processState<T>(name: string, init: () => T): T {
  const key = Symbol.for(`boardctl-web.${name}`);
  const g = globalThis as unknown as Record<symbol, T | undefined>;
  if (g[key] === undefined) g[key] = init();
  return g[key] as T;
}
