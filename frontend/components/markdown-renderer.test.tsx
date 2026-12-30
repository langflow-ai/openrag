import { describe, expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { MarkdownRenderer } from "./markdown-renderer";

describe("MarkdownRenderer", () => {
  it.each([
    ["</p>", "The service listens on port 8000."],
    ["</div>", "The answer is 42."],
    ["<p>Intro</p>", "The service listens on port 8000."],
    [
      "<details><summary>Logs</summary></details>",
      "Restart the backend afterwards.",
    ],
  ])("preserves trailing text after %s", (html, trailingText) => {
    const { container } = renderWithProviders(
      <MarkdownRenderer chatMessage={`${html} ${trailingText}`} />,
    );

    expect(container).toHaveTextContent(trailingText);
  });

  it("preserves backticks and trailing text after a stray closing tag", () => {
    const { container } = renderWithProviders(
      <MarkdownRenderer chatMessage={"</p> Then run `make dev`."} />,
    );

    expect(container).toHaveTextContent("Then run `make dev`.");
  });

  it.each([
    ["<thinking>", "<answer>"],
    ["<context>", "<question>"],
    ["<table>", "<tr>"],
  ])("keeps rendering after %s and %s separated by a blank line", (first, second) => {
    renderWithProviders(
      <MarkdownRenderer
        chatMessage={`${first} \n\n${second}\n\n**Still rendering**`}
      />,
    );

    expect(screen.getByText("Still rendering")).toBeInTheDocument();
  });

  it("renders multiline raw HTML separated by blank lines without throwing", () => {
    renderWithProviders(
      <MarkdownRenderer chatMessage={"<div>\nhello\n\nworld\n</div>"} />,
    );

    expect(screen.getByText("hello")).toBeInTheDocument();
    expect(screen.getByText("world")).toBeInTheDocument();
  });

  it("preserves trailing text after multiline raw HTML blocks", () => {
    renderWithProviders(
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
