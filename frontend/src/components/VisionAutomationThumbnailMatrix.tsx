'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import type { ImageResource, SourceDescriptor, TickBundle } from '@/lib/vision-automation/types';
import { createImagePreviewURLLease, type ImagePreviewURLLease } from '@/lib/vision-automation/ui-contracts';
import ImageLightbox from './ImageLightbox';

export interface VisionAutomationThumbnailMatrixProps {
  sources: readonly SourceDescriptor[];
  bundles: readonly TickBundle[];
  onOpenImage?: (resource: ImageResource, source: SourceDescriptor, bundle: TickBundle) => void;
}

function Thumbnail({
  resource,
  label,
  onOpen,
}: {
  resource: ImageResource;
  label: string;
  onOpen?: () => void;
}) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (resource.thumbnailBlob === null || resource.disposed) {
      setUrl(null);
      return;
    }
    const acquired = resource.acquireObjectURL('thumbnail');
    setUrl(acquired);
    return () => {
      setUrl(null);
      resource.releaseObjectURL(acquired);
    };
  }, [resource, resource.disposed, resource.thumbnailBlob]);
  if (url === null) return <div className="h-10 w-10 rounded-md bg-gray-800" aria-label={`${label} 缩略图不可用`} />;
  return (
    <button type="button" onClick={onOpen} className="rounded-md focus:outline-none focus:ring-2 focus:ring-blue-400">
      <img src={url} alt={label} className="h-10 w-10 rounded-md object-cover" />
    </button>
  );
}

interface PreviewSelection {
  url: string | null;
  sourceAlias: SourceDescriptor['stableAlias'];
  tickIndex: number;
  relativeTimeSeconds: number;
}

export default function VisionAutomationThumbnailMatrix({
  sources,
  bundles,
  onOpenImage,
}: VisionAutomationThumbnailMatrixProps) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  const previewLeaseRef = useRef<ImagePreviewURLLease | null>(null);
  const [followLatest, setFollowLatest] = useState(true);
  const [preview, setPreview] = useState<PreviewSelection | null>(null);

  const releasePreview = useCallback(() => {
    previewLeaseRef.current?.release();
    previewLeaseRef.current = null;
  }, []);
  useEffect(() => releasePreview, [releasePreview]);

  const openPreview = (resource: ImageResource, source: SourceDescriptor, bundle: TickBundle) => {
    releasePreview();
    let url: string | null = null;
    try {
      const lease = createImagePreviewURLLease(resource);
      previewLeaseRef.current = lease;
      url = lease.url;
    } catch {
      // The frame may have been disposed between rendering and clicking.
    }
    setPreview({ url, sourceAlias: source.stableAlias, tickIndex: bundle.tickIndex, relativeTimeSeconds: bundle.relativeTimeSeconds });
    onOpenImage?.(resource, source, bundle);
  };

  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller || !followLatest) return;
    scroller.scrollLeft = scroller.scrollWidth;
  }, [bundles.length, followLatest]);

  return (
    <>
      {bundles.length > 0 && (
        <div className="space-y-2">
          {!followLatest && (
            <button type="button" onClick={() => setFollowLatest(true)} className="text-xs text-blue-300 hover:text-blue-200">
              回到最新
            </button>
          )}
          <div
            ref={scrollerRef}
            className="overflow-x-auto pb-2 touch-pan-x"
            onScroll={(event) => {
              const target = event.currentTarget;
              setFollowLatest(target.scrollWidth - target.clientWidth - target.scrollLeft < 8);
            }}
          >
            <div
              className="grid min-w-max gap-2"
              style={{ gridTemplateColumns: `minmax(7rem, auto) repeat(${bundles.length}, 2.5rem)` }}
            >
              {sources.map((source) => (
                <div key={source.sourceId} className="contents">
                  <div className="sticky left-0 z-10 flex items-center bg-gray-950/95 pr-2 text-xs text-gray-300">
                    {source.stableAlias === 'desktop' ? 'Desktop' : `Camera ${source.stableAlias.slice(7)}`}
                  </div>
                  {bundles.map((bundle) => {
                    const frame = bundle.frames.find((item) => item.source.stableAlias === source.stableAlias);
                    return frame ? (
                      <Thumbnail
                        key={`${source.sourceId}-${bundle.tickIndex}`}
                        resource={frame.resource}
                        label={`${source.stableAlias} ${bundle.relativeTimeSeconds.toFixed(2)}s`}
                        onOpen={() => openPreview(frame.resource, source, bundle)}
                      />
                    ) : <div key={`${source.sourceId}-${bundle.tickIndex}`} className="h-10 w-10 rounded-md bg-red-950/40" />;
                  })}
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
      {preview && (
        <ImageLightbox
          open
          src={preview.url}
          dialogLabel="视觉自动化图片预览"
          alt={`${preview.sourceAlias} 上传图片预览`}
          caption={`${preview.sourceAlias} · tick ${preview.tickIndex} · ${preview.relativeTimeSeconds.toFixed(2)}s`}
          onClose={() => {
            releasePreview();
            setPreview(null);
          }}
        />
      )}
    </>
  );
}
