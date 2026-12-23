import { useEffect, useState } from "react";
import { api, type ScanBudget } from "../api/client";

export default function ScanBalance() {
  const [budget, setBudget] = useState<ScanBudget | null>(null);

  useEffect(() => {
    let requestId = 0;
    async function refresh() {
      const id = ++requestId;
      try {
        const latest = await api.usage();
        if (id === requestId) setBudget(latest);
      } catch {
        // Keep the last known count through a transient connection problem.
      }
    }
    void refresh();
    window.addEventListener("focus", refresh);
    return () => {
      requestId += 1;
      window.removeEventListener("focus", refresh);
    };
  }, []);

  if (!budget) return null;
  return (
    <p className="scan-balance" role="status">
      {budget.remaining === null
        ? "Unlimited scans"
        : <><b>{budget.remaining} of {budget.limit}</b> scans left</>}
    </p>
  );
}
