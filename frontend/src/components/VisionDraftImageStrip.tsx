'use client';

import { RotateCcw, X } from 'lucide-react';
import type { VisionDraftImage } from '@/lib/vision-draft-image';

interface VisionDraftImageStripProps {
  images: readonly VisionDraftImage[];
  rotatingIds: ReadonlySet<string>;
  rotationDisabled: boolean;
  onPreview: (dataUrl: string) => void;
  onRotate: (image: VisionDraftImage) => void;
  onRemove: (id: string) => void;
}

const controlClass = 'flex size-9 items-center justify-center rounded-full text-white shadow focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white';

export default function VisionDraftImageStrip({
  images,
  rotatingIds,
  rotationDisabled,
  onPreview,
  onRotate,
  onRemove,
}: VisionDraftImageStripProps) {
  if (images.length === 0) return null;
  return (
    <div className="flex gap-2 overflow-x-auto p-1 pb-2">
      {images.map((image, index) => {
        const number = index + 1;
        const rotating = rotatingIds.has(image.id);
        return (
          <div key={image.id} className="relative shrink-0">
            <button
              type="button"
              aria-label={`预览待发送图片 ${number}`}
              disabled={rotating}
              onClick={() => onPreview(image.dataUrl)}
              className="block rounded-lg focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2"
            >
              <img
                src={image.dataUrl}
                alt={`待发送图片 ${number}`}
                className="h-20 w-24 rounded-lg border border-gray-300 object-cover transition-opacity hover:opacity-80 dark:border-gray-600"
              />
            </button>
            <div className="absolute right-1 top-1 flex items-center gap-1">
              {image.camera && (
                <button
                  type="button"
                  aria-label={`逆时针旋转图片 ${number} 90°`}
                  title="逆时针旋转 90°"
                  aria-busy={rotating}
                  disabled={rotating || rotationDisabled}
                  onClick={() => onRotate(image)}
                  className={`${controlClass} bg-gray-900 hover:bg-gray-700 disabled:opacity-60`}
                >
                  <RotateCcw aria-hidden="true" className="size-4" />
                </button>
              )}
              <button
                type="button"
                aria-label={`删除待发送图片 ${number}`}
                title="删除图片"
                onClick={() => onRemove(image.id)}
                className={`${controlClass} bg-red-600 hover:bg-red-700`}
              >
                <X aria-hidden="true" className="size-4" />
              </button>
            </div>
          </div>
        );
      })}
    </div>
  );
}
