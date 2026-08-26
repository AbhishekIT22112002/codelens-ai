/**
 * `hooks/useJobPolling` — the stopping rule.
 *
 * This hook is the only thing in the frontend that repeats a request on a timer, so the bug it
 * must not have is the one nobody notices in review: a job that finished half an hour ago
 * still being re-read every two seconds by a tab left open. These tests pin that down from
 * both transports:
 *
 * - the **polling** fallback stops the tick the moment `status` is terminal;
 * - the **stream** never polls at all while it is healthy, and closes itself on the terminal
 *   frame;
 * - a job that was *already* finished when the hook mounted opens nothing and settles nothing.
 *
 * ## What is faked, and what is real
 *
 * `GET /jobs/{id}` is mocked at the API module (`@/api/analysis`), and `EventSource` is
 * replaced with {@link FakeEventSource}. Everything between — `subscribeToJob`'s SSE framing,
 * the transport switch, the invalidation fan-out, the give-up clock — is the real code. Timers
 * are Vitest's fake ones, so a 15-minute poll timeout costs no wall time and every assertion
 * about "and then nothing happened" is exact rather than a race.
 */

import { act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POLL_INTERVAL_MS, POLL_TIMEOUT_MS } from "@/lib/constants";
import type { Job, JobStatus } from "@/types";

/* -------------------------------------------------------------------------- */
/* Module mocks                                                               */
/* -------------------------------------------------------------------------- */

// `@/api/analysis` rather than the `@/api` barrel: the barrel re-exports this module as the
// `analysis` namespace, so mocking the leaf keeps the real `subscribeToJob` (and therefore the
// real SSE parsing) in play while `GET /jobs/{id}` is under the test's control.
vi.mock("@/api/analysis", () => ({
  analyzeRepository: vi.fn(),
  latestAnalysis: vi.fn(),
  jobs: vi.fn(),
  job: vi.fn(),
  retryJob: vi.fn(),
}));

// Imported after the mock factory is registered; `vi.mock` is hoisted, so this is the mock.
const { job: jobRequest } = await import("@/api/analysis");
const { useJobPolling } = await import("@/hooks/useJobPolling");
const { makeJob, FIXTURE_IDS, fixtureTime } = await import("@/test/mocks");
const { renderHookWithProviders } = await import("@/test/utils");

const JOB_ID = FIXTURE_IDS.job;

/* -------------------------------------------------------------------------- */
/* A controllable EventSource                                                 */
/* -------------------------------------------------------------------------- */

/**
 * The smallest `EventSource` the client actually uses: named listeners, `readyState`, `close`.
 *
 * jsdom ships no `EventSource` at all, so without this `subscribeToJob` reports
 * `code: "unsupported"` and every test would silently exercise only the polling path.
 */
class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;

  /** Every instance constructed since {@link FakeEventSource.reset}. */
  static instances: FakeEventSource[] = [];

  static reset(): void {
    FakeEventSource.instances = [];
  }

  /** The most recent instance, or `undefined` when nothing subscribed. */
  static get current(): FakeEventSource | undefined {
    return FakeEventSource.instances.at(-1);
  }

  readonly url: string;
  readyState: number = FakeEventSource.OPEN;
  closeCount = 0;

  private readonly listeners = new Map<string, Set<(event: Event) => void>>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: Event) => void): void {
    const existing = this.listeners.get(type);
    if (existing === undefined) {
      this.listeners.set(type, new Set([listener]));
      return;
    }
    existing.add(listener);
  }

  removeEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  close(): void {
    this.closeCount += 1;
    this.readyState = FakeEventSource.CLOSED;
  }

  /** Deliver a named SSE frame carrying a JSON payload. */
  emit(type: string, payload: unknown): void {
    this.dispatch(new MessageEvent(type, { data: JSON.stringify(payload) }));
  }

  /** Deliver a transport-level event with no payload — a dropped connection. */
  emitBare(type: string): void {
    this.dispatch(new Event(type));
  }

  private dispatch(event: Event): void {
    for (const listener of [...(this.listeners.get(event.type) ?? [])]) {
      listener(event);
    }
  }
}

/* -------------------------------------------------------------------------- */
/* Harness                                                                    */
/* -------------------------------------------------------------------------- */

const request = vi.mocked(jobRequest);

/** The row `GET /jobs/{id}` currently answers with. Reassign to move the job forward. */
let currentJob: Job = makeJob();

function serveJob(status: JobStatus, extra: Partial<Job> = {}): void {
  currentJob = makeJob({
    status,
    ...(status === "completed"
      ? { progress: 100, completed_at: fixtureTime(0), duration_ms: 41_800 }
      : {}),
    ...extra,
  });
}

/**
 * Advance `ms` of virtual time and let every consequence land, inside `act`.
 *
 * The trailing hops are load-bearing, and they are 1ms rather than 0 on purpose. TanStack
 * Query batches its cache notifications through `notifyManager`, which schedules them with
 * `setTimeout(fn, 0)`; a zero-delay timer created at the *boundary instant* of an
 * `advanceTimersByTimeAsync` call is held over by the fake clock instead of running inside it.
 * So a poll tick that lands exactly on the boundary would fetch, resolve, and still not have
 * reached React by the time the next line asserts. Three 1ms hops cover the
 * resolve → cache write → notify → render chain; the 3ms of drift is irrelevant against a
 * 2s poll interval.
 */
async function advance(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
    for (let hop = 0; hop < 3; hop += 1) {
      await vi.advanceTimersByTimeAsync(1);
    }
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  FakeEventSource.reset();
  Object.defineProperty(globalThis, "EventSource", {
    writable: true,
    configurable: true,
    value: FakeEventSource,
  });
  serveJob("parsing", { progress: 30 });
  request.mockImplementation(() => Promise.resolve(currentJob));
});

afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(globalThis, "EventSource");
});

/* -------------------------------------------------------------------------- */
/* Polling                                                                    */
/* -------------------------------------------------------------------------- */

describe("useJobPolling — the polling fallback", () => {
  it("re-reads the job on the interval, then stops the tick on a terminal status", async () => {
    const onTerminal = vi.fn();
    const { result } = renderHookWithProviders(() =>
      useJobPolling(JOB_ID, { disableStream: true, onTerminal }),
    );

    await advance();
    expect(request).toHaveBeenCalledTimes(1);
    expect(result.current.transport).toBe("polling");
    expect(result.current.status).toBe("parsing");
    expect(result.current.isTerminal).toBe(false);

    await advance(POLL_INTERVAL_MS);
    expect(request).toHaveBeenCalledTimes(2);
    expect(result.current.status).toBe("parsing");

    // The worker finishes between two ticks.
    serveJob("completed");
    await advance(POLL_INTERVAL_MS);

    expect(request).toHaveBeenCalledTimes(3);
    expect(result.current.status).toBe("completed");
    expect(result.current.isTerminal).toBe(true);
    expect(result.current.progress).toBe(100);
    expect(onTerminal).toHaveBeenCalledTimes(1);
    expect(onTerminal).toHaveBeenCalledWith("completed");

    // The whole point: ten more intervals, and not one more request.
    const callsAtTerminal = request.mock.calls.length;
    await advance(POLL_INTERVAL_MS * 10);
    expect(request).toHaveBeenCalledTimes(callsAtTerminal);
    expect(onTerminal).toHaveBeenCalledTimes(1);
  });

  it("stops on a failed job and surfaces the worker's error message", async () => {
    const onTerminal = vi.fn();
    const { result } = renderHookWithProviders(() =>
      useJobPolling(JOB_ID, { disableStream: true, onTerminal }),
    );

    await advance();
    serveJob("failed", { error: "Clone timed out after 300s." });
    await advance(POLL_INTERVAL_MS);

    expect(result.current.isTerminal).toBe(true);
    expect(result.current.error?.message).toBe("Clone timed out after 300s.");
    expect(onTerminal).toHaveBeenCalledTimes(1);
    expect(onTerminal).toHaveBeenCalledWith("failed");

    const callsAtTerminal = request.mock.calls.length;
    await advance(POLL_INTERVAL_MS * 5);
    expect(request).toHaveBeenCalledTimes(callsAtTerminal);
  });

  it("treats a cancelled job as terminal but not as an error", async () => {
    const { result } = renderHookWithProviders(() =>
      useJobPolling(JOB_ID, { disableStream: true }),
    );

    await advance();
    serveJob("cancelled");
    await advance(POLL_INTERVAL_MS);

    expect(result.current.isTerminal).toBe(true);
    expect(result.current.error).toBeNull();
  });

  it("gives up on a job that never leaves the queue, and stops polling", async () => {
    serveJob("queued", { progress: 0 });
    const { result } = renderHookWithProviders(() =>
      useJobPolling(JOB_ID, { disableStream: true }),
    );

    await advance();
    expect(result.current.hasTimedOut).toBe(false);

    await advance(POLL_TIMEOUT_MS);
    expect(result.current.hasTimedOut).toBe(true);
    expect(result.current.isTerminal).toBe(false);

    const callsAtTimeout = request.mock.calls.length;
    await advance(POLL_INTERVAL_MS * 20);
    expect(request).toHaveBeenCalledTimes(callsAtTimeout);
  });

  it("follows nothing without a job id", async () => {
    const { result } = renderHookWithProviders(() => useJobPolling(undefined));

    await advance(POLL_INTERVAL_MS * 5);
    expect(request).not.toHaveBeenCalled();
    expect(result.current.transport).toBe("idle");
    expect(result.current.stage).toBeNull();
    expect(FakeEventSource.instances).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* Streaming                                                                  */
/* -------------------------------------------------------------------------- */

describe("useJobPolling — the SSE stream", () => {
  it("opens one stream, polls nothing while it is healthy, and closes on the terminal frame", async () => {
    const onTerminal = vi.fn();
    const { result } = renderHookWithProviders(() => useJobPolling(JOB_ID, { onTerminal }));

    await advance();
    expect(result.current.transport).toBe("stream");
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(FakeEventSource.current?.url).toContain(`/jobs/${JOB_ID}/events`);
    expect(request).toHaveBeenCalledTimes(1);

    // Five intervals of a healthy stream cost exactly zero extra requests.
    await advance(POLL_INTERVAL_MS * 5);
    expect(request).toHaveBeenCalledTimes(1);

    const source = FakeEventSource.current;
    expect(source).toBeDefined();

    act(() => {
      source?.emit("progress", {
        job_id: JOB_ID,
        status: "risk_analysis",
        stage: "scoring blast radius",
        progress: 65,
      });
    });
    expect(result.current.status).toBe("risk_analysis");
    expect(result.current.progress).toBe(65);
    expect(result.current.stage?.label).toBe("Risk analysis");
    expect(result.current.stage?.detail).toBe("scoring blast radius");

    serveJob("completed");
    act(() => {
      source?.emit("completed", { job_id: JOB_ID, status: "completed", progress: 100 });
    });
    await advance();

    expect(source?.closeCount).toBeGreaterThanOrEqual(1);
    expect(result.current.isTerminal).toBe(true);
    expect(result.current.status).toBe("completed");
    expect(onTerminal).toHaveBeenCalledTimes(1);
    expect(onTerminal).toHaveBeenCalledWith("completed");

    // No stream, no polling, no further reads.
    const callsAtTerminal = request.mock.calls.length;
    await advance(POLL_INTERVAL_MS * 10);
    expect(request).toHaveBeenCalledTimes(callsAtTerminal);
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("degrades to polling when the stream drops, without reporting an error to the user", async () => {
    const { result } = renderHookWithProviders(() => useJobPolling(JOB_ID));

    await advance();
    expect(result.current.transport).toBe("stream");
    const callsBeforeDrop = request.mock.calls.length;

    const source = FakeEventSource.current;
    act(() => {
      // A transport failure: an `error` event with no payload, connection closed.
      if (source !== undefined) {
        source.readyState = FakeEventSource.CLOSED;
      }
      source?.emitBare("error");
    });

    expect(result.current.transport).toBe("polling");
    expect(result.current.streamError?.code).toBe("stream_disconnected");
    // A dead stream is never a finished job, and never an error state for the reader.
    expect(result.current.isTerminal).toBe(false);
    expect(result.current.error).toBeNull();

    await advance(POLL_INTERVAL_MS);
    expect(request.mock.calls.length).toBeGreaterThan(callsBeforeDrop);

    serveJob("completed");
    await advance(POLL_INTERVAL_MS);
    expect(result.current.isTerminal).toBe(true);

    const callsAtTerminal = request.mock.calls.length;
    await advance(POLL_INTERVAL_MS * 10);
    expect(request).toHaveBeenCalledTimes(callsAtTerminal);
  });

  it("reports a server-sent error frame as a stream failure, not a completion", async () => {
    const { result } = renderHookWithProviders(() => useJobPolling(JOB_ID));

    await advance();
    act(() => {
      FakeEventSource.current?.emit("error", {
        job_id: JOB_ID,
        code: "stream_duration_cap",
        message: "The stream reached its duration cap.",
      });
    });

    expect(result.current.streamError?.code).toBe("stream_duration_cap");
    expect(result.current.transport).toBe("polling");
    expect(result.current.isTerminal).toBe(false);
  });

  it("settles to idle for a job that was already finished, and never polls it", async () => {
    serveJob("completed");
    const onTerminal = vi.fn();
    const { result } = renderHookWithProviders(() => useJobPolling(JOB_ID, { onTerminal }));

    await advance();

    expect(result.current.isTerminal).toBe(true);
    // On a cold mount the cache is empty, so the subscription opens before anything is known
    // about the job — the fastest path to first progress for one that really is running. The
    // first read then comes back terminal and the effect's cleanup closes it again.
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(FakeEventSource.current?.closeCount).toBeGreaterThanOrEqual(1);
    expect(result.current.transport).toBe("idle");
    // Mounting a panel on last week's job must not invalidate the whole repository tree.
    expect(onTerminal).not.toHaveBeenCalled();

    await advance(POLL_INTERVAL_MS * 10);
    expect(request).toHaveBeenCalledTimes(1);
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it("closes the stream when the consumer unmounts", async () => {
    const { unmount } = renderHookWithProviders(() => useJobPolling(JOB_ID));

    await advance();
    const source = FakeEventSource.current;
    expect(source?.closeCount).toBe(0);

    unmount();
    expect(source?.closeCount).toBeGreaterThanOrEqual(1);
  });
});
