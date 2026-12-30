import type { Metadata } from "next";
import { ArchitectureView } from "@/components/ArchitectureView";

export const metadata: Metadata = { title: "Architecture" };

export default function AboutPage() {
  return <ArchitectureView />;
}
