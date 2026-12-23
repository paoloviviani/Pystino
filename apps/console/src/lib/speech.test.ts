import { afterEach, describe, expect, it, vi } from "vitest";

import { speechModels, speechVoices, synthesizeSpeech } from "./speech";

/** `/v1` takes a key or a token only: the screen's session cookie opens `/api`. */
describe("speech requests", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("go to the console's own routes, with the session cookie", async () => {
    const fetch = vi.fn(
      async (_url: string, _init?: RequestInit) =>
        new Response(JSON.stringify({ data: [], voices: [], default_voice: null }), {
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetch);

    await speechModels();
    await speechVoices("openai/tts-1");
    await synthesizeSpeech({ model: "m", input: "hi", speed: 1, response_format: "mp3" });

    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "/api/admin/speech/models",
      "/api/admin/speech/voices?model=openai%2Ftts-1",
      "/api/admin/speech",
    ]);
    expect(fetch.mock.calls.map(([, init]) => init?.credentials)).toEqual([
      "same-origin",
      "same-origin",
      "same-origin",
    ]);
  });
});
