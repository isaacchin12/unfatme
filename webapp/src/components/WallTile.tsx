import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { WallMeal } from "../types/api";

// Short weekday (Mon, Tue ...) from a YYYY-MM-DD local_date. Parsed at local
// noon so the weekday never drifts across a timezone boundary.
function dayShort(localDate: string): string {
  const d = new Date(`${localDate}T12:00:00`);
  return d.toLocaleDateString([], { weekday: "short" });
}

interface WallTileProps {
  meal: WallMeal;
  variant: "grid" | "gallery";
  onClick: () => void;
}

// One wall photo tile. The blob fetch plus object URL revoke lives here once, so
// every layout (Grid, Gallery, By day) shares the same leak free image loader.
// Keyed by meal.id at the call site, so a layout switch reuses the instance
// instead of refetching the blob.
export default function WallTile({ meal, variant, onClick }: WallTileProps) {
  const [src, setSrc] = useState<string | null>(null);

  useEffect(() => {
    if (!meal.image_hash) return;
    let alive = true;
    let url: string | undefined;
    api.image(meal.image_hash)
      .then((u) => {
        if (alive) {
          url = u;
          setSrc(u);
        } else {
          URL.revokeObjectURL(u);
        }
      })
      .catch(() => {
        if (alive) setSrc(null);
      });
    return () => {
      alive = false;
      if (url) URL.revokeObjectURL(url);
    };
  }, [meal.image_hash]);

  const kcal = Math.round(meal.total_kcal);

  if (variant === "gallery") {
    return (
      <div className="mtile" onClick={onClick}>
        {src && <img src={src} alt="" />}
        <div className="cap">
          <b>{meal.title}</b>
          <span>
            {kcal} kcal · {dayShort(meal.local_date)}
          </span>
        </div>
      </div>
    );
  }

  return (
    <div className="wtile" onClick={onClick}>
      {src && <img src={src} alt="" />}
      <div className="wk">{kcal}</div>
    </div>
  );
}
