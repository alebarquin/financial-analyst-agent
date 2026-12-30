import type { Metadata, Viewport } from "next";
import { Inter, Inter_Tight, JetBrains_Mono, Outfit } from "next/font/google";
import Link from "next/link";
import { AuthProvider } from "@/components/AuthProvider";
import { SiteHeader } from "@/components/SiteHeader";
import { UiProvider } from "@/components/UiProvider";
import { REPO_URL } from "@/lib/config";
import "./globals.css";

const display = Outfit({ subsets: ["latin"], variable: "--font-display", display: "swap" });
const body = Inter({ subsets: ["latin"], variable: "--font-body", display: "swap" });
const headline = Inter_Tight({ subsets: ["latin"], variable: "--font-headline", display: "swap" });
const mono = JetBrains_Mono({ subsets: ["latin"], variable: "--font-mono", display: "swap" });

export const metadata: Metadata = {
  title: { default: "EDGAR Pulse", template: "%s · EDGAR Pulse" },
  description:
    "Serverless financial analyst: SEC EDGAR filings ingested on AWS, normalized and charted.",
};

export const viewport: Viewport = {
  themeColor: "#05060c",
  colorScheme: "dark",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={`${display.variable} ${body.variable} ${headline.variable} ${mono.variable}`}>
      <body>
        <div className="backdrop" aria-hidden="true">
          <div className="orb orb-cyan" />
          <div className="orb orb-violet" />
          <div className="orb orb-magenta" />
          <div className="backdrop-grid" />
        </div>
        <AuthProvider>
          <UiProvider>
            <SiteHeader />
            <main className="container page">{children}</main>
            <footer className="site-footer">
              <div className="container">
                <span>Data: SEC EDGAR XBRL filings. Not investment advice.</span>
                <span className="row">
                  <Link href="/about" className="link">
                    How it works
                  </Link>
                  <span>·</span>
                  <a href={REPO_URL} target="_blank" rel="noopener noreferrer" className="link">
                    Source
                  </a>
                </span>
              </div>
            </footer>
          </UiProvider>
        </AuthProvider>
      </body>
    </html>
  );
}
