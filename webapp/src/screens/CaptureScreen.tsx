import { useCallback, useEffect, useRef, useState } from "react";

import { useNav } from "../context/nav";
import { useDraft } from "../context/draft";
import { useBackButton } from "../hooks/useBackButton";
import { useMainButton } from "../hooks/useMainButton";
import { api, contactUrl, FreeLimitError } from "../api/client";
import { normalizeImage } from "../lib/normalizeImage";
import ScanBalance from "../components/ScanBalance";

const MAX_PHOTOS = 3;

// Minimum confidence to show "did you mean" alt chips in ReviewScreen --
// text items below this get their alts pre-fetched here, same as DetectScreen.
const CONFIDENCE_THRESHOLD = 0.55;

// Multi-shot capture: pick up to 3 angles of the same meal, each EXIF-normalized
// through canvas before it enters the draft. The normalized blob is what both the
// /api/detect upload and this preview see, so detection boxes line up later.
export default function CaptureScreen() {
  const { pop, push, canGoBack } = useNav();
  const { capturePhotos, addPhotos, removePhoto, dispatch } = useDraft();

  const inputRef = useRef<HTMLInputElement>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const [urls, setUrls] = useState<string[]>([]);
  const [normalizeError, setNormalizeError] = useState(false);
  const [limitError, setLimitError] = useState(false);

  // --- Text-only logging state ---
  const [textInput, setTextInput] = useState("");
  const [textLoading, setTextLoading] = useState(false);
  const [textError, setTextError] = useState(false);
  const [textLimitError, setTextLimitError] = useState<FreeLimitError | null>(null);

  const count = capturePhotos.length;

  useBackButton(canGoBack, pop);

  // One object URL per photo, revoked on change and unmount so previews never leak.
  useEffect(() => {
    const next = capturePhotos.map((f) => URL.createObjectURL(f));
    setUrls(next);
    return () => next.forEach((u) => URL.revokeObjectURL(u));
  }, [capturePhotos]);

  // Keep the active preview in range when the album shrinks or resets.
  useEffect(() => {
    if (activeIndex >= count && count > 0) setActiveIndex(count - 1);
  }, [count, activeIndex]);

  const pick = useCallback(() => inputRef.current?.click(), []);

  const onFiles = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = Array.from(e.target.files ?? []);
      e.target.value = ""; // allow re-selecting the same file
      if (files.length === 0) return;
      // Enforce the 3-photo cap here so overflow shows a message instead of the
      // draft context silently dropping surplus files.
      const slots = MAX_PHOTOS - count;
      if (slots <= 0) {
        setLimitError(true);
        return;
      }
      const accepted = files.slice(0, slots);
      setLimitError(files.length > slots); // true only if some were rejected
      setNormalizeError(false);
      try {
        const normalized = await Promise.all(
          accepted.map((f) => normalizeImage(f)),
        );
        addPhotos(normalized);
      } catch {
        // normalizeImage can fail if the canvas context is unavailable or the
        // image cannot be decoded. Show a brief message rather than silently stalling.
        setNormalizeError(true);
      }
    },
    [addPhotos, count],
  );

  const onAnalyze = useCallback(() => push({ screen: "detect" }), [push]);

  // Text-only flow: estimate from description, pre-fetch alts for low-confidence
  // items, then jump straight to Review (skip DetectScreen -- no photo to show).
  const onTextLog = useCallback(async () => {
    const text = textInput.trim();
    if (!text) return;
    setTextLoading(true);
    setTextError(false);
    setTextLimitError(null);
    try {
      const res = await api.detectText(text);
      const rawItems = res.items.map((it) => ({
        ...it,
        macroOverride: it.macro_override ?? false,
      }));
      dispatch({ type: "SET_ITEMS", items: rawItems, notes: res.notes, analysisKey: res.analysis_key });

      // Pre-fetch swap chips for low-confidence items so Review shows them instantly.
      const targets = rawItems
        .map((it, i) => ({ it, i }))
        .filter(({ it }) => it.confidence < CONFIDENCE_THRESHOLD);
      if (targets.length > 0) {
        void Promise.allSettled(
          targets.map(({ it, i }) =>
            api
              .alternatives(it.food)
              .then((alts) => dispatch({ type: "SET_ALTS", index: i, alts })),
          ),
        );
      }

      push({ screen: "review" });
    } catch (e) {
      if (e instanceof FreeLimitError) {
        setTextLimitError(e);
      } else {
        setTextError(true);
      }
    } finally {
      setTextLoading(false);
    }
  }, [textInput, dispatch, push]);

  const onLogManually = useCallback(() => {
    dispatch({ type: "SET_ITEMS", items: [], notes: "" });
    push({ screen: "review" });
  }, [dispatch, push]);

  useMainButton({
    text: count === 1 ? "Analyze 1 photo" : `Analyze ${count} photos`,
    visible: count >= 1,
    enabled: count >= 1,
    onClick: onAnalyze,
  });

  const capCountText =
    count > 1 ? `${count} photos · same meal` : "1 photo selected";

  return (
    <div className="capwrap">
      <ScanBalance />
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        multiple
        hidden
        onChange={onFiles}
      />

      {count === 0 ? (
        <>
          <button type="button" className="capframe capempty" onClick={pick}>
            <span className="capemoji" aria-hidden>
              ◎
            </span>
            <span className="capemptytext">Tap to snap a meal</span>
          </button>
          <div className="caphint">
            Tap the <b>camera</b> to snap a meal. UnfatMe draws boxes around each food
            and tells you how sure it is before anything gets logged.
          </div>

          {/* Text-only logging entry */}
          <div className="card" style={{ marginTop: 12 }}>
            <div className="sec" style={{ marginBottom: 8 }}>
              Or describe your meal
            </div>
            <div className="suggestbox">
              <input
                className="suggestinput"
                placeholder="e.g. pasta 500g, two eggs"
                value={textInput}
                onChange={(e) => setTextInput(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && void onTextLog()}
                disabled={textLoading}
              />
              <button
                type="button"
                className="suggestbtn"
                onClick={() => void onTextLog()}
                disabled={textLoading || !textInput.trim()}
              >
                {textLoading ? "..." : "Log"}
              </button>
            </div>
            {textLimitError && (
              <div className="goalnote" style={{ margin: "10px 0 0" }}>
                <div>{textLimitError.message}</div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 8 }}>
                  {contactUrl(textLimitError.ownerContact) && (
                    <a
                      className="altchip suggest"
                      href={contactUrl(textLimitError.ownerContact)!}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ textDecoration: "none" }}
                    >
                      Message {textLimitError.ownerContact}
                    </a>
                  )}
                  <button
                    type="button"
                    className="altchip"
                    onClick={onLogManually}
                  >
                    Log meal by hand
                  </button>
                </div>
              </div>
            )}
            {textError && (
              <div style={{ fontSize: 12, color: "var(--lo)", marginTop: 6 }}>
                Couldn't parse that. Check your connection and try again.
              </div>
            )}
          </div>
        </>
      ) : (
        <>
          <div
            className="capframe"
            onClick={count < MAX_PHOTOS ? pick : () => setLimitError(true)}
          >
            {/* Guard src: urls is updated one render after capturePhotos, so
                urls[activeIndex] can be undefined on the first render after adding. */}
            {urls[activeIndex] && (
              <img className="capimg" src={urls[activeIndex]} alt="" />
            )}
          </div>

          <div className="thumbstrip">
            {capturePhotos.map((_, i) => (
              <div
                key={i}
                className={i === activeIndex ? "cthumb sel" : "cthumb"}
                onClick={() => setActiveIndex(i)}
              >
                {urls[i] && <img src={urls[i]} alt="" />}
                <span className="pnum">{i + 1}</span>
                <button
                  type="button"
                  className="premove"
                  aria-label="Remove photo"
                  onClick={(e) => {
                    e.stopPropagation();
                    setLimitError(false);
                    removePhoto(i);
                  }}
                >
                  x
                </button>
              </div>
            ))}
            {count < MAX_PHOTOS && (
              <button type="button" className="cadd" onClick={pick}>
                <span>+</span>Add angle
              </button>
            )}
          </div>

          {limitError && (
            <div className="caphint" style={{ color: "var(--lo)" }}>
              You can add up to 3 photos per meal.
            </div>
          )}

          {normalizeError && (
            <div className="caphint" style={{ color: "var(--lo)" }}>
              Couldn't process that photo. Try a different image.
            </div>
          )}

          <div className="caphint">
            <b>{capCountText}.</b> Tap <b>+ Add angle</b> to include more shots of
            the same meal, UnfatMe sends them together and counts each food once, so
            rice in three frames isn't logged three times.
          </div>
        </>
      )}
    </div>
  );
}
