"use client";

import { Check, Circle, KeyRound, LoaderCircle, Lock, ShieldCheck, TriangleAlert } from "lucide-react";
import { useState } from "react";
import type { PendingChallenge, SignInResult } from "@/lib/auth";
import { useAuth } from "./AuthProvider";

/** Mirrors the Cognito password policy (12+ chars, mixed case, a number and a symbol). */
const PASSWORD_RULES: { label: string; test: (pw: string) => boolean }[] = [
  { label: "12+ chars", test: (pw) => pw.length >= 12 },
  { label: "Uppercase", test: (pw) => /[A-Z]/.test(pw) },
  { label: "Lowercase", test: (pw) => /[a-z]/.test(pw) },
  { label: "Number", test: (pw) => /[0-9]/.test(pw) },
  { label: "Symbol", test: (pw) => /[^A-Za-z0-9\s]/.test(pw) },
];

interface SignInFormProps {
  onSuccess?: () => void;
  /** Smaller copy for the inline prompt inside other dialogs. */
  compact?: boolean;
}

/** Credentials -> (new password | TOTP code) -> signed in. */
export function SignInForm({ onSuccess, compact = false }: SignInFormProps) {
  const { configured, signIn, completeNewPassword, completeMfa } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [code, setCode] = useState("");
  const [challenge, setChallenge] = useState<PendingChallenge | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!configured) {
    return (
      <div className="notice notice-warn">
        <TriangleAlert size={16} />
        <span>Admin sign-in isn&apos;t configured for this deployment.</span>
      </div>
    );
  }

  const handle = async (action: () => Promise<SignInResult>) => {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      if (result.status === "signed_in") {
        setChallenge(null);
        onSuccess?.();
      } else {
        setChallenge(result.challenge);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed.");
    } finally {
      setBusy(false);
    }
  };

  const onSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (!challenge) {
      void handle(() => signIn(email, password));
    } else if (challenge.kind === "NEW_PASSWORD_REQUIRED") {
      if (newPassword !== confirm) {
        setError("Passwords don't match.");
        return;
      }
      void handle(() => completeNewPassword(challenge, newPassword));
    } else {
      void handle(() => completeMfa(challenge, code));
    }
  };

  return (
    <form onSubmit={onSubmit} className="modal-body" style={{ padding: 0 }}>
      {!challenge && (
        <>
          {!compact && (
            <p className="muted" style={{ margin: 0, fontSize: "0.88rem" }}>
              Sign in with an admin account to manage the watchlist and AI controls.
            </p>
          )}
          <div className="field">
            <label htmlFor="auth-email">Email</label>
            <input
              id="auth-email"
              className="input"
              type="email"
              autoComplete="username"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              data-autofocus
            />
          </div>
          <div className="field">
            <label htmlFor="auth-password">Password</label>
            <input
              id="auth-password"
              className="input"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
        </>
      )}

      {challenge?.kind === "NEW_PASSWORD_REQUIRED" && (
        <>
          <div className="notice notice-info">
            <KeyRound size={16} />
            <span>First sign-in. Choose a new password that meets every requirement below.</span>
          </div>
          <div className="field">
            <label htmlFor="auth-new">New password</label>
            <input
              id="auth-new"
              className="input"
              type="password"
              autoComplete="new-password"
              minLength={12}
              required
              autoFocus
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              aria-describedby="auth-rules"
            />
            <ul id="auth-rules" className="check-chips" aria-label="Password requirements">
              {PASSWORD_RULES.map((rule) => {
                const met = rule.test(newPassword);
                return (
                  <li key={rule.label} className={`check-chip${met ? " met" : ""}`}>
                    {met ? <Check size={12} aria-hidden="true" /> : <Circle size={10} aria-hidden="true" />}
                    {rule.label}
                    <span className="sr-only">{met ? " (met)" : " (not met)"}</span>
                  </li>
                );
              })}
            </ul>
          </div>
          <div className="field">
            <label htmlFor="auth-confirm">Confirm password</label>
            <input
              id="auth-confirm"
              className="input"
              type="password"
              autoComplete="new-password"
              minLength={12}
              required
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
            />
          </div>
        </>
      )}

      {challenge?.kind === "SOFTWARE_TOKEN_MFA" && (
        <>
          <div className="notice notice-info">
            <ShieldCheck size={16} />
            <span>Enter the 6-digit code from your authenticator app.</span>
          </div>
          <div className="field">
            <label htmlFor="auth-code">Authentication code</label>
            <input
              id="auth-code"
              className="input mono"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]{6}"
              maxLength={6}
              required
              autoFocus
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, ""))}
            />
          </div>
        </>
      )}

      {error && (
        <div className="notice notice-danger" role="alert">
          <TriangleAlert size={16} />
          <span>{error}</span>
        </div>
      )}

      <div className="row">
        {challenge && (
          <button
            type="button"
            className="btn btn-ghost"
            onClick={() => {
              setChallenge(null);
              setError(null);
            }}
          >
            Back
          </button>
        )}
        <span className="spacer" />
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? <LoaderCircle size={16} className="spin" /> : <Lock size={15} />}
          {challenge?.kind === "NEW_PASSWORD_REQUIRED"
            ? "Set password"
            : challenge?.kind === "SOFTWARE_TOKEN_MFA"
              ? "Verify"
              : "Sign in"}
        </button>
      </div>
    </form>
  );
}
