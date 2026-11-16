'use client';

import React, { useEffect, useId, useState } from 'react';

interface CycleCameraInputProps {
  photo?: number[];
  disabled?: boolean;
  onChange(photo: number[] | undefined): void;
  onValidityChange(id: string, valid: boolean): void;
}

function parseCameraIndices(text: string): number[] | null {
  if (!text.trim()) return [];
  const tokens = text.split(',').map(token => token.trim());
  if (!tokens.every(token => /^\d+$/.test(token))) return null;
  const indices = tokens.map(Number);
  if (!indices.every(Number.isSafeInteger) || new Set(indices).size !== indices.length) return null;
  return indices;
}

export default function CycleCameraInput({ photo, disabled, onChange, onValidityChange }: CycleCameraInputProps) {
  const id = useId();
  const committed = photo?.join(', ') ?? '';
  const [draft, setDraft] = useState(committed);
  const invalid = parseCameraIndices(draft) === null;

  useEffect(() => {
    setDraft(previous => parseCameraIndices(previous)?.join(', ') === committed ? previous : committed);
  }, [committed]);
  useEffect(() => onValidityChange(id, !invalid), [id, invalid, onValidityChange]);
  useEffect(() => () => onValidityChange(id, true), [id, onValidityChange]);

  const update = (text: string) => {
    setDraft(text);
    const indices = parseCameraIndices(text);
    onValidityChange(id, indices !== null);
    if (indices && indices.join(', ') !== committed) onChange(indices.length ? indices : undefined);
  };

  return (
    <div className="space-y-1">
      <label className="flex items-center gap-2 cycle-muted text-sm" title="后端服务器的摄像头编号">
        Cameras:
        <input
          type="text"
          value={draft}
          disabled={disabled}
          onChange={event => update(event.target.value)}
          onKeyDown={event => { if (event.key === 'Enter') event.preventDefault(); }}
          placeholder="e.g. 0, 1"
          className="cycle-input w-32"
          aria-invalid={invalid || undefined}
          aria-describedby={invalid ? id : undefined}
        />
      </label>
      {invalid && <p id={id} role="alert" className="text-xs text-red-700 dark:text-red-300">请输入逗号分隔且互不重复的非负整数摄像头编号。</p>}
    </div>
  );
}
