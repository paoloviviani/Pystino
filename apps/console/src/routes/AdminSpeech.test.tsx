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
  voicesMock.mockResolvedValue([{ id: "af_heart", name: "Heart" }]);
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
});
