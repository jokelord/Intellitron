export interface VisionDraftImage {
  id: string;
  dataUrl: string;
  camera?: { originalDataUrl: string; quarterTurns: number };
}

export function readCameraImageDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') resolve(reader.result);
      else reject(new Error('无法读取拍照图片'));
    };
    reader.onerror = () => reject(reader.error ?? new Error('无法读取拍照图片'));
    reader.readAsDataURL(blob);
  });
}

/** Encode the requested orientation from the original capture each time. */
export async function rotateDraftCameraPhoto(
  originalDataUrl: string,
  quarterTurns: number,
  maxBytes: number,
  signal: AbortSignal,
): Promise<string> {
  signal.throwIfAborted();
  if (quarterTurns === 0) return originalDataUrl;
  const image = new Image();
  image.src = originalDataUrl;
  await image.decode();
  signal.throwIfAborted();
  const width = image.naturalWidth;
  const height = image.naturalHeight;
  if (width === 0 || height === 0) throw new Error('拍照图片无法解码');
  const swapAxes = quarterTurns % 2 !== 0;
  const canvas = document.createElement('canvas');
  canvas.width = swapAxes ? height : width;
  canvas.height = swapAxes ? width : height;
  const context = canvas.getContext('2d');
  if (!context) throw new Error('无法创建图片旋转画布');
  context.translate(canvas.width / 2, canvas.height / 2);
  context.rotate(-quarterTurns * Math.PI / 2);
  context.drawImage(image, -width / 2, -height / 2);
  const blob = await new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((encoded) => encoded?.size ? resolve(encoded) : reject(new Error('无法编码旋转后的图片')), 'image/jpeg', 0.9);
  });
  signal.throwIfAborted();
  if (blob.size > maxBytes) throw new Error('旋转后的图片超过大小限制');
  return readCameraImageDataUrl(blob);
}
