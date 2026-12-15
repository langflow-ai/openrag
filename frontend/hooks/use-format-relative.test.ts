import { renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "@/components/i18n-provider";
import en from "@/messages/en";
import { useFormatRelative } from "./use-format-relative";

const NOW = new Date("2026-01-10T12:00:00Z").getTime();

function setup() {
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(I18nProvider, {
      locale: "en",
      messages: en,
      enabledLocales: ["en"],
      timeZone: "UTC",
      children,
    });
  return renderHook(() => useFormatRelative(), { wrapper }).result.current;
}

const ago = (ms: number) => new Date(NOW - ms).toISOString();

describe("useFormatRelative", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    [null, "—"],
    ["not a date", "Unknown time"],
    [ago(10_000), "just now"],
    [ago(50_000), "50s ago"],
    [ago(5 * 60_000), "5m ago"],
    [ago(2 * 3_600_000), "2h ago"],
    [ago(3 * 86_400_000), "3d ago"],
    [String(Math.floor((NOW - 5 * 60_000) / 1000)), "5m ago"],
  ])("formats %s as %s", (value, expected) => {
    expect(setup()(value)).toBe(expected);
  });
});
