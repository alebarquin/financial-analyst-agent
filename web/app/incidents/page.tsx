import type { Metadata } from "next";
import { Suspense } from "react";
import { IncidentsView } from "@/components/IncidentsView";
import { Skeleton } from "@/components/ui";

export const metadata: Metadata = { title: "Incidents" };

export default function IncidentsPage() {
  // IncidentsView reads ?id= (useSearchParams): a Suspense boundary keeps the page static.
  return (
    <Suspense fallback={<Skeleton height={320} />}>
      <IncidentsView />
    </Suspense>
  );
}
