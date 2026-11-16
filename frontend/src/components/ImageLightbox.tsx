'use client';

import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { X, ZoomIn, ZoomOut } from 'lucide-react';

interface ImageLightboxProps {
  /** 要预览的图片 src（base64 或 URL） */
  src: string | null;
  /** 关闭回调 */
  onClose: () => void;
  /** 可选的 alt 文本 */
  alt?: string;
  /** Explicitly open the dialog even when an image is unavailable. */
  open?: boolean;
  dialogLabel?: string;
  caption?: string;
}

const FIT_ZOOM = 100;
const MIN_ZOOM = 50;
const MAX_ZOOM = 400;
const ZOOM_STEP = 25;
const MIDDLE_BUTTON = 1;
const MIDDLE_BUTTON_MASK = 4;
const BUTTON_CLASS = 'rounded-lg bg-white/15 p-2 hover:bg-white/25 focus-visible:outline focus-visible:outline-2 disabled:opacity-40 disabled:hover:bg-white/15';

function OpenImageLightbox({ src, onClose, alt = '图片预览', dialogLabel = '图片预览', caption }: ImageLightboxProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const viewportRef = useRef<HTMLDivElement>(null);
  const panRef = useRef<{ pointerId: number; x: number; y: number } | null>(null);
  const captionId = useId();
  const [zoom, setZoom] = useState(FIT_ZOOM);
  const [isPanning, setIsPanning] = useState(false);
  const [imageSize, setImageSize] = useState<{ width: number; height: number } | null>(null);
  const changeZoom = useCallback((direction: -1 | 1) => {
    setZoom((current) => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, current + direction * ZOOM_STEP)));
  }, []);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport || !src) return;
    const onWheel = (event: WheelEvent) => {
      // Leave horizontal gestures and Shift+wheel available for panning.
      if (event.shiftKey || event.deltaY === 0 || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
      event.preventDefault();
      changeZoom(event.deltaY < 0 ? 1 : -1);
    };
    viewport.addEventListener('wheel', onWheel, { passive: false });
    return () => viewport.removeEventListener('wheel', onWheel);
  }, [src, changeZoom]);

  const endPan = (viewport: HTMLDivElement, pointerId: number) => {
    if (panRef.current?.pointerId !== pointerId) return;
    panRef.current = null;
    setIsPanning(false);
    if (viewport.hasPointerCapture(pointerId)) viewport.releasePointerCapture(pointerId);
  };

  const startPan = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== MIDDLE_BUTTON) return;
    event.preventDefault();
    const { currentTarget: viewport, pointerId, clientX, clientY } = event;
    if (viewport.scrollWidth <= viewport.clientWidth && viewport.scrollHeight <= viewport.clientHeight) return;
    viewport.setPointerCapture(pointerId);
    panRef.current = { pointerId, x: clientX, y: clientY };
    setIsPanning(true);
  };

  const movePan = (event: React.PointerEvent<HTMLDivElement>) => {
    const pan = panRef.current;
    const { currentTarget: viewport, pointerId, clientX, clientY } = event;
    if (pan?.pointerId !== pointerId) return;
    if ((event.buttons & MIDDLE_BUTTON_MASK) === 0) {
      endPan(viewport, pointerId);
      return;
    }
    viewport.scrollLeft += pan.x - clientX;
    viewport.scrollTop += pan.y - clientY;
    pan.x = clientX;
    pan.y = clientY;
  };

  const stopPointerPan = (event: React.PointerEvent<HTMLDivElement>) => {
    endPan(event.currentTarget, event.pointerId);
  };

  const close = () => {
    if (viewportRef.current && panRef.current) endPan(viewportRef.current, panRef.current.pointerId);
    dialogRef.current?.close();
    onClose();
  };
  const scale = zoom / FIT_ZOOM;
  // Limit the image to the smaller of its intrinsic size and the viewport at
  // 100%. The width changes in layout so every edge remains reachable by scrolling.
  const imageWidth = imageSize
    ? `min(${imageSize.width * scale}px, ${zoom}cqw, ${(imageSize.width / imageSize.height) * zoom}cqh)`
    : undefined;

  return (
    <dialog
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={dialogLabel}
      aria-describedby={caption ? captionId : undefined}
      className="fixed inset-0 m-0 h-dvh w-full max-h-none max-w-none overflow-hidden bg-transparent p-4 text-white backdrop:bg-black/90"
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div className="flex h-full flex-col gap-3">
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">
          {caption && <p id={captionId} className="mr-auto text-sm text-gray-300">{caption}</p>}
          <div className="flex shrink-0 items-center gap-2">
            {src && <>
              <button
                type="button"
                className={BUTTON_CLASS}
                aria-label="缩小"
                title="缩小"
                disabled={zoom <= MIN_ZOOM}
                onClick={() => changeZoom(-1)}
              >
                <ZoomOut className="h-5 w-5" aria-hidden="true" />
              </button>
              <button
                type="button"
                className={`${BUTTON_CLASS} min-w-[4rem] text-sm tabular-nums`}
                aria-label="重置缩放"
                title="恢复适合窗口的大小"
                onClick={() => setZoom(FIT_ZOOM)}
              >
                {zoom}%
              </button>
              <button
                type="button"
                className={BUTTON_CLASS}
                aria-label="放大"
                title="放大"
                disabled={zoom >= MAX_ZOOM}
                onClick={() => changeZoom(1)}
              >
                <ZoomIn className="h-5 w-5" aria-hidden="true" />
              </button>
            </>}
            <button type="button" className={BUTTON_CLASS} aria-label="关闭图片预览" title="关闭" onClick={close}>
              <X className="h-5 w-5" aria-hidden="true" />
            </button>
          </div>
        </div>
        <div className="min-h-0 flex-1 [container-type:size]">
          <div
            ref={viewportRef}
            role="region"
            aria-label="图片区域"
            tabIndex={0}
            className={`h-full w-full overflow-auto overscroll-contain${isPanning ? ' cursor-grabbing' : ''}`}
            onPointerDown={startPan}
            onPointerMove={movePan}
            onPointerUp={stopPointerPan}
            onPointerCancel={stopPointerPan}
            onLostPointerCapture={stopPointerPan}
            onMouseDown={(event) => {
              // Browser autoscroll may be activated by the mouse event's default action.
              if (event.button === MIDDLE_BUTTON) event.preventDefault();
            }}
            onAuxClick={(event) => {
              if (event.button === MIDDLE_BUTTON) {
                event.preventDefault();
                event.stopPropagation();
              }
            }}
          >
            <div className="flex min-h-full w-max min-w-full items-center justify-center" onClick={close}>
              {src ? <img
                src={src}
                alt={alt}
                draggable={false}
                className="h-auto max-w-none shrink-0 select-none"
                style={{ width: imageWidth, maxHeight: imageWidth ? undefined : '100cqh', maxWidth: imageWidth ? undefined : '100cqw' }}
                onLoad={({ currentTarget: { naturalWidth, naturalHeight } }) => {
                  if (naturalWidth > 0 && naturalHeight > 0) {
                    setImageSize({ width: naturalWidth, height: naturalHeight });
                  }
                }}
                onClick={(event) => event.stopPropagation()}
              /> : <p className="text-sm text-gray-300">预览不可用</p>}
            </div>
          </div>
        </div>
      </div>
    </dialog>
  );
}

export default function ImageLightbox(props: ImageLightboxProps) {
  const { src, open = Boolean(src) } = props;
  return open ? <OpenImageLightbox key={src} {...props} /> : null;
}
