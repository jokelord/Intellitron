"use client";

import { useState, type ReactNode } from "react";

export type CollapsibleBubbleContentLabels = {
  collapsedNotice?: string;
  expandAll?: string;
  collapse?: string;
};

type CollapsibleBubbleContentProps = {
  content: string;
  limit: number;
  children: (displayContent: string) => ReactNode;
  labels?: CollapsibleBubbleContentLabels;
  streaming?: boolean;
  tone?: "default" | "inherit";
};

const DEFAULT_LABELS: Required<CollapsibleBubbleContentLabels> = {
  collapsedNotice: "Content collapsed",
  expandAll: "Expand all",
  collapse: "Collapse",
};

function getDisplayLimit(limit: number): number {
  return Number.isInteger(limit) && limit > 0 ? limit : 20_000;
}

export default function CollapsibleBubbleContent({
  content,
  limit,
  children,
  labels,
  streaming = false,
  tone = "default",
}: CollapsibleBubbleContentProps) {
  const [expanded, setExpanded] = useState(false);
  const displayLimit = getDisplayLimit(limit);
  let isOverLimit = false;
  let displayContent = content;
  if (!streaming && content.length > displayLimit) {
    const codePoints = Array.from(content);
    isOverLimit = codePoints.length > displayLimit;
    if (isOverLimit && !expanded) {
      displayContent = codePoints.slice(0, displayLimit).join("");
    }
  }
  const isCollapsed = isOverLimit && !expanded;
  const copy = { ...DEFAULT_LABELS, ...labels };

  const statusToneClass = tone === "inherit"
    ? "text-current opacity-90"
    : "text-gray-500 dark:text-gray-400";
  const buttonToneClass = tone === "inherit"
    ? "rounded border border-current bg-white/10 px-2 py-1 font-medium text-current hover:bg-white/20"
    : "rounded border border-gray-300 px-2 py-1 font-medium text-gray-700 hover:bg-gray-100 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-800";

  return (
    <>
      {children(displayContent)}
      {!streaming && isOverLimit && (
        <div className={`mt-2 flex flex-wrap items-center gap-2 text-xs ${statusToneClass}`} role="status">
          {isCollapsed && <span>{copy.collapsedNotice}</span>}
          <button
            type="button"
            onClick={() => setExpanded((current) => !current)}
            aria-expanded={expanded}
            className={buttonToneClass}
          >
            {expanded ? copy.collapse : copy.expandAll}
          </button>
        </div>
      )}
    </>
  );
}
