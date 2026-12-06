import React from 'react';

export const MarkdownBody: React.FC<{ text: string }> = React.memo(({ text }) => {
  const lines = text.split('\n');
  const nodes: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const trimmed = lines[i].trim();
    if (!trimmed) {
      i++;
      continue;
    }
    if (trimmed.startsWith('```')) {
      i++;
      const codeLines: string[] = [];
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      nodes.push(
        <pre key={nodes.length} className="md-code">
          {codeLines.join('\n')}
        </pre>,
      );
      continue;
    }
    if (trimmed.startsWith('#')) {
      const level = Math.min(4, trimmed.match(/^#+/)?.[0].length ?? 1);
      const heading = trimmed.slice(level).trim();
      nodes.push(
        <div
          key={nodes.length}
          className="md-h"
          style={{ fontSize: level === 1 ? 18 : level === 2 ? 16 : 14.5 }}
        >
          {heading}
        </div>,
      );
      i++;
      continue;
    }
    if (
      trimmed.startsWith('|') &&
      i + 1 < lines.length &&
      /^\|[-:\s|]+\|?$/.test(lines[i + 1].trim())
    ) {
      const splitRow = (s: string) =>
        s
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => c.trim());
      const headers = splitRow(trimmed);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      nodes.push(
        <table key={nodes.length} className="md-table">
          <thead>
            <tr>
              {headers.map((h, idx) => (
                <th key={idx}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, rIdx) => (
              <tr key={rIdx}>
                {r.map((c, cIdx) => (
                  <td key={cIdx}>{c}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>,
      );
      continue;
    }
    nodes.push(
      <div key={nodes.length} className="md-p">
        {lines[i]}
      </div>,
    );
    i++;
  }
  return <>{nodes}</>;
});
