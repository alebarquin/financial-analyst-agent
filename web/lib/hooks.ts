"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { AiBudgetStatus } from "./types";

export interface AsyncState<T> {
  data: T | null;
  error: Error | null;
  loading: boolean;
  /** Re-runs the loader; `silent` keeps the current data on screen while loading. */
  reload: (silent?: boolean) => void;
}

/**
 * Runs `loader` on mount and whenever `key` changes. Aborts stale requests.
 * Pass `key = null` to skip loading.
 */
export function useAsync<T>(
  loader: (signal: AbortSignal) => Promise<T>,
  key: string | null,
): AsyncState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(key !== null);
  const [nonce, setNonce] = useState(0);
  const silentRef = useRef(false);
  const loaderRef = useRef(loader);
  loaderRef.current = loader;

  useEffect(() => {
    if (key === null) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    if (!silentRef.current) setLoading(true);
    silentRef.current = false;
    loaderRef
      .current(controller.signal)
      .then((value) => {
        if (controller.signal.aborted) return;
        setData(value);
        setError(null);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err : new Error(String(err)));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [key, nonce]);

  const reload = useCallback((silent = false) => {
    silentRef.current = silent;
    setNonce((n) => n + 1);
  }, []);

  return { data, error, loading, reload };
}

/** Current time, re-rendered every `intervalMs` (keeps "2m ago" labels fresh). */
export function useNow(intervalMs = 30_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs]);
  return now;
}

export function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(false);
  useEffect(() => {
    const query = window.matchMedia("(prefers-reduced-motion: reduce)");
    setReduced(query.matches);
    const onChange = (e: MediaQueryListEvent) => setReduced(e.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  return reduced;
}

export function useDebounced<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const id = window.setTimeout(() => setDebounced(value), delayMs);
    return () => window.clearTimeout(id);
  }, [value, delayMs]);
  return debounced;
}

/**
 * Month-to-date AI budget (GET /status ai_budget) for the "Analyze now"
 * controls; `enabled = false` (non-admins) skips the request.
 */
export function useAiBudget(enabled: boolean): AiBudgetStatus | null {
  const state = useAsync((signal) => api.status(signal), enabled ? "ai-budget" : null);
  return state.data?.ai_budget ?? null;
}
