/**
 * 图片上传组件
 * 
 * 支持文件选择上传和浏览器拍照。
 * 提供图片预览和删除功能。
 */

'use client';

import React, { useRef, useState, useCallback, useEffect } from 'react';
import { Upload, Image as ImageIcon, Camera, X, AlertCircle, RefreshCw, ScanEye } from 'lucide-react';
import CameraCapture, { destroyAllCameraStreams, stopAllCameraStreams } from './CameraCapture';
import CycleEditor from './CycleEditor';
import CycleProgress from './CycleProgress';
import { llmClient } from '@/lib/api';
import {useManualMediaAdmission} from '@/lib/use-manual-media-admission';
import {
  appendManualImages,
  getImageUploaderActionState,
  getManualImageLimit,
  shouldMountAutomationPresentation,
} from '@/lib/vision-automation/ui-contracts';
import {
  CycleStep,
  CycleSSEEvent,
  CycleExecutionStatus,
  ScheduledMessage,
} from '@/lib/cycle-types';

interface ImageUploaderProps {
  onImagesChange: (images: string[] | ((prev: string[]) => string[])) => void;
  onCameraCapture?: (imageData: string) => void;
  getDraftSignal?: () => AbortSignal;
  trackProcessing?: (signal?: AbortSignal) => () => void;
  draftRevision?: number;
  images?: string[];
  maxImages?: number;
  maxFileSize?: number;
  acceptedFormats?: string[];
  cameraDimension?: number;
  captureDimension?: number;
  // Cycle props
  cycleEnabled?: boolean;
  cycleMaxDepth?: number;
  cycleDefaultSteps?: CycleStep[];
  cycleMaxScheduledMessageDays?: number;
  cycleDefaultScheduledMessages?: ScheduledMessage[];
  cycleExecutionStatus?: CycleExecutionStatus;
  cycleEvents?: CycleSSEEvent[];
  onCycleStart?: (steps: CycleStep[], scheduledMessages: ScheduledMessage[], shareContext: boolean, showAgentSteps: boolean) => void | Promise<void>;
  onCycleStop?: () => void;
  showActionButtons?: boolean;
  visionAutomationEnabled?: boolean;
  automationArmed?: boolean;
  automationExpanded?: boolean;
  onAutomationExpandedChange?: (expanded: boolean) => void;
  automationPanel?: React.ReactNode;
  messageTemplateMenu?: React.ReactNode;
}

interface UploadError {
  message: string;
  type: 'size' | 'format' | 'count' | 'unknown';
}

/**
 * 图片上传组件
 * 
 * @param onImagesChange - 图片列表变化时的回调
 * @param maxImages - 最大允许的图片数量，默认 9
 * @param maxFileSize - 单个文件最大大小（字节），默认 10MB
 * @param acceptedFormats - 接受的文件格式，默认 ['png', 'jpg', 'jpeg', 'gif', 'webp']
 */
export default function ImageUploader({
  onImagesChange,
  onCameraCapture,
  getDraftSignal,
  trackProcessing,
  draftRevision,
  images: externalImages,
  maxImages = 9,
  maxFileSize = 10 * 1024 * 1024,
  acceptedFormats = ['png', 'jpg', 'jpeg', 'gif', 'webp'],
  cameraDimension = 1024,
  captureDimension = 1280,
  cycleEnabled = false,
  cycleMaxDepth = 5,
  cycleDefaultSteps = [],
  cycleMaxScheduledMessageDays,
  cycleDefaultScheduledMessages = [],
  cycleExecutionStatus = 'idle',
  cycleEvents = [],
  onCycleStart,
  onCycleStop,
  showActionButtons = true,
  visionAutomationEnabled = false,
  automationArmed = false,
  automationExpanded,
  onAutomationExpandedChange,
  automationPanel,
  messageTemplateMenu,
}: ImageUploaderProps) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const beginMediaOperation = useManualMediaAdmission(getDraftSignal);
  // 使用外部传入的图片列表，如果没有则使用内部状态
  const [internalImages, setInternalImages] = useState<string[]>([]);
  const images = externalImages !== undefined ? externalImages : internalImages;
  const setImages: React.Dispatch<React.SetStateAction<string[]>> = externalImages !== undefined
    ? (value: string[] | ((prev: string[]) => string[])) => {
      // 直接透传（包括函数式更新），让父组件的 React setState 正确使用最新 state
      onImagesChange(value);
    }
    : setInternalImages;
  const [error, setError] = useState<UploadError | null>(null);
  const [showCamera, setShowCamera] = useState(false);
  const [showCycle, setShowCycle] = useState(false);
  const [internalShowAutomation, setInternalShowAutomation] = useState(false);
  const showAutomation = automationExpanded !== undefined ? automationExpanded : internalShowAutomation;
  const setShowAutomation = useCallback((value: boolean | ((previous: boolean) => boolean)) => {
    const next = typeof value === 'function' ? value(showAutomation) : value;
    onAutomationExpandedChange?.(next);
    if (automationExpanded === undefined) setInternalShowAutomation(next);
  }, [automationExpanded, onAutomationExpandedChange, showAutomation]);
  const [showUploadHint, setShowUploadHint] = useState(false);
  const lastNotifiedInternalImages = useRef(internalImages);

  const manualImageLimit = getManualImageLimit(maxImages);
  const remainingSlots = Math.max(0, manualImageLimit - images.length);
  const canAddMore = images.length < manualImageLimit;
  const actionState = getImageUploaderActionState({
    imageCount: images.length,
    configuredMaxImages: maxImages,
    manualCameraVisible: showCamera,
    automationEnabled: visionAutomationEnabled,
    automationArmed,
    automationExpanded: showAutomation,
    cycleEnabled,
    cycleRunning: cycleExecutionStatus === 'running',
  });
  const [uploadAction, manualPhotoAction, automationAction, cycleAction] = actionState.actions;
  const mountAutomationPresentation = shouldMountAutomationPresentation({
    enabled: visionAutomationEnabled,
    expanded: showAutomation,
    actionButtonsVisible: showActionButtons,
    panelAvailable: automationPanel !== undefined && automationPanel !== null,
  });

  useEffect(() => {
    if (externalImages !== undefined || lastNotifiedInternalImages.current === internalImages) return;
    lastNotifiedInternalImages.current = internalImages;
    onImagesChange(internalImages);
  }, [externalImages, internalImages, onImagesChange]);

  // The parent plus button can hide the action toolbar while this component
  // stays mounted. Close the camera panel and release active streams with it.
  useEffect(() => {
    if (showActionButtons || !showCamera) return;
    stopAllCameraStreams();
    setShowCamera(false);
  }, [showActionButtons, showCamera]);

  useEffect(() => {
    setShowCamera(false);
    setError(null);
  }, [draftRevision]);

  useEffect(() => {
    if (images.length === 0 && fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  }, [images.length]);

  /**
   * 验证文件
   */
  const validateFile = useCallback((file: File): UploadError | null => {
    // 检查文件大小
    if (file.size > maxFileSize) {
      return {
        message: `文件 "${file.name}" 超过最大大小限制 (${formatFileSize(maxFileSize)})`,
        type: 'size',
      };
    }

    // 检查文件格式
    const ext = file.name.split('.').pop()?.toLowerCase();
    if (!ext || !acceptedFormats.includes(ext)) {
      return {
        message: `不支持的文件格式: .${ext}，仅支持 ${acceptedFormats.join(', ')}`,
        type: 'format',
      };
    }

    return null;
  }, [maxFileSize, acceptedFormats]);

  /**
   * 处理文件选择
   */
  const handleFileSelect = useCallback(async (e: React.ChangeEvent<HTMLInputElement>) => {
    const {isCurrent, signal} = beginMediaOperation();
    if (!isCurrent()) return;
    const files = Array.from(e.target.files ?? []);
    if (fileInputRef.current) fileInputRef.current.value = '';
    if (files.length === 0) return;

    const finish = trackProcessing?.(signal);
    try {
      setError(null);
      const newImages: string[] = [];
      const errors: UploadError[] = [];
      for (const file of files) {
        if (!isCurrent()) return;
        if (images.length + newImages.length >= manualImageLimit) {
          errors.push({message: `最多只能上传 ${manualImageLimit} 张图片`, type: 'count'});
          break;
        }

        const validationError = validateFile(file);
        if (validationError) {
          errors.push(validationError);
          continue;
        }

        try {
          const processed = await llmClient.processImageBinary(file, 'auto', signal);
          if (!isCurrent()) return;
          newImages.push(processed.image);
        } catch (processErr) {
          if (!isCurrent()) return;
          const reason = processErr instanceof Error ? processErr.message : '图片处理失败';
          errors.push({message: `文件「${file.name}」未添加。${reason}`, type: 'unknown'});
        }
      }

      if (!isCurrent()) return;
      if (errors.length > 0) setError(errors[0]);
      if (newImages.length > 0) {
        setImages((previous) => isCurrent() ? appendManualImages(previous, newImages, manualImageLimit) : previous);
      }
    } finally {
      finish?.();
    }
  }, [beginMediaOperation, images, manualImageLimit, validateFile, setImages, trackProcessing]);

  /**
   * 处理手动拍照
   * 使用函数式更新，避免并发拍照（快速双击快门）时 stale closure 导致后一张覆盖前一张
   */
  const handleCameraCapture = useCallback((imageData: string) => {
    if (images.length >= manualImageLimit) {
      setError({
        message: `最多只能上传 ${manualImageLimit} 张图片`,
        type: 'count',
      });
      return;
    }

    if (onCameraCapture) onCameraCapture(imageData);
    else setImages((previous) => appendManualImages(previous, [imageData], manualImageLimit));
    setShowCamera(false);
  }, [images.length, manualImageLimit, onCameraCapture, setImages]);

  const hasVisibleContent = Boolean(error) ||
    showActionButtons ||
    showCamera ||
    (showActionButtons && showCycle && cycleEnabled) ||
    mountAutomationPresentation;

  if (!hasVisibleContent) {
    return null;
  }

  return (
    <div className="flex flex-col gap-3">
      {/* 错误提示 */}
      {error && (
        <div role="alert" className="flex items-center gap-2 p-3 bg-red-50 dark:bg-red-900/20 rounded-lg">
          <AlertCircle className="w-5 h-5 text-red-500 flex-shrink-0" />
          <p className="text-sm text-red-600 dark:text-red-400">{error.message}</p>
          <button
            onClick={() => setError(null)}
            className="ml-auto p-1 hover:bg-red-100 dark:hover:bg-red-900/40 rounded"
          >
            <X className="w-4 h-4 text-red-500" />
          </button>
        </div>
      )}

      {/* 工具按钮栏 */}
      {showActionButtons && <div data-testid="vision-input-action-grid" className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {/* 文件选择按钮 */}
        {uploadAction.visible && (
          <button
            onClick={() => {
              if (showCamera) {
                stopAllCameraStreams();
              }
              setShowCamera(false);
              setShowCycle(false);
              setShowUploadHint(true);
              fileInputRef.current?.click();
            }}
            className="flex-1 flex items-center justify-center gap-2 
              bg-white dark:bg-gray-800 px-4 py-2 border-2 border-dashed border-gray-300 dark:border-gray-600 
              rounded-lg hover:border-nvidia-500 hover:bg-gray-50 dark:hover:bg-gray-800 
              transition-colors"
          >
            <ImageIcon className="w-5 h-5 text-gray-500" />
            <span className="text-sm text-gray-600 dark:text-gray-400">
              上传图片
            </span>
            <Upload className="w-4 h-4 text-gray-400" />
          </button>
        )}

        {/* 手动拍照按钮 */}
        {manualPhotoAction.visible && (
          <button
            onClick={() => {
              if (showCamera) {
                stopAllCameraStreams();
                setShowCamera(false);
                return;
              }
              setShowCycle(false);
              setShowUploadHint(false);
              setShowCamera(true);
            }}
            title={showCamera ? '收起手动拍照并释放手动视频流' : '打开手动拍照'}
            aria-label={showCamera ? '收起手动拍照' : '手动拍照'}
            className={`flex-1 flex items-center justify-center gap-2
              px-4 py-2 border-2 border-dashed rounded-lg transition-colors
              ${showCamera
                ? 'border-nvidia-500 bg-white dark:bg-gray-800 [background-image:linear-gradient(rgba(118,185,0,0.1),rgba(118,185,0,0.1))]'
                : 'bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600 hover:border-nvidia-500 hover:bg-gray-50 dark:hover:bg-gray-800'
              }`}
          >
            <Camera className={`w-5 h-5 ${showCamera ? 'text-nvidia-500' : 'text-gray-500'}`} />
            <span className={`text-sm ${showCamera ? 'text-nvidia-500' : 'text-gray-600 dark:text-gray-400'}`}>
              {showCamera ? '收起手动拍照' : '手动拍照'}
            </span>
          </button>
        )}

        {/* 视觉自动化按钮 */}
        {automationAction.visible && (
          <button
            type="button"
            disabled={automationAction.disabled}
            onClick={() => {
              if (cycleExecutionStatus === 'running') return;
              setShowCycle(false);
              setShowAutomation((visible) => !visible);
            }}
            aria-expanded={showAutomation}
            className={`flex-1 flex items-center justify-center gap-2 px-4 py-2 border-2 border-dashed rounded-lg transition-colors
              ${showAutomation
                ? 'border-blue-400 bg-white dark:bg-gray-800 text-blue-300 [background-image:linear-gradient(rgba(59,130,246,0.1),rgba(59,130,246,0.1))]'
                : 'bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600 hover:border-blue-400 text-gray-600 dark:text-gray-400'}
              disabled:cursor-not-allowed disabled:opacity-40`}
          >
            <ScanEye className="w-5 h-5" />
            <span className="text-sm">视觉自动化</span>
          </button>
        )}

        {/* 编程循环按钮 */}
        {cycleAction.visible && (
          <button
            type="button"
            disabled={cycleAction.disabled}
            onClick={() => {
              if (automationArmed) return;
              // Release browser camera streams before entering cycle mode,
              // so the backend can open the same V4L2 devices via OpenCV.
              if (showCamera) {
                destroyAllCameraStreams();
              }
              setShowCamera(false);
              setShowAutomation(false);
              setShowUploadHint(false);
              setShowCycle(!showCycle);
            }}
            className={`flex-1 flex items-center justify-center gap-2 
              px-4 py-2 border-2 border-dashed rounded-lg transition-colors
              ${showCycle
                ? 'border-nvidia-500 bg-white dark:bg-gray-800 [background-image:linear-gradient(rgba(118,185,0,0.1),rgba(118,185,0,0.1))]'
                : cycleExecutionStatus === 'running'
                  ? 'border-blue-500 bg-white dark:bg-gray-800 [background-image:linear-gradient(rgba(59,130,246,0.1),rgba(59,130,246,0.1))]'
                  : 'bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600 hover:border-nvidia-500 hover:bg-gray-50 dark:hover:bg-gray-800'
              }`}
          >
            <RefreshCw className={`w-5 h-5 ${showCycle ? 'text-nvidia-500'
              : cycleExecutionStatus === 'running' ? 'text-blue-400 animate-spin'
                : 'text-gray-500'
              }`} />
            <span className={`text-sm ${showCycle ? 'text-nvidia-500'
              : cycleExecutionStatus === 'running' ? 'text-blue-400'
                : 'text-gray-600 dark:text-gray-400'
              }`}>
              {cycleExecutionStatus === 'running' ? '循环运行中' : '编程循环'}
            </span>
          </button>
        )}
        {messageTemplateMenu}
      </div>}

      {mountAutomationPresentation && (
        <div>
          {automationPanel}
        </div>
      )}

      {/* 上传图片提示区域 */}
      {showUploadHint && canAddMore && !showCamera && !showCycle && (
        <div className="text-xs text-gray-500 space-y-0.5">
          <p>最多 {manualImageLimit} 张图片，单个文件最大 {formatFileSize(maxFileSize)}，支持格式: {acceptedFormats.join(', ')}</p>
          <p>还可以上传 {remainingSlots} 张图片</p>
        </div>
      )}

      {/* 隐藏的文件输入 */}
      <input
        ref={fileInputRef}
        type="file"
        accept={acceptedFormats.map(f => `.${f}`).join(',')}
        multiple
        onChange={handleFileSelect}
        className="hidden"
      />

      {/* 摄像头捕获区域 */}
      {showActionButtons && showCamera && (
        <div className="mt-2">
          <div className="mb-2 text-xs text-gray-500 space-y-0.5">
            <p>最多 {manualImageLimit} 张图片，单个文件最大 {formatFileSize(maxFileSize)}，支持格式: {acceptedFormats.join(', ')}</p>
            <p>还可以上传 {remainingSlots} 张图片</p>
          </div>
          <CameraCapture
            onCapture={handleCameraCapture}
            getDraftSignal={getDraftSignal}
            trackProcessing={trackProcessing}
            maxFileSize={maxFileSize}
            maxImages={manualImageLimit}
            currentImageCount={images.length}
            maxDimension={cameraDimension}
            captureDimension={captureDimension}
          />
        </div>
      )}

      {/* 编程循环编辑区域 */}
      {showActionButtons && showCycle && cycleEnabled && (
        <div className="mt-2 space-y-2">
          <CycleEditor
            isVisionMode={true}
            maxDepth={cycleMaxDepth}
            defaultSteps={cycleDefaultSteps}
            maxScheduledMessageDays={cycleMaxScheduledMessageDays}
            defaultScheduledMessages={cycleDefaultScheduledMessages}
            executionStatus={cycleExecutionStatus}
            onStart={onCycleStart || (() => { })}
            onStop={onCycleStop || (() => { })}
          />
          {cycleExecutionStatus !== 'idle' && (
            <CycleProgress status={cycleExecutionStatus} events={cycleEvents} />
          )}
        </div>
      )}
    </div>
  );
}

/**
 * 格式化文件大小
 */
function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

