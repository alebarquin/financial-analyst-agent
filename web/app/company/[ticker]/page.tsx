import type { Metadata } from "next";
import { CompanyDetail } from "@/components/CompanyDetail";

interface Props {
  params: Promise<{ ticker: string }>;
}

function normalize(raw: string): string {
  let decoded = raw;
  try {
    decoded = decodeURIComponent(raw);
  } catch {
    /* malformed escape: keep the raw segment */
  }
  return decoded.trim().toUpperCase();
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { ticker } = await params;
  return { title: normalize(ticker) };
}

export default async function CompanyPage({ params }: Props) {
  const { ticker } = await params;
  const normalized = normalize(ticker);
  return <CompanyDetail key={normalized} ticker={normalized} />;
}
