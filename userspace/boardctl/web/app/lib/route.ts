// What every API route shares: the log line for each request, and reading a JSON body.
import { changed, errorType, logger } from "./log";

const log = logger("route");

/** Wraps a route handler so each request leaves one line: the route's own name, never the url it was called with. */
export function logged<A extends unknown[]>(route: string, handler: (...args: A) => Promise<Response>) {
  return async (...args: A): Promise<Response> => {
    const began = performance.now();
    try {
      const reply = await handler(...args);
      const fresh = changed(route, String(reply.status));
      const say = !fresh || reply.status < 400 ? log.debug : reply.status < 500 ? log.info : log.warning;
      say("request", { route, status: reply.status, ms: Math.round(performance.now() - began) });
      return reply;
    } catch (error) {
      log.error("request failed", { route, error: errorType(error) });
      throw error;
    }
  };
}

/** The request's JSON body, or null when it is not JSON. */
export async function jsonBody(request: Request): Promise<unknown> {
  try {
    return await request.json();
  } catch (error) {
    log.debug("body is not JSON", { error: errorType(error) });
    return null;
  }
}
