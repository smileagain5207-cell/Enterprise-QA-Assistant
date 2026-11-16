"use client";

import React from "react";

type Props = {
  text: string;
  onCite?: (index: number) => void;
};

const INLINE_RE = /(\*\*[^*]+\*\*|`[^`]+`|\[\d{1,2}\]|\[[^\]]+\]\([^)]+\))/g;

function renderInline(text: string, onCite?: (i: number) => void): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  let last = 0;
  let key = 0;
  let match: RegExpExecArray | null;
  INLINE_RE.lastIndex = 0;

  while ((match = INLINE_RE.exec(text)) !== null) {
    if (match.index > last) nodes.push(text.slice(last, match.index));
    const token = match[0];

    if (token.startsWith("**")) {
      nodes.push(
        <strong key={key++} className="font-semibold text-ink-900">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith("`")) {
      nodes.push(
        <code key={key++} className="rounded bg-ink-100 px-1 py-0.5 font-mono text-[0.85em] text-ink-800">
          {token.slice(1, -1)}
        </code>,
      );
    } else if (/^\[\d{1,2}\]$/.test(token)) {
      const num = Number.parseInt(token.slice(1, -1), 10);
      nodes.push(
        <button
          key={key++}
          type="button"
          onClick={() => onCite?.(num)}
          className="mx-0.5 inline-flex h-[18px] min-w-[18px] items-center justify-center rounded bg-blue-50 px-1 align-baseline text-[11px] font-semibold text-blue-600 hover:bg-blue-100"
          title={`查看引用 ${num}`}
        >
          {num}
        </button>,
      );
    } else {
      const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      nodes.push(
        <a
          key={key++}
          href={link?.[2] ?? "#"}
          target="_blank"
          rel="noreferrer"
          className="text-blue-600 underline underline-offset-2"
        >
          {link?.[1] ?? token}
        </a>,
      );
    }
    last = match.index + token.length;
  }

  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

export default function Markdown({ text, onCite }: Props) {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: React.ReactNode[] = [];
  let key = 0;
  let paragraph: string[] = [];
  let list: string[] = [];
  let listOrdered = false;
  let code: string[] | null = null;

  const flushParagraph = () => {
    if (!paragraph.length) return;
    blocks.push(
      <p key={key++} className="my-2 leading-7 first:mt-0 last:mb-0">
        {renderInline(paragraph.join(" "), onCite)}
      </p>,
    );
    paragraph = [];
  };

  const flushList = () => {
    if (!list.length) return;
    const Tag = listOrdered ? "ol" : "ul";
    blocks.push(
      <Tag
        key={key++}
        className={`my-2 space-y-1 pl-5 leading-7 ${listOrdered ? "list-decimal" : "list-disc"}`}
      >
        {list.map((item, i) => (
          <li key={i}>{renderInline(item, onCite)}</li>
        ))}
      </Tag>,
    );
    list = [];
  };

  for (const line of lines) {
    if (code !== null) {
      if (line.trimStart().startsWith("```")) {
        blocks.push(
          <pre
            key={key++}
            className="my-2 overflow-x-auto rounded-lg bg-ink-900 p-3 font-mono text-xs leading-6 text-ink-100"
          >
            <code>{code.join("\n")}</code>
          </pre>,
        );
        code = null;
      } else {
        code.push(line);
      }
      continue;
    }

    if (line.trimStart().startsWith("```")) {
      flushParagraph();
      flushList();
      code = [];
      continue;
    }

    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }

    const heading = /^(#{1,4})\s+(.*)$/.exec(line);
    if (heading) {
      flushParagraph();
      flushList();
      const level = heading[1].length;
      const size = level <= 2 ? "text-lg" : level === 3 ? "text-base" : "text-sm";
      blocks.push(
        <p key={key++} className={`mb-1 mt-3 font-semibold text-ink-900 ${size}`}>
          {heading[2]}
        </p>,
      );
      continue;
    }

    const bullet = /^\s*[-*+]\s+(.*)$/.exec(line);
    if (bullet) {
      flushParagraph();
      if (listOrdered) flushList();
      listOrdered = false;
      list.push(bullet[1]);
      continue;
    }

    const ordered = /^\s*\d+[.)]\s+(.*)$/.exec(line);
    if (ordered) {
      flushParagraph();
      if (!listOrdered) flushList();
      listOrdered = true;
      list.push(ordered[1]);
      continue;
    }

    if (/^\s*\|.*\|\s*$/.test(line)) {
      flushParagraph();
      flushList();
      blocks.push(
        <p key={key++} className="my-1 font-mono text-xs leading-6 text-ink-600">
          {line.trim()}
        </p>,
      );
      continue;
    }

    if (/^\s*(---|\*\*\*)\s*$/.test(line)) {
      flushParagraph();
      flushList();
      blocks.push(<hr key={key++} className="my-3 border-ink-200" />);
      continue;
    }

    paragraph.push(line.trim());
    flushList();
  }

  flushParagraph();
  flushList();
  if (code !== null && code.length) {
    blocks.push(
      <pre key={key++} className="my-2 overflow-x-auto rounded-lg bg-ink-900 p-3 font-mono text-xs text-ink-100">
        <code>{code.join("\n")}</code>
      </pre>,
    );
  }

  return <div className="text-[15px] text-ink-800">{blocks}</div>;
}
