import { useCallback, useEffect, useRef, useState } from "react";

import { useNav } from "../context/nav";
import { useDraft } from "../context/draft";
import { useBackButton } from "../hooks/useBackButton";
import { useMainButton } from "../hooks/useMainButton";
import { api, contactUrl, FreeLimitError } from "../api/client";
import { confClass, displayMacro, type Alternative, type BBox } from "../types/api";

// Minimum scan-animation duration. The boxes only feel like AI if the sweep
// plays in full, so we hold "done" until BOTH the detect call and this floor
// resolve (Promise.all), even when the network beats the animation.
const SCAN_FLOOR_MS = 1700;

// Below this confidence the backend flags an item for review, so we pre-fetch
// USDA swap candidates for those items the moment detection finishes.
const CONFIDENCE_THRESHOLD = 0.55;

// Debounce for the "Suggest another" live typeahead.
const SEARCH_DEBOUNCE_MS = 300;

type Phase = "idle" | "scanning" | "done";

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

// First two words of the food name, for the compact box tag.
function shortName(food: string): string {
  return food.split(/\s+/).slice(0, 2).join(" ");
}

// Contain-fit letterbox placement: percentage boxes only map linearly when the
// image is object-fit:contain, so we recompute the letterbox offset against the
// measured container and the image's natural pixels. bbox is 0..100 percent of
// the original image (server already multiplied), so divide by 100 to fractions.
function placeBox(
  bbox: BBox,
  containerW: number,
  containerH: number,
  naturalW: number,
  naturalH: number,
): React.CSSProperties {
  const scale = Math.min(containerW / naturalW, containerH / naturalH);
  const dispW = naturalW * scale;
  const dispH = naturalH * scale;
  const offX = (containerW - dispW) / 2;
  const offY = (containerH - dispH) / 2;
  return {
    left: ((offX + (bbox.l / 100) * dispW) / containerW) * 100 + "%",
    top: ((offY + (bbox.t / 100) * dispH) / containerH) * 100 + "%",
    width: (((bbox.w / 100) * dispW) / containerW) * 100 + "%",
    height: (((bbox.h / 100) * dispH) / containerH) * 100 + "%",
  };
}

// The reveal screen: a 1.7s scan over the meal photo, then confidence-colored
// bounding boxes the user can tap to swap the food or suggest their own.
export default function DetectScreen() {
  const { push, pop, canGoBack } = useNav();
  const { capturePhotos, items, notes, dispatch } = useDraft();

  const [phase, setPhase] = useState<Phase>("idle");
  // The real failure string, shown verbatim (easier to debug
  // than a generic message). null means no error.
  const [error, setError] = useState<string | null>(null);
  const [limitError, setLimitError] = useState<FreeLimitError | null>(null);
  const [urls, setUrls] = useState<string[]>([]);
  const [currentPhotoIndex, setCurrentPhotoIndex] = useState(0);
  const [container, setContainer] = useState({ w: 0, h: 0 });
  const [naturals, setNaturals] = useState<Record<number, { w: number; h: number }>>({});
  const [selBox, setSelBox] = useState<number | null>(null);
  const [suggestOpen, setSuggestOpen] = useState(false);
  const [suggestText, setSuggestText] = useState("");
  const [suggestResults, setSuggestResults] = useState<Alternative[]>([]);
  const [suggestLoading, setSuggestLoading] = useState(false);
  const suggestDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [logLines, setLogLines] = useState<string[]>([]);

  const frameRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const logRef = useRef<HTMLDivElement>(null);
  const detectRan = useRef(false);
  const prefetchRan = useRef(false);
  // Holds the AbortController for any in-flight detect request so pressing
  // back (unmount) can cancel it cleanly.
  const abortRef = useRef<AbortController | null>(null);

  useBackButton(canGoBack, pop);

  // One object URL per album photo, revoked on change/unmount so previews never
  // leak. These are the same normalized blobs sent to /api/detect, so the boxes
  // line up with what the model saw.
  useEffect(() => {
    const next = capturePhotos.map((f) => URL.createObjectURL(f));
    setUrls(next);
    return () => next.forEach((u) => URL.revokeObjectURL(u));
  }, [capturePhotos]);

  // Track the rendered photo-frame size for the contain-fit math.
  useEffect(() => {
    const el = frameRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      const r = entries[0].contentRect;
      setContainer({ w: r.width, h: r.height });
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Sliding to a new photo closes the open popover. Natural dims are per-slide
  // and persist in `naturals`, so no reset needed here.
  useEffect(() => {
    setSelBox(null);
  }, [currentPhotoIndex]);

  // Keep the log feed pinned to the newest line as it streams in.
  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [logLines]);

  const runDetect = useCallback(async () => {
    // Abort any previous in-flight request (e.g. Retry while still running).
    abortRef.current?.abort();
    const ac = new AbortController();
    abortRef.current = ac;

    setError(null);
    setLimitError(null);
    setSelBox(null);
    setSuggestOpen(false);
    setSuggestText("");
    setSuggestResults([]);
    setPhase("scanning");
    setLogLines([]);
    const mb = window.Telegram?.WebApp.MainButton;
    mb?.showProgress(true);
    try {
      // The scan floor and the detect call race; both must finish before the
      // boxes pop, so a fast network still gets the full 1.7s sweep. The stream
      // feeds live pipeline log lines into the feed while it works.
      const [res] = await Promise.all([
        api.detectStream(
          capturePhotos,
          (msg) => setLogLines((prev) => [...prev, msg]),
          ac.signal,
        ),
        sleep(SCAN_FLOOR_MS),
      ]);
      // Translate snake_case wire flag to the camelCase field the reducer reads.
      const items = res.items.map((it) => ({
        ...it,
        macroOverride: it.macro_override ?? false,
      }));
      dispatch({ type: "SET_ITEMS", items, notes: res.notes, analysisKey: res.analysis_key });
      setPhase("done");
    } catch (e) {
      // AbortError means the user pressed back -- reset quietly, no error UI.
      if (e instanceof DOMException && e.name === "AbortError") {
        setPhase("idle");
        return;
      }
      if (e instanceof FreeLimitError) {
        setLimitError(e);
        setPhase("idle");
        return;
      }
      setError(e instanceof Error ? e.message : String(e));
      setPhase("idle");
    } finally {
      mb?.hideProgress();
    }
  }, [capturePhotos, dispatch]);

  // Fire detection once. The ref guards against StrictMode's double-mount so we
  // never upload twice or double-dispatch SET_ITEMS.
  useEffect(() => {
    if (detectRan.current) return;
    detectRan.current = true;
    void runDetect();
  }, [runDetect]);

  const onRetry = useCallback(() => {
    void runDetect();
  }, [runDetect]);

  // Pre-fetch swap candidates for low-confidence items once detection lands, so
  // tapping a flagged box shows alternatives instantly. allSettled keeps one
  // failed lookup from blocking the rest.
  useEffect(() => {
    if (phase !== "done" || prefetchRan.current) return;
    prefetchRan.current = true;
    const targets = items
      .map((it, i) => ({ it, i }))
      .filter(({ it }) => it.confidence < CONFIDENCE_THRESHOLD && !it.alts);
    if (targets.length === 0) return;
    void Promise.allSettled(
      targets.map(({ it, i }) =>
        api.alternatives(it.food).then((alts) =>
          dispatch({ type: "SET_ALTS", index: i, alts }),
        ),
      ),
    );
  }, [phase, items, dispatch]);

  const onSelect = useCallback(
    (index: number) => {
      setSuggestOpen(false);
      setSuggestText("");
      setSuggestResults([]);
      if (selBox === index) {
        setSelBox(null);
        return;
      }
      setSelBox(index);
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.impactOccurred) hf.impactOccurred("light");
      const it = items[index];
      // Skip the fetch if pre-fetch already filled this item's alts.
      if (it && !it.alts) {
        api.alternatives(it.food)
          .then((alts) => dispatch({ type: "SET_ALTS", index, alts }))
          .catch(() => {});
      }
    },
    [selBox, items, dispatch],
  );

  const pickAlt = useCallback(
    (index: number, a: Alternative) => {
      dispatch({
        type: "SWAP_ITEM",
        index,
        fdc_id: a.fdc_id,
        food: a.food,
        per100g: a.per100g,
        source: a.source,
      });
      setSelBox(null);
    },
    [dispatch],
  );

  const applySuggest = useCallback(() => {
    const v = suggestText.trim();
    if (!v || selBox === null) return;
    dispatch({ type: "SET_CUSTOM", index: selBox, food: v });
    setSuggestText("");
    setSuggestResults([]);
    setSuggestOpen(false);
    setSelBox(null);
  }, [suggestText, selBox, dispatch]);

  const onSuggestQuery = useCallback((q: string) => {
    setSuggestText(q);
    if (suggestDebounce.current) clearTimeout(suggestDebounce.current);
    if (q.trim().length < 2) {
      setSuggestResults([]);
      return;
    }
    suggestDebounce.current = setTimeout(async () => {
      setSuggestLoading(true);
      try {
        const results = await api.alternatives(q.trim());
        setSuggestResults(results);
      } catch {
        setSuggestResults([]);
      } finally {
        setSuggestLoading(false);
      }
    }, SEARCH_DEBOUNCE_MS);
  }, []);

  // Abort the in-flight detect request when the component unmounts (back press).
  // This kills the streaming fetch immediately so the spinner does not persist.
  useEffect(() => () => { abortRef.current?.abort(); }, []);

  // Clean up any pending debounce timer on unmount.
  useEffect(() => () => {
    if (suggestDebounce.current) clearTimeout(suggestDebounce.current);
  }, []);

  const onScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget;
    setCurrentPhotoIndex(Math.round(el.scrollLeft / el.clientWidth));
  }, []);

  const onRemove = useCallback(() => {
    if (selBox === null) return;
    const hf = window.Telegram?.WebApp.HapticFeedback;
    if (hf?.impactOccurred) hf.impactOccurred("medium");
    dispatch({ type: "REMOVE_ITEM", index: selBox });
    setSelBox(null);
  }, [selBox, dispatch]);

  const onReview = useCallback(() => push({ screen: "review" }), [push]);

  const onLogManually = useCallback(() => {
    dispatch({ type: "SET_ITEMS", items: [], notes: "" });
    push({ screen: "review" });
  }, [dispatch, push]);

  useMainButton({
    text: items.length === 1 ? "Review 1 item" : `Review ${items.length} items`,
    visible: limitError === null,
    enabled: phase === "done" && items.length > 0,
    onClick: onReview,
  });

  if (limitError !== null) {
    const href = contactUrl(limitError.ownerContact);
    return (
      <div className="detwrap">
        <div className="page">
          <div className="empty">
            <h2>Free analyses used up</h2>
            <p style={{ marginTop: 8, lineHeight: 1.5 }}>{limitError.message}</p>
          </div>
          {href && (
            <a
              className="editgoals"
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              style={{ display: "block", textAlign: "center", textDecoration: "none" }}
            >
              Message {limitError.ownerContact}
            </a>
          )}
          <button
            type="button"
            className="editgoals"
            onClick={onLogManually}
            style={{ marginTop: href ? 0 : 14 }}
          >
            Log meal by hand
          </button>
        </div>
      </div>
    );
  }

  // Per-slide readiness: boxes only show once that slide's image has loaded.
  const boxesReadyFor = (pi: number) =>
    phase === "done" && container.w > 0 && (naturals[pi]?.w ?? 0) > 0;

  const hudText =
    phase === "done"
      ? `DETECTED ${items.length} ITEM${items.length === 1 ? "" : "S"}`
      : "ANALYZING IMAGE...";

  const phaseCls =
    phase === "scanning" ? "dphoto scanning" : phase === "done" ? "dphoto done" : "dphoto";

  const sel = selBox !== null ? items[selBox] : null;

  return (
    <div className="detwrap">
      {error !== null && (
        <div className="derr">
          <span>Analysis failed: {error || "unknown error"}</span>
          <button type="button" className="suggestbtn" onClick={onRetry}>
            Retry
          </button>
        </div>
      )}

      <div className={phaseCls} ref={frameRef}>
        {/* Horizontal scroll strip, one slide per photo. Boxes live inside
            each slide so they travel with their photo during the swipe. */}
        <div className="dscroll" ref={scrollRef} onScroll={onScroll}>
          {urls.map((u, pi) => {
            const nat = naturals[pi];
            return (
              <div className="dslide" key={pi}>
                <img
                  className="dimg"
                  src={u}
                  alt=""
                  onLoad={(e) => {
                    const w = e.currentTarget.naturalWidth;
                    const h = e.currentTarget.naturalHeight;
                    setNaturals((prev) => ({ ...prev, [pi]: { w, h } }));
                  }}
                />
                {boxesReadyFor(pi) && nat &&
                  items.map((it, i) => {
                    if ((it.photo_index ?? 0) !== pi || !it.bbox) return null;
                    const tier = confClass(it.confidence);
                    const style: React.CSSProperties = {
                      ...placeBox(it.bbox, container.w, container.h, nat.w, nat.h),
                      transitionDelay: `${i * 0.08}s`,
                    };
                    const cls = `dbox b-${tier}${selBox === i ? " sel" : ""}`;
                    return (
                      <div
                        key={i}
                        className={cls}
                        style={style}
                        onClick={() => onSelect(i)}
                      >
                        <span className="corner c-tl" />
                        <span className="corner c-br" />
                        <span className="dtag">
                          <span>{shortName(it.food)}</span>
                          <i>{Math.round(it.confidence * 100)}%</i>
                        </span>
                      </div>
                    );
                  })}
              </div>
            );
          })}
        </div>
        <div className="dgrid" />
        <div className="scanline" />
        <div className="hud">
          <span className="dot" />
          {hudText}
        </div>
      </div>

      {phase === "scanning" && logLines.length > 0 && (
        <div className="dlogfeed" ref={logRef}>
          {logLines.map((line, i) => (
            <div className="dlogline" key={i}>
              {line}
            </div>
          ))}
        </div>
      )}

      {capturePhotos.length > 1 && (
        <div className="ddots">
          {capturePhotos.map((_, i) => (
            <button
              type="button"
              key={i}
              className={i === currentPhotoIndex ? "ddot on" : "ddot"}
              onClick={() =>
                scrollRef.current?.scrollTo({
                  left: i * scrollRef.current.clientWidth,
                  behavior: "smooth",
                })
              }
              aria-label={`Photo ${i + 1}`}
            />
          ))}
        </div>
      )}

      <div className="dlegend">
        <span className="lchip">
          <span className="lswatch s-hi" />
          High<span className="lpct">85%+</span>
        </span>
        <span className="lchip">
          <span className="lswatch s-mid" />
          Medium<span className="lpct">65%+</span>
        </span>
        <span className="lchip">
          <span className="lswatch s-lo" />
          Low<span className="lpct">&lt;65%</span>
        </span>
      </div>

      {phase === "done" && items.length === 0 && (
        <div className="dhint">
          No foods detected.{" "}
          <button
            type="button"
            className="altchip suggest"
            onClick={() => push({ screen: "review" })}
          >
            + Add item manually
          </button>
        </div>
      )}

      {phase === "done" && items.length > 0 && (
        <div className="dhint">
          Low confidence items are flagged in red. Tap any box to swap, correct, or
          remove the food.
        </div>
      )}

      {sel && (
        <div className="dpop">
          <div className="dpoprow">
            <div style={{ flex: 1 }}>
              <div className="dpopname">{sel.food}</div>
              <div className="dpopsub">
                {sel.portion_g}g · {displayMacro(sel.per100g.kcal, sel.portion_g)} kcal ·{" "}
                {sel.source}
              </div>
            </div>
            <div>
              <div className={`confbig conf-${confClass(sel.confidence)}`}>
                {Math.round(sel.confidence * 100)}%
              </div>
              <div className="conflab">confidence</div>
            </div>
          </div>

          <div className="dpopacts">
            <span className="alab">Not right? Swap it or suggest your own</span>
            {(sel.alts ?? []).slice(0, 5).map((a) => (
              <button
                type="button"
                key={a.fdc_id}
                className="altchip"
                onClick={() => pickAlt(selBox!, a)}
              >
                {a.food}
                <span className="ak">{a.per100g.kcal}/100g</span>
              </button>
            ))}
            <button
              type="button"
              className="altchip suggest"
              onClick={() => setSuggestOpen((o) => !o)}
            >
              ✎ Suggest another
            </button>
          </div>

          {suggestOpen && (
            <>
              <div className="suggestbox">
                <input
                  className="suggestinput"
                  placeholder="Type the correct food..."
                  value={suggestText}
                  onChange={(e) => onSuggestQuery(e.target.value)}
                />
                <button type="button" className="suggestbtn" onClick={applySuggest}>
                  Set
                </button>
              </div>
              {suggestLoading && (
                <div style={{ fontSize: 12, color: "var(--text2)" }}>Searching...</div>
              )}
              {suggestResults.length > 0 && (
                <div className="altrow" style={{ flexWrap: "wrap" }}>
                  {suggestResults.map((a) => (
                    <button
                      type="button"
                      key={a.fdc_id}
                      className="altchip"
                      onClick={() => pickAlt(selBox!, a)}
                    >
                      {a.food}
                      <span className="ak">{a.per100g.kcal}/100g</span>
                    </button>
                  ))}
                </div>
              )}
            </>
          )}

          <button type="button" className="dpopdel" onClick={onRemove}>
            🗑 Remove this item
          </button>
        </div>
      )}

      {notes && <div className="dhint">{notes}</div>}
    </div>
  );
}
