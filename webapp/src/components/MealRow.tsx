import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useNav } from "../context/nav";
import type { MealSummary } from "../types/api";

// A single meal row on Today. The thumbnail is fetched as a blob through
// api.image (the X-Init-Data auth header cannot ride on a plain <img src>), the
// object URL is revoked on unmount, and a null image_hash skips the fetch and
// shows the placeholder background.
export default function MealRow({ meal }: { meal: MealSummary }) {
  const { push } = useNav();
  const [src, setSrc] = useState<string | null>(null);

  useEffect(() => {
    if (!meal.image_hash) return;
    let alive = true;
    let url: string | undefined;
    api
      .image(meal.image_hash)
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

  const time = new Date(meal.logged_at).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });

  return (
    <div className="mealrow" onClick={() => push({ screen: "meal", params: { id: meal.id } })}>
      {src ? (
        <img className="mthumb" src={src} alt="" />
      ) : (
        <div className="mthumb" />
      )}
      <div className="mmeta">
        <div className="mname">{meal.title}</div>
        <div className="mtime">
          {time} · {meal.item_count} items
        </div>
      </div>
      <div style={{ textAlign: "right" }}>
        <div className="mkcal">
          {Math.round(meal.total_kcal)}
          <small>kcal</small>
        </div>
      </div>
      <svg className="chevr" viewBox="0 0 8 14">
        <path
          d="M1 1l6 6-6 6"
          stroke="currentColor"
          strokeWidth="2"
          fill="none"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    </div>
  );
}
