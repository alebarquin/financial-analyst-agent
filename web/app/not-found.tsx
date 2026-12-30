import { Compass } from "lucide-react";
import Link from "next/link";

export default function NotFound() {
  return (
    <div className="card state-box">
      <Compass size={28} />
      <h2>Page not found</h2>
      <Link href="/" className="btn btn-primary">
        Back to watchlist
      </Link>
    </div>
  );
}
