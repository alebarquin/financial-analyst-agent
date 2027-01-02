"use client";

import {
  Activity,
  ChevronDown,
  LayoutGrid,
  Lock,
  LogOut,
  Network,
  Plus,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { REPO_URL } from "@/lib/config";
import { useAuth } from "./AuthProvider";
import { BrandMark, GitHubIcon } from "./BrandMark";
import { Popover } from "./primitives";
import { useUi } from "./UiProvider";

const NAV = [
  { href: "/", label: "Watchlist", icon: LayoutGrid },
  { href: "/status", label: "System", icon: Activity },
  { href: "/incidents", label: "Incidents", icon: ShieldAlert },
  { href: "/about", label: "Architecture", icon: Network },
];

/** Only shown to members of the Cognito "admin" group. */
const ADMIN_NAV = { href: "/admin", label: "Admin", icon: SlidersHorizontal };

export function SiteHeader() {
  const pathname = usePathname();
  const { openAddCompany } = useUi();
  const { isAdmin } = useAuth();
  const nav = isAdmin ? [...NAV, ADMIN_NAV] : NAV;

  return (
    <header className="site-header">
      <div className="container">
        <Link href="/" className="brand" aria-label="EDGAR Pulse home">
          <BrandMark />
          <span className="brand-word">
            EDGAR <span>Pulse</span>
          </span>
        </Link>

        <nav className="nav" aria-label="Main">
          {nav.map(({ href, label, icon: Icon }) => {
            const active = href === "/" ? pathname === "/" || pathname.startsWith("/company") : pathname.startsWith(href);
            return (
              <Link key={href} href={href} className="nav-link" aria-current={active ? "page" : undefined} title={label}>
                <Icon size={16} />
                <span>{label}</span>
              </Link>
            );
          })}
        </nav>

        <div className="header-actions">
          <button type="button" className="btn btn-primary btn-sm" onClick={openAddCompany} aria-label="Add company">
            <Plus size={15} />
            <span className="hide-sm">Add Company</span>
          </button>
          <a
            href={REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="btn btn-ghost btn-icon"
            aria-label="Source on GitHub"
            title="Source on GitHub"
          >
            <GitHubIcon />
          </a>
          <AuthButton />
        </div>
      </div>
    </header>
  );
}

function AuthButton() {
  const { ready, isAuthenticated, email, openSignIn, signOut } = useAuth();
  if (!ready) return <span className="btn btn-sm" aria-hidden="true" style={{ width: 84, opacity: 0.4 }} />;

  if (!isAuthenticated) {
    return (
      <button type="button" className="btn btn-sm" onClick={openSignIn}>
        <Lock size={14} />
        <span>Admin</span>
      </button>
    );
  }
  return (
    <Popover
      label="Account"
      align="end"
      width={260}
      triggerClassName="btn btn-sm btn-auth-on account-trigger"
      trigger={
        <>
          <ShieldCheck size={15} />
          <span className="auth-email hide-sm">{email}</span>
          <ChevronDown size={13} className="account-chevron" />
        </>
      }
    >
      {(close) => (
        <>
          <div className="account-who">
            <span className="muted" style={{ fontSize: "0.72rem" }}>
              Signed in as
            </span>
            <span className="account-email" title={email ?? undefined}>
              {email}
            </span>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            style={{ width: "100%" }}
            onClick={() => {
              close();
              void signOut();
            }}
          >
            <LogOut size={14} /> Sign out
          </button>
        </>
      )}
    </Popover>
  );
}
