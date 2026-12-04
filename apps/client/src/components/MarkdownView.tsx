import { Fragment, type ReactNode } from "react";
import { CodeBlock, Heading, Text } from "@openboa/yogurt";

function renderInline(line: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const regex = /(\*\*[^*]+\*\*|`[^`]+`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\))/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;
  while ((match = regex.exec(line)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(line.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={`${keyPrefix}-b-${idx}`}>
          {renderInline(token.slice(2, -2), `${keyPrefix}-b-${idx}`)}
        </strong>,
      );
    } else if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code key={`${keyPrefix}-c-${idx}`} className="sd-inline-code">
          {token.slice(1, -1)}
        </code>,
      );
    } else if (match[2] && match[3]) {
      nodes.push(
        <a
          key={`${keyPrefix}-a-${idx}`}
          href={match[3]}
          target="_blank"
          rel="noopener noreferrer"
          className="sd-md-link"
        >
          {match[2]}
        </a>,
      );
    }
    lastIndex = regex.lastIndex;
    idx += 1;
  }
  if (lastIndex < line.length) {
    nodes.push(line.slice(lastIndex));
  }
  return nodes;
}

export function MarkdownView({ content }: { content: string }) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const lang = line.trim().slice(3).trim() || "text";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push(<CodeBlock key={`code-${i}`} code={codeLines.join("\n")} language={lang} />);
      continue;
    }

    if (!line.trim()) {
      i += 1;
      continue;
    }

    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(line);
    if (headingMatch) {
      const level = Math.min(4, Math.max(1, headingMatch[1].length)) as 1 | 2 | 3 | 4;
      blocks.push(
        <Heading key={`h-${i}`} level={level}>
          {renderInline(headingMatch[2], `h-${i}`)}
        </Heading>,
      );
      i += 1;
      continue;
    }

    if (line.startsWith("> ")) {
      const quoteLines: string[] = [];
      while (i < lines.length && lines[i].startsWith("> ")) {
        quoteLines.push(lines[i].slice(2));
        i += 1;
      }
      blocks.push(
        <blockquote key={`q-${i}`} className="sd-md-quote">
          <Text variant="help">{renderInline(quoteLines.join(" "), `q-${i}`)}</Text>
        </blockquote>,
      );
      continue;
    }

    if (/^[-*]\s+/.test(line.trim())) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*]\s+/, ""));
        i += 1;
      }
      blocks.push(
        <ul key={`ul-${i}`} className="sd-md-list">
          {items.map((item, idx) => (
            <li key={`li-${i}-${idx}`}>
              <Text>{renderInline(item, `li-${i}-${idx}`)}</Text>
            </li>
          ))}
        </ul>,
      );
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith("```") &&
      !/^#{1,4}\s+/.test(lines[i]) &&
      !lines[i].startsWith("> ") &&
      !/^[-*]\s+/.test(lines[i].trim())
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push(
      <Text key={`p-${i}`} className="sd-md-para">
        {renderInline(paraLines.join(" "), `p-${i}`).map((node, idx) => (
          <Fragment key={idx}>{node}</Fragment>
        ))}
      </Text>,
    );
  }

  return <div className="sd-md-prose">{blocks}</div>;
}
