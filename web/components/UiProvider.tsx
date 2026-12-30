"use client";

import { createContext, useCallback, useContext, useMemo, useState } from "react";
import { AddCompanyModal } from "./AddCompanyModal";

interface UiContextValue {
  openAddCompany: () => void;
  /** Bumped whenever the watchlist changes, so views can refetch. */
  watchlistVersion: number;
  notifyWatchlistChanged: () => void;
}

const UiContext = createContext<UiContextValue | null>(null);

export function UiProvider({ children }: { children: React.ReactNode }) {
  const [addOpen, setAddOpen] = useState(false);
  const [watchlistVersion, setVersion] = useState(0);

  const openAddCompany = useCallback(() => setAddOpen(true), []);
  const notifyWatchlistChanged = useCallback(() => setVersion((v) => v + 1), []);

  const value = useMemo(
    () => ({ openAddCompany, watchlistVersion, notifyWatchlistChanged }),
    [openAddCompany, watchlistVersion, notifyWatchlistChanged],
  );

  return (
    <UiContext.Provider value={value}>
      {children}
      {addOpen && <AddCompanyModal onClose={() => setAddOpen(false)} />}
    </UiContext.Provider>
  );
}

export function useUi(): UiContextValue {
  const ctx = useContext(UiContext);
  if (!ctx) throw new Error("useUi must be used inside <UiProvider>");
  return ctx;
}
