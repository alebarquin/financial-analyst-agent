"use client";

import { useCallback, useState } from "react";
import { api, ApiRequestError } from "@/lib/api";
import { useAuth } from "./AuthProvider";
import { useUi } from "./UiProvider";

/** DELETE /companies/{ticker} with the admin's ID token. */
export function useRemoveCompany() {
  const { getIdToken, signOut, openSignIn } = useAuth();
  const { notifyWatchlistChanged } = useUi();
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const remove = useCallback(
    async (ticker: string): Promise<boolean> => {
      setError(null);
      setPending(ticker);
      try {
        const token = await getIdToken();
        if (!token) {
          openSignIn();
          return false;
        }
        await api.removeCompany(ticker, token);
        notifyWatchlistChanged();
        return true;
      } catch (err) {
        if (err instanceof ApiRequestError && err.status === 401) {
          await signOut();
          openSignIn();
          setError("Your session expired. Sign in again to remove companies.");
        } else {
          setError(err instanceof Error ? err.message : `Couldn't remove ${ticker}.`);
        }
        return false;
      } finally {
        setPending(null);
      }
    },
    [getIdToken, notifyWatchlistChanged, openSignIn, signOut],
  );

  return { remove, pending, error, clearError: () => setError(null) };
}
