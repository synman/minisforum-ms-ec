// Next.js calls register() once when the server starts, and onRequestError() for an error no handler caught.
import type { Instrumentation } from "next";

export async function register(): Promise<void> {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { logger } = await import("./lib/log");
  logger("server").info("start");
}

export const onRequestError: Instrumentation.onRequestError = async (error, _request, context) => {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { errorType, logger } = await import("./lib/log");
  logger("server").error("uncaught error", { route: context.routePath, error: errorType(error) });
};
