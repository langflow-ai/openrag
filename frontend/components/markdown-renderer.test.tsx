import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MarkdownRenderer } from "./markdown-renderer";

describe("MarkdownRenderer", () => {
  it("renders multiline raw HTML separated by blank lines without throwing", () => {
    render(<MarkdownRenderer chatMessage={"<div>\nhello\n\nworld\n</div>"} />);

    expect(screen.getByText("hello")).toBeInTheDocument();
    expect(screen.getByText("world")).toBeInTheDocument();
  });

  it("preserves trailing text after multiline raw HTML blocks", () => {
    render(
      <MarkdownRenderer
        chatMessage={
          "Line 1\n<div>\n  <span>hello\n  world</span>\n</div>\nLine 2"
        }
      />,
    );

    expect(screen.getByText("Line 1")).toBeInTheDocument();
    expect(screen.getByText(/hello\s+world/)).toBeInTheDocument();
    expect(screen.getByText("Line 2")).toBeInTheDocument();
  });
});
