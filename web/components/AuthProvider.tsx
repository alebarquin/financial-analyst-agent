"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import * as auth from "@/lib/auth";
import type { AuthSession, PendingChallenge, SignInResult } from "@/lib/auth";
import { isAuthConfigured } from "@/lib/config";
import { AuthModal } from "./AuthModal";

interface AuthContextValue {
  /** False until sessionStorage has been read on the client. */
  ready: boolean;
  configured: boolean;
  session: AuthSession | null;
  email: string | null;
  isAuthenticated: boolean;
  /** Member of the Cognito "admin" group (UI hint; the API enforces it). */
  isAdmin: boolean;
  signIn: (email: string, password: string) => Promise<SignInResult>;
  completeNewPassword: (challenge: PendingChallenge, newPassword: string) => Promise<SignInResult>;
  completeMfa: (challenge: PendingChallenge, code: string) => Promise<SignInResult>;
  signOut: () => Promise<void>;
  getIdToken: () => Promise<string | null>;
  /** Opens the sign-in modal. */
  openSignIn: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false);
  const [session, setSession] = useState<AuthSession | null>(null);
  const [modalOpen, setModalOpen] = useState(false);

  useEffect(() => {
    const sync = () => setSession(auth.loadSession());
    sync();
    setReady(true);
    window.addEventListener(auth.SESSION_EVENT, sync);
    return () => window.removeEventListener(auth.SESSION_EVENT, sync);
  }, []);

  const getIdToken = useCallback(async () => {
    const token = await auth.getIdToken();
    setSession(auth.loadSession());
    return token;
  }, []);

  const openSignIn = useCallback(() => setModalOpen(true), []);

  const value = useMemo<AuthContextValue>(
    () => ({
      ready,
      configured: isAuthConfigured,
      session,
      email: session?.email ?? null,
      // A stored session with an expired ID token can still be refreshed.
      isAuthenticated: session !== null,
      isAdmin: session !== null && auth.groupsFromIdToken(session.idToken).includes(auth.ADMIN_GROUP),
      signIn: auth.signIn,
      completeNewPassword: auth.completeNewPassword,
      completeMfa: auth.completeMfa,
      signOut: auth.signOut,
      getIdToken,
      openSignIn,
    }),
    [ready, session, getIdToken, openSignIn],
  );

  return (
    <AuthContext.Provider value={value}>
      {children}
      {modalOpen && <AuthModal onClose={() => setModalOpen(false)} />}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
