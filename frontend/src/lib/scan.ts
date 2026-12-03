/**
 * Barcode and QR reading from a video element: the browser's own BarcodeDetector where there is one, otherwise the
 * ZXing library (bundled with the app, loaded only when first needed; nothing is fetched from elsewhere and no frame
 * leaves the device).
 */
export type Scanned = { value: string; format: string };

type Detector = { detect: (source: CanvasImageSource) => Promise<{ rawValue: string; format: string }[]> };

export async function createScanner(): Promise<(video: HTMLVideoElement) => Promise<Scanned | null>> {
  const Native = (window as unknown as { BarcodeDetector?: { new (): Detector; getSupportedFormats(): Promise<string[]> } }).BarcodeDetector;
  if (Native && (await Native.getSupportedFormats().catch(() => [])).length) {
    const detector = new Native();
    return async (video) => {
      const [hit] = await detector.detect(video);
      return hit ? { value: hit.rawValue, format: hit.format } : null;
    };
  }
  const [{ BrowserMultiFormatReader }, { BarcodeFormat }] = await Promise.all([import("@zxing/browser"), import("@zxing/library")]);
  const reader = new BrowserMultiFormatReader();
  const canvas = document.createElement("canvas");
  return async (video) => {
    if (!video.videoWidth) return null;
    const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    canvas.getContext("2d", { willReadFrequently: true })?.drawImage(video, 0, 0, canvas.width, canvas.height);
    try {
      const hit = reader.decodeFromCanvas(canvas);
      return { value: hit.getText(), format: BarcodeFormat[hit.getBarcodeFormat()].toLowerCase() };
    } catch {
      return null; // nothing readable in this frame
    }
  };
}

/** A label can contain anything, including line breaks and text aimed at the assistant: flatten and cap it. */
export const cleanCode = (value: string) => value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 300);
