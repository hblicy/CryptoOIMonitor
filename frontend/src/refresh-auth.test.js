import { describe, expect, it, vi } from "vitest";

import { manualRefreshRequestOptions, readManualRefreshResponse } from "./App";
import viteConfig from "../vite.config.js";

describe("manual refresh authentication", () => {
  it("proxies API calls to the local backend in Vite development mode", () => {
    expect(viteConfig.server?.proxy?.["/api"]).toBe("http://127.0.0.1:8766");
  });

  it("clears a rejected token even when the response body is HTML", async () => {
    const storage = { removeItem: vi.fn() };
    const response = new Response("<h1>Forbidden</h1>", {
      status: 403,
      headers: { "content-type": "text/html" },
    });
    await expect(readManualRefreshResponse(response, storage)).rejects.toThrow("手动刷新未授权");
    expect(storage.removeItem).toHaveBeenCalledWith("crypto-oi-monitor-manual-refresh-token");
  });

  it("sends the operator token only in the refresh request header", () => {
    expect(manualRefreshRequestOptions("test-token")).toEqual({
      method: "POST",
      headers: { "X-Manual-Refresh-Token": "test-token" },
    });
  });
});
