import type { Metadata } from "next";
import { SystemStatusView } from "@/components/SystemStatusView";

export const metadata: Metadata = { title: "System" };

export default function StatusPage() {
  return <SystemStatusView />;
}
