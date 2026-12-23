import { Button, Card, Notice, Select, Spinner, buttonClasses } from "@llmp/ui";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { PageHeader } from "../components/PageHeader";
import {
  FORM,
  FORM_ROW,
  PAGE,
  TEXTAREA,
  FIELD,
  FIELD_LABEL,
  MUTED,
} from "../lib/layout";
import { m } from "../paraglide/messages.js";
import {
  speechModels,
  speechVoices,
  synthesizeSpeech,
  type SpeechRequestInput,
  type SpeechVoice,
  type SynthesizedAudio,
} from "../lib/speech";

/** The name and the id, unless the name already starts with the id (a name
 * with its languages, "Amy (en-GB)"). */
function voiceLabel({ id, name }: SpeechVoice): string {
  if (!name) return id;
  return name === id || name.startsWith(`${id} (`) ? name : `${name} (${id})`;
}

/** A speech test in the browser: text, voice and pace in, an audio file out. */
export function AdminSpeech() {
  const models = useQuery({
    queryKey: ["speech", "models"],
    queryFn: speechModels,
    retry: false,
  });
  const [model, setModel] = useState("");
  const [text, setText] = useState("");
  const [voice, setVoice] = useState("");
  const [speed, setSpeed] = useState("1");
  const [format, setFormat] = useState<"mp3" | "wav">("mp3");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [audio, setAudio] = useState<SynthesizedAudio | null>(null);
  const [audioUrl, setAudioUrl] = useState("");

  useEffect(() => {
    if (!model && models.data?.length) setModel(models.data[0]?.id ?? "");
  }, [model, models.data]);

  const voices = useQuery({
    queryKey: ["speech", "voices", model],
    queryFn: () => speechVoices(model),
    enabled: Boolean(model),
    retry: false,
  });

  // With a list, what is sent is always one of its entries; without one, what
  // was typed, or nothing.
  const voiceList = voices.data?.voices ?? [];
  const listed = (id: string | null | undefined) => voiceList.some((entry) => entry.id === id);
  const fallback = listed(voices.data?.default_voice)
    ? (voices.data?.default_voice ?? "")
    : (voiceList[0]?.id ?? "");
  const chosenVoice = voiceList.length ? (listed(voice) ? voice : fallback) : voice.trim();

  useEffect(() => {
    if (!audio) {
      setAudioUrl("");
      return;
    }
    const url = URL.createObjectURL(audio.blob);
    setAudioUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [audio]);

  const speedNumber = Number(speed);
  const speedValid = Number.isFinite(speedNumber) && speedNumber >= 0.25 && speedNumber <= 4;
  const canSubmit = Boolean(
    model && text.trim() && !voices.isPending && speedValid && !busy,
  );

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!canSubmit) return;
    setBusy(true);
    setError(null);
    setAudio(null);
    const input: SpeechRequestInput = {
      model,
      input: text,
      ...(chosenVoice ? { voice: chosenVoice } : {}),
      speed: speedNumber,
      response_format: format,
    };
    try {
      setAudio(await synthesizeSpeech(input));
    } catch (caught: unknown) {
      // i18n: server text — the gateway's own error message.
      setError(caught instanceof Error ? caught.message : m["admin_speech.synthesis_error"]());
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={PAGE}>
      <PageHeader title={m["admin_speech.title"]()} subtitle={m["admin_speech.subtitle"]()} />

      {models.isPending ? <Spinner label={m["admin_speech.loading_models"]()} /> : null}
      {models.isError ? (
        <Notice tone="danger" title={m["admin_speech.models_error"]()}>
          {/* i18n: server text — the API's own error message. */}
          {models.error instanceof Error ? models.error.message : m["admin_speech.synthesis_error"]()}
        </Notice>
      ) : null}
      {models.data?.length === 0 ? (
        <Notice tone="warn">{m["admin_speech.no_models"]()}</Notice>
      ) : null}

      {models.data && models.data.length > 0 ? (
        <Card title={m["admin_speech.form_title"]()} description={m["admin_speech.intro"]()}>
          <form className={FORM} onSubmit={submit} data-testid="speech-form">
            <div className={FIELD}>
              <label className={FIELD_LABEL} htmlFor="speech-text">
                {m["admin_speech.text"]()}
              </label>
              <textarea
                id="speech-text"
                className={TEXTAREA}
                rows={6}
                value={text}
                onChange={(event) => setText(event.target.value)}
                placeholder={m["admin_speech.text_placeholder"]()}
                disabled={busy}
              />
            </div>

            <div className={FORM_ROW}>
              <Select
                label={m["admin_speech.model"]()}
                value={model}
                onChange={(event) => {
                  setModel(event.target.value);
                  // A voice belongs to its model.
                  setVoice("");
                }}
                disabled={busy}
              >
                {models.data.map((entry) => (
                  <option key={entry.id} value={entry.id}>
                    {entry.display_name || entry.id}
                  </option>
                ))}
              </Select>

              {voices.isPending ? (
                <Spinner label={m["admin_speech.voice_loading"]()} />
              ) : voiceList.length > 0 ? (
                <Select
                  label={m["admin_speech.voice"]()}
                  value={chosenVoice}
                  onChange={(event) => setVoice(event.target.value)}
                  disabled={busy}
                >
                  {voiceList.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {voiceLabel(entry)}
                    </option>
                  ))}
                </Select>
              ) : (
                <div className={FIELD}>
                  <label className={FIELD_LABEL} htmlFor="speech-voice">
                    {m["admin_speech.voice_id"]()}
                  </label>
                  <input
                    id="speech-voice"
                    className={TEXTAREA}
                    value={voice}
                    onChange={(event) => setVoice(event.target.value)}
                    disabled={busy}
                  />
                  <p className={MUTED}>{m["admin_speech.voice_empty_hint"]()}</p>
                  {voices.isError ? (
                    <p className={MUTED}>
                      {/* i18n: server text — the API's own error message. */}
                      {voices.error instanceof Error
                        ? voices.error.message
                        : m["admin_speech.voice_unavailable"]()}
                    </p>
                  ) : null}
                </div>
              )}

              <InputSpeed
                value={speed}
                onChange={setSpeed}
                disabled={busy}
                valid={speedValid}
              />
              <Select
                label={m["admin_speech.format"]()}
                value={format}
                onChange={(event) => setFormat(event.target.value as "mp3" | "wav")}
                disabled={busy}
              >
                <option value="mp3">{/* i18n: literal */}MP3</option>
                <option value="wav">{/* i18n: literal */}WAV</option>
              </Select>
            </div>

            {!speedValid ? <Notice tone="warn">{m["admin_speech.speed_invalid"]()}</Notice> : null}
            <div>
              <Button type="submit" variant="primary" busy={busy} disabled={!canSubmit}>
                {busy ? m["admin_speech.working"]() : m["admin_speech.submit"]()}
              </Button>
            </div>
          </form>

          {error ? (
            <Notice tone="danger" title={m["admin_speech.synthesis_error"]()}>
              {error}
            </Notice>
          ) : null}

          {audio && audioUrl ? (
            <section className="flex flex-col gap-3" data-testid="speech-result">
              <h2 className="text-heading font-semibold">{m["admin_speech.result"]()}</h2>
              <audio controls src={audioUrl} aria-label={m["admin_speech.audio_label"]()}>
                {m["admin_speech.audio_label"]()}
              </audio>
              <div>
                <a
                  className={buttonClasses("secondary")}
                  href={audioUrl}
                  download={audio.filename}
                  data-testid="speech-download"
                >
                  {m["admin_speech.download"]({ filename: audio.filename })}
                </a>
              </div>
            </section>
          ) : null}
        </Card>
      ) : null}
    </div>
  );
}

function InputSpeed({
  value,
  onChange,
  disabled,
  valid,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
  valid: boolean;
}) {
  return (
    <div className={FIELD}>
      <label className={FIELD_LABEL} htmlFor="speech-speed">
        {m["admin_speech.speed"]()}
      </label>
      <input
        id="speech-speed"
        className={TEXTAREA}
        type="number"
        min="0.25"
        max="4"
        step="0.05"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled}
        aria-invalid={!valid}
      />
      <p className={MUTED}>{m["admin_speech.speed_hint"]()}</p>
    </div>
  );
}
