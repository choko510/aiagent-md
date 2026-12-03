import { Fragment, type ReactNode, useState } from "react";

type Props = {
  text: string;
  maxPreviewChars?: number;
  testId?: string;
};

function sanitizeHttpUrl(raw: string): { href: string; origin: string } | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return null;
    }
    return { href: parsed.toString(), origin: parsed.origin };
  } catch {
    return null;
  }
}

function renderInline(line: string, keyPrefix: string): ReactNode[] {
  const out: ReactNode[] = [];
  // Match inline code, markdown images ![alt](url), markdown links [label](url), or **bold**
  const tokenRe = /(`[^`\n]+`|!\[[^\]\n]*\]\([^)\n]+\)|\[[^\]\n]+\]\([^)\n]+\)|\*\*[^*\n]+\*\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = tokenRe.exec(line)) !== null) {
    if (match.index > lastIndex) {
      out.push(<Fragment key={`${keyPrefix}-t-${idx++}`}>{line.slice(lastIndex, match.index)}</Fragment>);
    }
    const tok = match[0];
    if (tok.startsWith("`") && tok.endsWith("`")) {
      out.push(
        <code key={`${keyPrefix}-c-${idx++}`} className="safe-md-inline-code">
          {tok.slice(1, -1)}
        </code>,
      );
    } else if (tok.startsWith("![")) {
      const m = /^!\[([^\]\n]*)\]\(([^)\n]+)\)$/.exec(tok);
      const alt = m?.[1] || "image";
      const safe = m?.[2] ? sanitizeHttpUrl(m[2]) : null;
      out.push(
        safe ? (
          <a
            key={`${keyPrefix}-img-${idx++}`}
            href={safe.href}
            target="_blank"
            rel="noopener noreferrer nofollow"
            className="safe-md-link"
          >
            [外部画像リンク: {alt} ({safe.origin})]
          </a>
        ) : (
          <span key={`${keyPrefix}-imgb-${idx++}`} className="muted">
            [外部画像ブロック: {alt}]
          </span>
        ),
      );
    } else if (tok.startsWith("[")) {
      const m = /^\[([^\]\n]+)\]\(([^)\n]+)\)$/.exec(tok);
      const label = m?.[1] || "link";
      const safe = m?.[2] ? sanitizeHttpUrl(m[2]) : null;
      out.push(
        safe ? (
          <a
            key={`${keyPrefix}-a-${idx++}`}
            href={safe.href}
            target="_blank"
            rel="noopener noreferrer nofollow"
            className="safe-md-link"
            title={safe.href}
          >
            {label} <span className="safe-md-origin">({safe.origin})</span>
          </a>
        ) : (
          <span key={`${keyPrefix}-ab-${idx++}`} className="muted">
            [危険なリンクをブロック: {label}]
          </span>
        ),
      );
    } else if (tok.startsWith("**") && tok.endsWith("**")) {
      out.push(<strong key={`${keyPrefix}-b-${idx++}`}>{tok.slice(2, -2)}</strong>);
    }
    lastIndex = tokenRe.lastIndex;
  }

  if (lastIndex < line.length) {
    out.push(<Fragment key={`${keyPrefix}-end-${idx}`}>{line.slice(lastIndex)}</Fragment>);
  }
  return out;
}

export default function SafeMarkdown({ text, maxPreviewChars = 12000, testId }: Props) {
  const [expanded, setExpanded] = useState(false);
  const clipped = !expanded && text.length > maxPreviewChars;
  const visibleText = clipped ? text.slice(0, maxPreviewChars) : text;

  const lines = visibleText.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;

  while (i < lines.length && blocks.length < 300) {
    const line = lines[i];

    if (line.trimStart().startsWith("```")) {
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push(
        <pre key={`pre-${blocks.length}`} className="safe-md-codeblock">
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    const headingMatch = /^(#{1,3})\s+(.+)$/.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const content = renderInline(headingMatch[2], `h-${blocks.length}`);
      if (level === 1) blocks.push(<h3 key={`h-${blocks.length}`}>{content}</h3>);
      else if (level === 2) blocks.push(<h4 key={`h-${blocks.length}`}>{content}</h4>);
      else blocks.push(<h5 key={`h-${blocks.length}`}>{content}</h5>);
      i += 1;
      continue;
    }

    if (/^\s*[-*]\s+/.test(line)) {
      const items: ReactNode[] = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i]) && items.length < 100) {
        const body = lines[i].replace(/^\s*[-*]\s+/, "");
        items.push(<li key={`li-${items.length}`}>{renderInline(body, `ul-${blocks.length}-${items.length}`)}</li>);
        i += 1;
      }
      blocks.push(
        <ul key={`ul-${blocks.length}`} className="safe-md-list">
          {items}
        </ul>,
      );
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items: ReactNode[] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i]) && items.length < 100) {
        const body = lines[i].replace(/^\s*\d+\.\s+/, "");
        items.push(<li key={`oli-${items.length}`}>{renderInline(body, `ol-${blocks.length}-${items.length}`)}</li>);
        i += 1;
      }
      blocks.push(
        <ol key={`ol-${blocks.length}`} className="safe-md-list">
          {items}
        </ol>,
      );
      continue;
    }

    if (line.startsWith("> ")) {
      blocks.push(
        <blockquote key={`bq-${blocks.length}`} className="safe-md-quote">
          {renderInline(line.slice(2), `bq-${blocks.length}`)}
        </blockquote>,
      );
      i += 1;
      continue;
    }

    if (!line.trim()) {
      i += 1;
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !lines[i].trimStart().startsWith("```") &&
      !/^(#{1,3})\s+/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !lines[i].startsWith("> ")
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push(
      <p key={`p-${blocks.length}`} className="safe-md-p">
        {paraLines.map((pl, idx) => (
          <Fragment key={`pl-${idx}`}>
            {idx > 0 && <br />}
            {renderInline(pl, `p-${blocks.length}-${idx}`)}
          </Fragment>
        ))}
      </p>,
    );
  }

  return (
    <div className="safe-md" data-testid={testId}>
      {blocks}
      {text.length > maxPreviewChars && (
        <button
          type="button"
          className="secondary-btn"
          onClick={() => setExpanded((prev) => !prev)}
        >
          {clipped ? `全文を表示 (${text.length.toLocaleString()} 文字)` : "表示を折りたたむ"}
        </button>
      )}
    </div>
  );
}
