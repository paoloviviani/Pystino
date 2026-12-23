import { readError, request } from "./api";

export interface SpeechModel {
  id: string;
  display_name?: string | null;
}

export interface SpeechVoice {
  id: string;
  name?: string | null;
}

export interface SpeechVoices {
  voices: SpeechVoice[];
  default_voice: string | null;
}

export interface SpeechRequestInput {
  model: string;
  input: string;
  /** Left out for the provider's default. */
  voice?: string;
  speed: number;
  response_format: "mp3" | "wav";
}

export interface SynthesizedAudio {
  blob: Blob;
  filename: string;
  contentType: string;
}

export async function speechModels(): Promise<SpeechModel[]> {
  const answer = await request<{ data: SpeechModel[] }>("/api/admin/speech/models");
  return answer.data;
}

export async function speechVoices(model: string): Promise<SpeechVoices> {
  return request<SpeechVoices>(`/api/admin/speech/voices?model=${encodeURIComponent(model)}`);
}

function filenameFrom(header: string | null, format: string): string {
  const match = /filename="?([^";]+)"?/i.exec(header ?? "");
  return match?.[1] || `speech.${format}`;
}

/** Synthesize and keep the response as a file; unlike `request`, this does not parse JSON. */
export async function synthesizeSpeech(
  input: SpeechRequestInput,
): Promise<SynthesizedAudio> {
  const response = await fetch("/api/admin/speech", {
    method: "POST",
    credentials: "same-origin",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!response.ok) throw await readError(response);
  const blob = await response.blob();
  const contentType = response.headers.get("content-type") || blob.type;
  return {
    blob,
    filename: filenameFrom(response.headers.get("content-disposition"), input.response_format),
    contentType,
  };
}
