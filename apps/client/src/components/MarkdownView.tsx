import { MarkdownRenderer } from "../ui/MarkdownRenderer";

export function MarkdownView({ content, compact }: { content: string; compact?: boolean }) {
  return <MarkdownRenderer content={content} compact={compact} />;
}
