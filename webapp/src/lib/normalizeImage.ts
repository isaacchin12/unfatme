/**
 * Canvas EXIF-normalize + downscale. One blob feeds BOTH the /api/detect upload
 * and the on-screen preview, so the model and the user see identical pixels and
 * bounding boxes align.
 *
 * Orientation is baked by decoding with `imageOrientation: "from-image"`, which
 * applies the EXIF orientation once. We never rotate the canvas manually, modern
 * WebViews already auto-orient and a manual rotate would double-rotate.
 */
export async function normalizeImage(
  file: File,
  maxEdge = 1280,
  quality = 0.85,
): Promise<File> {
  const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
  const scale = Math.min(1, maxEdge / Math.max(bmp.width, bmp.height));
  const w = Math.round(bmp.width * scale);
  const h = Math.round(bmp.height * scale);

  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    bmp.close();
    throw new Error("normalizeImage: 2D canvas context unavailable");
  }
  ctx.drawImage(bmp, 0, 0, w, h);
  bmp.close();

  const blob = await new Promise<Blob>((resolve, reject) =>
    canvas.toBlob(
      (b) => (b ? resolve(b) : reject(new Error("normalizeImage: toBlob failed"))),
      "image/jpeg",
      quality,
    ),
  );

  return new File([blob], "meal.jpg", { type: "image/jpeg" });
}
