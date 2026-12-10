import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import { loadMessages } from "./load-messages";

describe("loadMessages", () => {
  it("returns the locale strings", async () => {
    expect((await loadMessages("fr")).settings.nav.connectors).toBe(
      "Connecteurs",
    );
  });

  it("falls back to English for missing keys", async () => {
    expect((await loadMessages("fr")).userNav.logout).toBe("Logout");
  });

  it("returns en unchanged", async () => {
    expect(await loadMessages("en")).toEqual(en);
  });
});
