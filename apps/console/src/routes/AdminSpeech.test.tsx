import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AdminSpeech } from "./AdminSpeech";
import { speechModels, speechVoices, synthesizeSpeech } from "../lib/speech";

vi.mock("../lib/speech", () => ({
  speechModels: vi.fn(),
  speechVoices: vi.fn(),
  synthesizeSpeech: vi.fn(),
}));

const modelsMock = vi.mocked(speechModels);
const voicesMock = vi.mocked(speechVoices);
const synthesizeMock = vi.mocked(synthesizeSpeech);

beforeEach(() => {
  vi.clearAllMocks();
  modelsMock.mockResolvedValue([{ id: "kokoro", display_name: "Kokoro" }]);
  voicesMock.mockResolvedValue({
    voices: [
      { id: "af_bella", name: null },
      { id: "af_heart", name: "Heart" },
    ],
    default_voice: "af_heart",
  });
  synthesizeMock.mockResolvedValue({
    blob: new Blob(["audio"], { type: "audio/mpeg" }),
    filename: "speech.mp3",
    contentType: "audio/mpeg",
  });
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: vi.fn(() => "blob:speech"),
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: vi.fn(),
  });
});

function renderSpeech() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AdminSpeech />
    </QueryClientProvider>,
  );
}

describe("AdminSpeech", () => {
  it("sends text, voice and speed and shows a playable downloadable file", async () => {
    const user = userEvent.setup({ delay: null });
    renderSpeech();

    const text = await screen.findByLabelText("Text to speak");
    await user.type(text, "Hello Kokoro");
    const speed = await screen.findByLabelText("Speaking speed");
    await user.clear(speed);
    await user.type(speed, "1.5");
    const submit = screen.getByRole("button", { name: "Synthesize speech" });
    await waitFor(() => expect(submit).toBeEnabled());
    await user.click(submit);

    await waitFor(() =>
      expect(synthesizeMock).toHaveBeenCalledWith({
        model: "kokoro",
        input: "Hello Kokoro",
        voice: "af_heart",
        speed: 1.5,
        response_format: "mp3",
      }),
    );
    expect(await screen.findByTestId("speech-result")).toBeInTheDocument();
    expect(screen.getByLabelText("Generated speech audio")).toHaveAttribute("src", "blob:speech");
    const download = screen.getByTestId("speech-download");
    expect(download).toHaveAttribute("href", "blob:speech");
    expect(download).toHaveAttribute("download", "speech.mp3");
  });

  it("keeps the action disabled outside the allowed speed range", async () => {
    const user = userEvent.setup({ delay: null });
    renderSpeech();
    await screen.findByLabelText("Text to speak");
    await user.type(screen.getByLabelText("Text to speak"), "Hello");
    const speed = screen.getByLabelText("Speaking speed");
    await user.clear(speed);
    await user.type(speed, "0");

    expect(screen.getByText("Speaking speed must be between 0.25 and 4.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Synthesize speech" })).toBeDisabled();
    expect(synthesizeMock).not.toHaveBeenCalled();
  });

  async function typeAndSubmit(user: ReturnType<typeof userEvent.setup>) {
    await user.type(await screen.findByLabelText("Text to speak"), "Hello");
    const submit = screen.getByRole("button", { name: "Synthesize speech" });
    await waitFor(() => expect(submit).toBeEnabled());
    await user.click(submit);
    await waitFor(() => expect(synthesizeMock).toHaveBeenCalledTimes(1));
    return synthesizeMock.mock.calls[0]?.[0];
  }

  it("sends no voice when the provider has no list and the field is left empty", async () => {
    voicesMock.mockResolvedValue({ voices: [], default_voice: null });
    const user = userEvent.setup({ delay: null });
    renderSpeech();

    expect(await screen.findByLabelText("Voice ID")).toHaveValue("");
    expect(screen.getByText("Leave empty for the provider's default.")).toBeInTheDocument();
    expect(await typeAndSubmit(user)).not.toHaveProperty("voice");
  });

  it("does not send the previous model's voice after the model changes", async () => {
    modelsMock.mockResolvedValue([{ id: "first" }, { id: "second" }]);
    voicesMock.mockImplementation(async (model) =>
      model === "first"
        ? { voices: [{ id: "a" }, { id: "b" }], default_voice: null }
        : { voices: [], default_voice: null },
    );
    const user = userEvent.setup({ delay: null });
    renderSpeech();

    await user.selectOptions(await screen.findByLabelText("Voice"), "b");
    await user.selectOptions(screen.getByLabelText("Speech model"), "second");

    expect(await screen.findByLabelText("Voice ID")).toHaveValue("");
    expect(await typeAndSubmit(user)).not.toHaveProperty("voice");
  });
});
