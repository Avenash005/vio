import type { QueryClient } from "@tanstack/react-query";

const INVALIDATED_QUERY_PREFIXES = [
  ["orchestrator"],
  ["agents"],
  ["command"],
  ["tools"],
  ["models"],
] as const;

/** Coalesce an SSE burst into one invalidation pass while keeping updates prompt. */
export class CoalescedSseInvalidation {
  private timer: ReturnType<typeof setTimeout> | null = null;

  constructor(private readonly queryClient: QueryClient, private readonly windowMs = 50) {}

  schedule(): void {
    if (this.timer !== null) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      for (const queryKey of INVALIDATED_QUERY_PREFIXES) {
        void this.queryClient.invalidateQueries({ queryKey });
      }
    }, this.windowMs);
  }

  dispose(): void {
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
  }
}
