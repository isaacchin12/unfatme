import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { useNav } from "../context/nav";
import type { WallMeal } from "../types/api";
import WallTile from "../components/WallTile";

type Layout = "grid" | "gallery" | "days";

const PAGE = 20;

// "Mon 28 Jun" style header from a YYYY-MM-DD local_date, parsed at local noon
// so the weekday does not drift across a timezone boundary.
function dayHeader(localDate: string): string {
  const d = new Date(`${localDate}T12:00:00`);
  const wd = d.toLocaleDateString([], { weekday: "short" });
  const mo = d.toLocaleDateString([], { month: "short" });
  return `${wd} ${d.getDate()} ${mo}`;
}

// Group the loaded meals by local_date, preserving the newest first order.
function groupByDay(meals: WallMeal[]): { date: string; meals: WallMeal[] }[] {
  const groups: { date: string; meals: WallMeal[] }[] = [];
  for (const m of meals) {
    const last = groups[groups.length - 1];
    if (last && last.date === m.local_date) last.meals.push(m);
    else groups.push({ date: m.local_date, meals: [m] });
  }
  return groups;
}

export default function WallScreen() {
  const { push } = useNav();
  const [meals, setMeals] = useState<WallMeal[]>([]);
  const [layout, setLayout] = useState<Layout>("grid");
  const [loading, setLoading] = useState(true);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState(false);
  const [pages, setPages] = useState(0);

  // Refs keep the IntersectionObserver callback from closing over stale state
  // and double firing the same page.
  const loadingRef = useRef(false);
  const hasMoreRef = useRef(true);
  const offsetRef = useRef(0);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);

  const loadMore = useCallback(async () => {
    if (loadingRef.current || !hasMoreRef.current) return;
    loadingRef.current = true;
    setLoading(true);
    setError(false);
    try {
      const res = await api.meals(PAGE, offsetRef.current);
      offsetRef.current += res.meals.length;
      hasMoreRef.current = res.has_more;
      setMeals((prev) => [...prev, ...res.meals]);
      setHasMore(res.has_more);
      setPages((p) => p + 1);
    } catch {
      setError(true);
    } finally {
      loadingRef.current = false;
      setLoading(false);
    }
  }, []);

  // First page on mount.
  useEffect(() => {
    loadMore();
  }, [loadMore]);

  // Observe the sentinel. Re-runs when the sentinel mounts/unmounts (hasMore
  // flips), the layout changes the DOM, or a page is appended, so a sentinel
  // still in view triggers the next page. When hasMore is false the sentinel is
  // not rendered, sentinelRef is null, and no observer is attached.
  useEffect(() => {
    const node = sentinelRef.current;
    if (!node) return;
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting) loadMore();
      },
      { root: scrollRef.current },
    );
    obs.observe(node);
    return () => obs.disconnect();
  }, [loadMore, hasMore, layout, meals.length]);

  const openMeal = useCallback((id: number) => push({ screen: "meal", params: { id } }), [push]);

  // First page loading: skeleton grid.
  let body;
  if (meals.length === 0 && loading) {
    body = (
      <div className="wgrid">
        {Array.from({ length: PAGE }).map((_, i) => (
          <div key={i} className="wtile skeleton" />
        ))}
      </div>
    );
  } else if (meals.length === 0 && error) {
    body = (
      <button
        type="button"
        aria-label="Retry"
        className="empty retry-btn"
        onClick={loadMore}
      >
        Couldn't load your meals. Tap to retry.
      </button>
    );
  } else if (meals.length === 0) {
    body = (
      <div className="empty">
        <h2>No meals yet</h2>
        <p style={{ marginTop: 6 }}>
          Tap the camera to snap your first meal. It will show up here.
        </p>
      </div>
    );
  } else if (layout === "gallery") {
    body = (
      <div className="masonry">
        {meals.map((m) => (
          <WallTile key={m.id} meal={m} variant="gallery" onClick={() => openMeal(m.id)} />
        ))}
      </div>
    );
  } else if (layout === "days") {
    body = (
      <>
        {groupByDay(meals).map((g) => {
          const dayKcal = g.meals.reduce((s, m) => s + Math.round(m.total_kcal), 0);
          return (
            <div className="daygrp" key={g.date}>
              <div className="dayhdr">
                <b>{dayHeader(g.date)}</b>
                <span>{dayKcal} kcal</span>
              </div>
              <div className="wgrid">
                {g.meals.map((m) => (
                  <WallTile key={m.id} meal={m} variant="grid" onClick={() => openMeal(m.id)} />
                ))}
              </div>
            </div>
          );
        })}
      </>
    );
  } else {
    body = (
      <div className="wgrid">
        {meals.map((m) => (
          <WallTile key={m.id} meal={m} variant="grid" onClick={() => openMeal(m.id)} />
        ))}
      </div>
    );
  }

  return (
    <div
      ref={scrollRef}
      style={{ flex: 1, overflowY: "auto", paddingBottom: "40px" }}
    >
      <div className="seg">
        <button
          className={layout === "grid" ? "segbtn on" : "segbtn"}
          onClick={() => setLayout("grid")}
        >
          Grid
        </button>
        <button
          className={layout === "gallery" ? "segbtn on" : "segbtn"}
          onClick={() => setLayout("gallery")}
        >
          Gallery
        </button>
        <button
          className={layout === "days" ? "segbtn on" : "segbtn"}
          onClick={() => setLayout("days")}
        >
          By day
        </button>
      </div>

      {body}

      {/* Pagination sentinel: only in the DOM while more pages remain, so the
          observer disconnects cleanly at the end of the list. */}
      {meals.length > 0 && hasMore && !error && (
        <div className="wallsentinel" ref={sentinelRef} />
      )}
      {meals.length > 0 && error && (
        <div className="wallend" onClick={loadMore} style={{ cursor: "pointer" }}>
          Couldn't load your meals. Tap to retry.
        </div>
      )}
      {meals.length > 0 && !hasMore && pages > 1 && (
        <div className="wallend">No more meals</div>
      )}
    </div>
  );
}
