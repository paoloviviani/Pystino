import {
  Badge,
  Button,
  Card,
  Checkbox,
  Disclosure,
  FieldGroup,
  Input,
  Notice,
  Radio,
  Select,
  Spinner,
  Switch,
} from "@llmp/ui";
import { useEffect, useId, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";

import { FIELD_LABEL, FORM, MUTED, PAGE } from "../lib/layout";
import {
  DEFAULT_READER,
  EXTRACT_LEVELS,
  FILETYPES,
  KINDS,
  MODEL_TYPES,
  RULE_MODES,
  conditionHint,
  conditionKeys,
  conditionLabel,
  filetypeLabel,
  kindHint,
  kindLabel,
  levelHint,
  levelLabel,
  modelTypeLabel,
  ruleBody,
  ruleModeLabel,
  ruleSentence,
  useCheckPipeline,
  usePipelines,
  usePrivacyOptions,
  useSavePipeline,
  type Area,
  type Cond,
} from "../lib/privacy";
import { useOptionalToast } from "../lib/toast";
import type {
  PrivacyAction,
  PrivacyIssue,
  PrivacyKind,
  PrivacyModelType,
  PrivacyOptions,
  PrivacyPipelineInput,
  PrivacyPipelineUpdate,
} from "../lib/types";
import { m } from "../paraglide/messages.js";
import { PageHeader } from "./PageHeader";
import { Tip } from "./Tip";

/**
 * The pipeline editor, one for an administrator and for a user (ADR 0113, 0114).
 *
 * The same object, so the same form; what differs is what is offered. A user's
 * who is fixed to them and `classified` is not offered. Each rule is one sentence,
 * "When [policies] + [conditions] -> [mode]", with the per-type overrides collapsed.
 */

interface DraftRule {
  /** Client-only, for React keys; the saved id is `id`. */
  uid: string;
  id?: string;
  name: string;
  enabled: boolean;
  /** A warning the migration left on a rule it switched off; kept as it came. */
  note: string | null;
  policies: string[];
  match: "all" | "any";
  conditions: Cond[];
  mode: string;
  overrides: Record<string, string>;
  /** Extract rules only. */
  action: PrivacyAction | null;
}

let counter = 0;
const uid = () => `r${++counter}`;

/** Several of a list, ticked. */
function AnyOf<T extends string>({
  options,
  selected,
  onToggle,
  label,
  hint,
  hideLabel = false,
  tip,
}: {
  tip?: string;
  options: { value: T; label: string; disabled?: boolean }[];
  selected: readonly T[];
  onToggle: (value: T) => void;
  label: string;
  hint?: string;
  hideLabel?: boolean;
}) {
  return (
    <FieldGroup label={label} hint={hint} hideLabel={hideLabel} tip={tip && <Tip text={tip} />}>
      <div className="flex flex-wrap gap-2">
        {options.map((o) => (
          <Checkbox
            key={o.value}
            boxed
            label={o.label}
            disabled={o.disabled}
            checked={selected.includes(o.value)}
            onChange={() => onToggle(o.value)}
          />
        ))}
      </div>
    </FieldGroup>
  );
}

function toggled<T>(list: readonly T[], value: T): T[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

/** One of a short list, on one row. */
function OneOf<T extends string>({
  value,
  options,
  onChange,
  label,
  hideLabel = false,
  tip,
}: {
  tip?: string;
  value: T;
  options: { value: T; label: string }[];
  onChange: (value: T) => void;
  label: string;
  hideLabel?: boolean;
}) {
  const name = useId();
  return (
    <FieldGroup label={label} hideLabel={hideLabel} tip={tip && <Tip text={tip} />}>
      <div className="flex flex-wrap gap-x-5 gap-y-2">
        {options.map((o) => (
          <Radio
            key={o.value}
            name={name}
            label={o.label}
            checked={value === o.value}
            onChange={() => onChange(o.value)}
          />
        ))}
      </div>
    </FieldGroup>
  );
}

// -- conditions ----------------------------------------------------------------

function ConditionsEditor({
  kind,
  conditions,
  match,
  onChange,
  onMatch,
  own,
  classifiers,
  warnNameOnly,
}: {
  kind: PrivacyKind;
  conditions: Cond[];
  match: "all" | "any";
  onChange: (next: Cond[]) => void;
  onMatch: (next: "all" | "any") => void;
  /** A user's own editor: no `classified`. */
  own: boolean;
  classifiers: { id: string; name: string }[];
  warnNameOnly: boolean;
}) {
  // A key may appear once, except `classified`, which names one classifier each.
  const available = conditionKeys(kind, own).filter(
    (k) => k === "classified" || !conditions.some((c) => c.key === k),
  );
  const set = (index: number, patch: Partial<Cond>) =>
    onChange(conditions.map((c, i) => (i === index ? { ...c, ...patch } : c)));
  const flip = (index: number, c: Cond) => (
    <Button
      size="sm"
      aria-label={m["privacy.cond.flip"]({ name: conditionLabel(c.key) })}
      onClick={() => set(index, { negate: !c.negate })}
    >
      {c.key === "filename"
        ? c.negate
          ? m["privacy.cond.not_matches"]()
          : m["privacy.cond.matches"]()
        : c.negate
          ? m["privacy.cond.is_not"]()
          : m["privacy.cond.is"]()}
    </Button>
  );
  return (
    <div className="flex flex-col gap-2">
      <div className={`${FIELD_LABEL} flex flex-wrap items-center gap-x-4 gap-y-2`}>
        <span className="flex items-center gap-2">
          {m["privacy.edit.conditions"]()}
          <Tip text={m["privacy.edit.conditions_tip"]()} />
        </span>
        {conditions.length > 1 && (
          <OneOf
            hideLabel
            label={m["privacy.rule.match"]()}
            value={match}
            options={[
              { value: "all", label: m["privacy.rule.match_all"]() },
              { value: "any", label: m["privacy.rule.match_any"]() },
            ]}
            onChange={onMatch}
          />
        )}
      </div>
      {conditions.map((c, index) => {
        const name = conditionLabel(c.key);
        return (
          <div
            key={`${c.key}-${index}`}
            className="flex flex-wrap items-center gap-2 rounded-lg border border-line-quiet p-2"
          >
            <strong className="text-control font-semibold" title={conditionHint(c.key)}>
              {name}
            </strong>
            {flip(index, c)}
            {c.key === "filetype" && (
              <AnyOf
                hideLabel
                label={name}
                options={FILETYPES.map((v) => ({ value: v, label: filetypeLabel(v) }))}
                selected={c.values}
                onToggle={(v) => set(index, { values: toggled(c.values, v) })}
              />
            )}
            {c.key === "filename" && (
              <div className="min-w-[12rem] flex-1">
                <Input
                  className="font-mono"
                  hideLabel
                  label={m["privacy.cond.glob_label"]()}
                  placeholder={m["privacy.cond.glob_placeholder"]()}
                  value={c.values.join(", ")}
                  onChange={(event) =>
                    set(index, {
                      values: event.target.value
                        .split(",")
                        .map((v) => v.trim())
                        .filter(Boolean),
                    })
                  }
                />
              </div>
            )}
            {c.key === "finds" && (
              <span className="flex items-center gap-2 text-control">
                <span className="w-20">
                  <Input
                    type="number"
                    min={1}
                    max={1000}
                    hideLabel
                    label={m["privacy.cond.finds_count"]()}
                    value={c.count ?? ""}
                    onChange={(event) =>
                      // Empty while it is being retyped; the save sends 1 for it.
                      set(index, {
                        count:
                          event.target.value === ""
                            ? undefined
                            : Math.min(1000, Math.max(1, Math.trunc(Number(event.target.value)) || 1)),
                      })
                    }
                  />
                </span>
                {m["privacy.cond.items"]()}
              </span>
            )}
            {c.key === "classified" && (
              <>
                <div className="min-w-[12rem]">
                  <Select
                    hideLabel
                    label={m["privacy.cond.classified_pick"]()}
                    value={c.values[0] ?? ""}
                    onChange={(event) => set(index, { values: event.target.value ? [event.target.value] : [] })}
                  >
                    <option value="">{m["privacy.cond.choose_classifier"]()}</option>
                    {classifiers.map((x) => (
                      <option key={x.id} value={x.id}>
                        {x.name}
                      </option>
                    ))}
                  </Select>
                </div>
                <Tip text={m["privacy.cond.classified_warning"]()} />
                {classifiers.length === 0 && (
                  <span className={`text-small ${MUTED}`}>
                    {m["privacy.cond.no_classifiers"]()}{" "}
                    <Link to="/admin/privacy/classifiers">{m["privacy.cond.classifiers_link"]()}</Link>
                  </span>
                )}
              </>
            )}
            <Button
              size="sm"
              variant="ghost"
              aria-label={m["privacy.cond.remove"]({ name })}
              onClick={() => onChange(conditions.filter((_, i) => i !== index))}
            >
              ×
            </Button>
          </div>
        );
      })}
      {available.length > 0 && (
        <div className="flex items-center gap-2">
          <div className="min-w-[14rem]">
            <Select
              hideLabel
              label={m["privacy.cond.add"]()}
              value=""
              onChange={(event) => {
                const key = event.target.value;
                if (!key) return;
                onChange([
                  ...conditions,
                  { key, values: [], negate: false, ...(key === "finds" ? { count: 1 } : {}) },
                ]);
              }}
            >
              <option value="">{m["privacy.cond.add_option"]()}</option>
              {available.map((k) => (
                <option key={k} value={k}>
                  {conditionLabel(k)}
                </option>
              ))}
            </Select>
          </div>
          {kind === "extract" && <Tip text={m["privacy.cond.read_hint"]()} />}
        </div>
      )}
      {warnNameOnly && (
        <Notice tone="warn" title={m["privacy.cond.renamed_title"]()}>
          {m["privacy.cond.renamed"]()}
        </Notice>
      )}
    </div>
  );
}

// -- policies, mode and overrides ------------------------------------------------

function PoliciesEditor({
  kind,
  rule,
  onChange,
  options,
}: {
  kind: PrivacyKind;
  rule: DraftRule;
  onChange: (patch: Partial<DraftRule>) => void;
  options: PrivacyOptions;
}) {
  const policies = [...options.policies, ...options.own_policies];
  const nameOf = (id: string) => policies.find((p) => p.id === id)?.name ?? "?";
  const free = policies.filter((p) => !rule.policies.includes(p.id));
  const overrides = Object.entries(rule.overrides);
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-1">
        <div className={`${FIELD_LABEL} flex items-center gap-2`}>
          {m["privacy.rule.policies"]()}
          <Tip text={m["privacy.rule.policies_tip"]()} />
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {rule.policies.map((id) => (
            <span key={id} className="flex items-center gap-1.5 rounded-md border border-line px-2 py-1.5 text-control">
              {nameOf(id)}
              <button
                type="button"
                className="cursor-pointer"
                aria-label={m["privacy.rule.remove_policy"]({ name: nameOf(id) })}
                onClick={() => onChange({ policies: rule.policies.filter((p) => p !== id) })}
              >
                ×
              </button>
            </span>
          ))}
          {free.length > 0 && (
            <div className="min-w-[14rem]">
              <Select
                hideLabel
                label={m["privacy.rule.add_policy"]()}
                value=""
                onChange={(event) =>
                  event.target.value && onChange({ policies: [...rule.policies, event.target.value] })
                }
              >
                <option value="">{m["privacy.rule.add_policy"]()}</option>
                {free.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </Select>
            </div>
          )}
          {policies.length === 0 && (
            <span className={`text-small ${MUTED}`}>{m["privacy.rule.no_policies_available"]()}</span>
          )}
          {kind === "content" &&
            rule.policies.length === 0 &&
            policies.length > 0 &&
            // A block, or a recording under a condition, needs no policy to look for.
            rule.mode !== "block" &&
            !(rule.mode === "detect_only" && rule.conditions.length > 0) && (
            <span className={`text-small ${MUTED}`}>{m["privacy.rule.no_policies"]()}</span>
          )}
        </div>
      </div>
      <div className="max-w-xs">
        <Select
          label={m["privacy.rule.mode"]()}
          tip={<Tip text={m["privacy.rule.mode_tip"]()} />}
          value={rule.mode}
          onChange={(event) => onChange({ mode: event.target.value })}
        >
          {RULE_MODES.filter((mode) => kind === "content" || mode !== "block").map((mode) => (
            <option key={mode} value={mode}>
              {ruleModeLabel(mode)}
            </option>
          ))}
        </Select>
      </div>
      <Disclosure
        summary={`${m["privacy.rule.overrides"]()}${overrides.length > 0 ? ` (${overrides.length})` : ""}`}
        defaultOpen={overrides.length > 0}
      >
        <span className="text-small text-ink-faint">{m["privacy.rule.overrides_tip"]()}</span>
        {overrides.map(([type, mode]) => (
          <div key={type} className="flex flex-wrap items-center gap-2">
            <code className="font-mono text-control">{type}</code>
            <div className="min-w-[14rem]">
              <Select
                hideLabel
                label={m["privacy.rule.override_mode"]({ type })}
                value={mode}
                onChange={(event) =>
                  onChange({ overrides: { ...rule.overrides, [type]: event.target.value } })
                }
              >
                {RULE_MODES.filter((x) => kind === "content" || x !== "block").map((x) => (
                  <option key={x} value={x}>
                    {ruleModeLabel(x)}
                  </option>
                ))}
              </Select>
            </div>
            <Button
              size="sm"
              variant="ghost"
              aria-label={m["privacy.rule.override_remove"]({ type })}
              onClick={() => {
                const next = { ...rule.overrides };
                delete next[type];
                onChange({ overrides: next });
              }}
            >
              ×
            </Button>
          </div>
        ))}
        <OverrideAdd onAdd={(type) => onChange({ overrides: { ...rule.overrides, [type]: "redact" } })} />
      </Disclosure>
    </div>
  );
}

function OverrideAdd({ onAdd }: { onAdd: (type: string) => void }) {
  const [type, setType] = useState("");
  return (
    <div className="flex items-center gap-2">
      <div className="w-56">
        <Input
          className="font-mono"
          hideLabel
          label={m["privacy.rule.override_type"]()}
          placeholder={m["privacy.rule.override_placeholder"]()}
          value={type}
          onChange={(event) => setType(event.target.value)}
        />
      </div>
      <Button
        size="sm"
        disabled={!type.trim()}
        onClick={() => {
          onAdd(type.trim().toUpperCase().replace(/[^A-Z0-9_]+/g, "_"));
          setType("");
        }}
      >
        {m["privacy.rule.override_add"]()}
      </Button>
    </div>
  );
}

function ExtractActionEditor({
  action,
  onChange,
  options,
  prefix,
}: {
  action: PrivacyAction;
  onChange: (next: PrivacyAction) => void;
  options: PrivacyOptions;
  prefix: string;
}) {
  return (
    <div className="flex flex-col gap-3">
      <FieldGroup label={m["privacy.rule.extract_action"]()}>
        {EXTRACT_LEVELS.map((level) => (
          <Radio
            key={level}
            boxed
            name={`${prefix}-level`}
            label={levelLabel(level)}
            hint={levelHint(level)}
            checked={action.level === level}
            onChange={() =>
              onChange({
                level,
                // Kept while another level is picked; `sentAction` leaves it out of what is sent.
                reader: action.reader ?? (level === "extract_with" ? DEFAULT_READER : undefined),
              })
            }
          />
        ))}
      </FieldGroup>
      {action.level === "extract_with" && (
        <div className="flex flex-col gap-1">
          <OneOf
            tip={m["privacy.edit.reader_tip"]()}
            label={m["privacy.edit.reader"]()}
            value={action.reader ?? DEFAULT_READER}
            options={options.readers.map((r) => ({ value: r.id, label: r.name }))}
            onChange={(reader) => onChange({ level: "extract_with", reader })}
          />
          {options.readers.length === 0 && (
            <span className={`text-small ${MUTED}`}>{m["privacy.edit.no_readers"]()}</span>
          )}
        </div>
      )}
    </div>
  );
}

// -- the page ------------------------------------------------------------------

type WhoMode = "all" | "users" | "groups" | "keys";

/** What belongs to one kind of pipeline, set aside while another kind is picked. */
interface KindDraft {
  rules: DraftRule[];
  providers: string[];
  models: string[];
  modelTypes: PrivacyModelType[];
  open: string | null;
}

const EMPTY_DRAFT: KindDraft = { rules: [], providers: [], models: [], modelTypes: [], open: null };

/** A reader belongs to `extract_with` only. */
function sentAction(action: PrivacyAction): PrivacyAction {
  if (action.level === "extract_with") return action;
  const { reader: _reader, ...rest } = action;
  return rest;
}

/** An update body: the create body without the kind, which the gateway refuses to change. */
function updateBody(body: PrivacyPipelineInput): PrivacyPipelineUpdate {
  const { kind: _kind, ...rest } = body;
  return rest;
}

function newRule(index: number, kind: PrivacyKind): DraftRule {
  return {
    uid: uid(),
    name: m["privacy.edit.rule_default_name"]({ number: String(index + 1) }),
    enabled: true,
    note: null,
    policies: [],
    match: "all",
    conditions: [],
    mode: kind === "content" ? "anonymise_restore" : "off",
    overrides: {},
    action: kind === "extract" ? { level: "default" } : null,
  };
}

export function PipelineEditorPage({ area }: { area: Area }) {
  const own = area === "me";
  const params = useParams();
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const toast = useOptionalToast();
  const back = own ? "/privacy" : "/admin/privacy";
  const id = params.id === "new" ? undefined : params.id;

  const pipelines = usePipelines(area);
  const options = usePrivacyOptions(area);
  const save = useSavePipeline(area);
  const check = useCheckPipeline(area);
  const existing = pipelines.data?.items.find((p) => p.id === id) ?? null;

  const initialKind = (KINDS.find((k) => k === search.get("kind")) ?? "content") as PrivacyKind;
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [kind, setKind] = useState<PrivacyKind>(initialKind);
  const [enabled, setEnabled] = useState(true);
  const [whoMode, setWhoMode] = useState<WhoMode>("all");
  // One choice per mode, and one set of rules per kind: an arrow key moves a radio, so
  // passing over another choice must not lose what was made under this one.
  const [whoByMode, setWhoByMode] = useState<Partial<Record<WhoMode, string[]>>>({});
  const [parked, setParked] = useState<Partial<Record<PrivacyKind, KindDraft>>>({});
  const whoIds = useMemo(() => whoByMode[whoMode] ?? [], [whoByMode, whoMode]);
  const setWhoIds = (ids: string[]) => setWhoByMode({ ...whoByMode, [whoMode]: ids });
  const [targetMode, setTargetMode] = useState<"all" | "only" | "except">("all");
  const [providers, setProviders] = useState<string[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [modelTypes, setModelTypes] = useState<PrivacyModelType[]>([]);
  const [rules, setRules] = useState<DraftRule[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<PrivacyIssue[]>([]);
  const [saved, setSaved] = useState(false);

  // Keyed seeding, as the other editors do: without it the fields keep the
  // previous pipeline's values when the list resolves.
  if (existing && loadedFor !== existing.id) {
    setLoadedFor(existing.id);
    setName(existing.name);
    setKind(existing.kind as PrivacyKind);
    setEnabled(existing.enabled);
    setWhoMode(existing.who.mode);
    setWhoByMode({ [existing.who.mode]: [...existing.who.ids] });
    setParked({});
    setTargetMode(existing.target.mode);
    setProviders([...existing.target.providers]);
    setModels([...existing.target.models]);
    setModelTypes([...(existing.target.model_types ?? [])]);
    setRules(
      existing.rules.map((r) => {
        const body = ruleBody(r);
        return {
          uid: uid(),
          id: body.id ?? undefined,
          name: body.name,
          enabled: body.enabled ?? true,
          note: body.note ?? null,
          policies: [...(body.policies ?? [])],
          match: (body.match ?? "all") as "all" | "any",
          conditions: (body.conditions ?? []).map((c) => ({
            key: c.key,
            values: c.values ?? [],
            negate: c.negate ?? false,
            ...(c.key === "finds" ? { count: c.count ?? 1 } : {}),
          })),
          mode: body.mode ?? "off",
          overrides: { ...(body.overrides ?? {}) },
          action: body.action ?? null,
        };
      }),
    );
  }

  const body: PrivacyPipelineInput = useMemo(
    () => ({
      kind,
      name,
      enabled,
      who: { mode: whoMode, ids: whoMode === "all" ? [] : whoIds },
      target: {
        mode: targetMode,
        providers: targetMode === "all" ? [] : providers,
        models: targetMode === "all" ? [] : models,
        model_types: kind === "content" ? modelTypes : [],
      },
      rules: rules.map((r) => ({
        ...(r.id ? { id: r.id } : {}),
        name: r.name,
        enabled: r.enabled,
        note: r.note,
        // A read rule redacts nothing: it chooses a reader or blocks.
        policies: kind === "extract" ? [] : r.policies,
        match: r.match,
        mode: kind === "extract" ? "off" : r.mode,
        overrides: kind === "extract" ? {} : r.overrides,
        conditions: r.conditions.map((c) => ({
          key: c.key,
          values: c.values,
          negate: c.negate,
          ...(c.key === "finds" ? { count: c.count ?? 1 } : {}),
        })),
        ...(r.action ? { action: sentAction(r.action) } : {}),
      })),
    }),
    [kind, name, enabled, whoMode, whoIds, targetMode, providers, models, modelTypes, rules],
  );

  // The warnings are asked for as the pipeline is written, never to block saving.
  const signature = JSON.stringify(body);
  const { mutate: runCheck } = check;
  useEffect(() => {
    if (!name.trim()) return;
    const timer = setTimeout(
      () =>
        runCheck(body, {
          onSuccess: (result) =>
            setWarnings(
              result.error
                ? [{ code: "error", message: result.error, rule_id: null, rule_name: null }]
                : result.issues,
            ),
        }),
      500,
    );
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [signature]);

  if (id && pipelines.isPending) {
    return (
      <div className={PAGE}>
        <Spinner label={m["privacy.loading"]()} />
      </div>
    );
  }
  if (id && !existing) {
    return (
      <div className={PAGE}>
        <Notice tone="danger" title={m["privacy.edit.missing"]()}>
          <a href={back}>{m["privacy.edit.back"]()}</a>
        </Notice>
      </div>
    );
  }
  const opts = options.data;
  if (!opts) {
    return (
      <div className={PAGE}>
        {options.error ? (
          <Notice tone="danger" title={m["privacy.load_error"]()}>
            {/* i18n: server text, the API's own message. */}
            {options.error instanceof Error ? options.error.message : m["privacy.unknown_error"]()}
          </Notice>
        ) : (
          <Spinner label={m["privacy.loading"]()} />
        )}
      </div>
    );
  }

  const targetModels = opts.models.filter((x) =>
    kind === "extract"
      ? x.kind === "ocr"
      : modelTypes.length
        ? modelTypes.includes(x.kind as PrivacyModelType)
        : x.kind === "chat" || x.kind === "embedding" || x.kind === "rerank",
  );
  const whoOptions =
    whoMode === "users" ? opts.users : whoMode === "groups" ? opts.groups : whoMode === "keys" ? opts.keys : [];
  const classifierList = opts.classifiers;

  const changeKind = (next: PrivacyKind) => {
    setParked({ ...parked, [kind]: { rules, providers, models, modelTypes, open } });
    const draft = parked[next] ?? EMPTY_DRAFT;
    setKind(next);
    setRules(draft.rules);
    setProviders(draft.providers);
    setModels(draft.models);
    setModelTypes(draft.modelTypes);
    setOpen(draft.open);
  };
  const patchRule = (u: string, patch: Partial<DraftRule>) =>
    setRules(rules.map((r) => (r.uid === u ? { ...r, ...patch } : r)));
  const moveRule = (index: number, delta: -1 | 1) => {
    const to = index + delta;
    if (to < 0 || to >= rules.length) return;
    const next = [...rules];
    [next[index], next[to]] = [next[to]!, next[index]!];
    setRules(next);
  };
  const labels: Record<string, string> = {};
  for (const p of [...opts.policies, ...opts.own_policies, ...opts.classifiers]) labels[p.id] = p.name;

  // The kind is fixed once saved: only a new pipeline sends it.
  const submit = () =>
    save.mutate(
      { id, body: existing ? updateBody(body) : body },
      {
        onSuccess: () => {
          setSaved(true);
          toast?.add({ title: m["privacy.edit.saved"](), type: "success" });
          navigate(back);
        },
        onError: (error: Error) =>
          toast?.add({
            title: m["privacy.save_error"](),
            // i18n: server text, the gateway's own error message.
            description: error.message,
            type: "error",
          }),
      },
    );

  return (
    <div className={PAGE}>
      <PageHeader
        title={name.trim() || (own ? m["privacy.edit.title_new_own"]() : m["privacy.edit.title_new"]())}
        subtitle={kindHint(kind)}
        actions={saved ? <Badge tone="ok">{m["privacy.edit.saved"]()}</Badge> : undefined}
      />
      {save.error && (
        <Notice tone="danger" title={m["privacy.save_error"]()}>
          {/* i18n: server text, the gateway's own error message. */}
          {save.error.message}
        </Notice>
      )}
      <Card>
        <div className={FORM}>
          <Input
            label={m["privacy.edit.name"]()}
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
          {existing ? (
            <div className="flex flex-col gap-1">
              <div className={`${FIELD_LABEL} flex items-center gap-2`}>
                {m["privacy.edit.kind"]()}
                <Tip text={m["privacy.edit.kind_fixed"]()} />
              </div>
              <div className="text-control">{kindLabel(kind)}</div>
            </div>
          ) : (
            <OneOf
              label={m["privacy.edit.kind"]()}
              value={kind}
              options={KINDS.map((k) => ({ value: k, label: kindLabel(k) }))}
              onChange={changeKind}
            />
          )}
          {own ? (
            <div className="flex flex-col gap-1">
              <div className={`${FIELD_LABEL} flex items-center gap-2`}>
                {m["privacy.edit.who"]()}
                <Tip text={m["privacy.edit.who_tip_own"]()} />
              </div>
              <div className="text-control">{m["privacy.scope.me"]()}</div>
            </div>
          ) : (
            <div className="flex flex-col gap-2">
              <OneOf
                tip={m["privacy.edit.who_tip"]()}
                label={m["privacy.edit.who"]()}
                value={whoMode}
                options={[
                  { value: "all", label: m["privacy.who.all"]() },
                  { value: "users", label: m["privacy.who.users"]() },
                  { value: "groups", label: m["privacy.who.groups"]() },
                  { value: "keys", label: m["privacy.who.keys"]() },
                ]}
                onChange={setWhoMode}
              />
              {whoMode !== "all" && (
                <AnyOf
                  hideLabel
                  label={m["privacy.edit.who"]()}
                  options={whoOptions.map((o) => ({ value: o.id, label: o.name }))}
                  selected={whoIds}
                  onToggle={(v) => setWhoIds(toggled(whoIds, v))}
                />
              )}
            </div>
          )}
          <div className="flex flex-col gap-2">
            <OneOf
              tip={kind === "extract" ? m["privacy.edit.target_tip_read"]() : m["privacy.edit.target_tip"]()}
              label={m["privacy.edit.target"]()}
              value={targetMode}
              options={[
                { value: "all", label: m["privacy.target.all"]() },
                { value: "only", label: m["privacy.target.only"]() },
                { value: "except", label: m["privacy.target.except"]() },
              ]}
              onChange={setTargetMode}
            />
            {targetMode !== "all" && (
              <>
                <AnyOf
                  label={m["privacy.edit.providers"]()}
                  options={opts.providers.map((p) => ({ value: p.id, label: p.name }))}
                  selected={providers}
                  onToggle={(v) => setProviders(toggled(providers, v))}
                />
                <AnyOf
                  label={m["privacy.edit.models"]()}
                  options={targetModels.map((x) => ({
                    value: x.id,
                    label: `${x.provider ?? ""} / ${x.name}`,
                  }))}
                  selected={models}
                  onToggle={(v) => setModels(toggled(models, v))}
                />
              </>
            )}
          </div>
          {kind === "content" && (
            <AnyOf
              tip={m["privacy.edit.model_type_tip"]()}
              label={m["privacy.edit.model_type"]()}
              hint={modelTypes.length === 0 ? m["privacy.edit.model_type_any"]() : undefined}
              options={MODEL_TYPES.map((t) => ({ value: t, label: modelTypeLabel(t) }))}
              selected={modelTypes}
              onToggle={(v) => setModelTypes(toggled(modelTypes, v))}
            />
          )}
          <div className="flex items-center gap-2 text-control">
            <Switch label={m["privacy.edit.enabled"]()} checked={enabled} onChange={setEnabled} />
            <span aria-hidden>
              {m["privacy.edit.enabled"]()}: {enabled ? m["privacy.row.on"]() : m["privacy.row.off"]()}
            </span>
          </div>
        </div>
      </Card>

      <section className="flex flex-col gap-2" aria-label={m["privacy.edit.rules"]()}>
        <div className="flex flex-wrap items-baseline gap-2">
          <h2 className="m-0 text-heading font-semibold">{m["privacy.edit.rules"]()}</h2>
        </div>
        <p className="m-0 max-w-[75ch] text-small text-ink-faint">{m["privacy.edit.first_match_tip"]()}</p>
        <ol className="m-0 flex list-none flex-col gap-2 p-0">
          {rules.map((rule, index) => {
            const isOpen = open === rule.uid;
            const nameOnly =
              kind === "extract" &&
              rule.conditions.length > 0 &&
              rule.conditions.every((c) => c.key === "filename" || c.key === "filetype") &&
              (rule.action?.level ?? "default") !== "default";
            return (
              <li key={rule.uid} className="rounded-lg border border-line bg-surface p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className={`w-5 text-right text-small ${MUTED}`} aria-hidden="true">
                    {index + 1}
                  </span>
                  <span className="min-w-48 flex-1">
                    <strong className="text-control font-semibold">{rule.name}</strong>
                    <span className={`block text-control ${MUTED}`}>
                      {ruleSentence(kind, rule, labels)}
                    </span>
                    {rule.note && (
                      <span className="mt-1 flex flex-wrap items-center gap-2 text-dense">
                        <Badge tone="warn">{m["privacy.rule.note_badge"]()}</Badge>
                        {/* i18n: server text, left by the migration on this rule. */}
                        {rule.note}
                      </span>
                    )}
                  </span>
                  <div className="ml-auto flex items-center gap-2">
                    <Button
                      size="sm"
                      aria-label={m["privacy.row.up"]({ name: rule.name })}
                      disabled={index === 0}
                      onClick={() => moveRule(index, -1)}
                    >
                      ↑
                    </Button>
                    <Button
                      size="sm"
                      aria-label={m["privacy.row.down"]({ name: rule.name })}
                      disabled={index === rules.length - 1}
                      onClick={() => moveRule(index, 1)}
                    >
                      ↓
                    </Button>
                    <Button size="sm" onClick={() => setOpen(isOpen ? null : rule.uid)}>
                      {isOpen ? m["privacy.edit.close"]() : m["privacy.row.edit"]()}
                    </Button>
                    <Button
                      size="sm"
                      tone="danger"
                      aria-label={m["privacy.edit.delete_rule"]({ name: rule.name })}
                      onClick={() => setRules(rules.filter((r) => r.uid !== rule.uid))}
                    >
                      {m["privacy.row.delete"]()}
                    </Button>
                  </div>
                </div>
                {isOpen && (
                  <div className="mt-3 flex flex-col gap-3 border-t border-line-quiet pt-3">
                    <Input
                      label={m["privacy.edit.rule_name"]()}
                      value={rule.name}
                      onChange={(event) => patchRule(rule.uid, { name: event.target.value })}
                    />
                    {rule.note && (
                      <Notice tone="warn" title={m["privacy.rule.note_title"]()}>
                        {/* i18n: server text, left by the migration on this rule. */}
                        {rule.note}
                      </Notice>
                    )}
                    {kind === "content" && (
                      <PoliciesEditor
                        kind={kind}
                        rule={rule}
                        onChange={(patch) => patchRule(rule.uid, patch)}
                        options={opts}
                      />
                    )}
                    <ConditionsEditor
                      kind={kind}
                      conditions={rule.conditions}
                      match={rule.match}
                      onChange={(conditions) => patchRule(rule.uid, { conditions })}
                      onMatch={(match) => patchRule(rule.uid, { match })}
                      own={own}
                      classifiers={classifierList}
                      warnNameOnly={nameOnly}
                    />
                    {kind === "extract" && rule.action && (
                      <>
                        <ExtractActionEditor
                          action={rule.action}
                          onChange={(action) => patchRule(rule.uid, { action })}
                          options={opts}
                          prefix={rule.uid}
                        />
                      </>
                    )}
                    <div className="flex items-center gap-2 text-control">
                      <Switch
                        size="sm"
                        label={m["privacy.edit.rule_enabled"]()}
                        checked={rule.enabled}
                        onChange={(next) => patchRule(rule.uid, { enabled: next })}
                      />
                      <span aria-hidden>
                        {m["privacy.edit.rule_enabled"]()}:{" "}
                        {rule.enabled ? m["privacy.row.on"]() : m["privacy.row.off"]()}
                      </span>
                    </div>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
        <div>
          <Button
            onClick={() => {
              const rule = newRule(rules.length, kind);
              setRules([...rules, rule]);
              setOpen(rule.uid);
            }}
          >
            {m["privacy.edit.add_rule"]()}
          </Button>
        </div>
      </section>

      {warnings.length > 0 && (
        <Notice tone="warn" title={m["privacy.edit.warnings"]()}>
          <ul className="m-0 list-disc pl-5">
            {warnings.map((w, index) => (
              // i18n: server text, the gateway's own warning.
              <li key={`${w.code}-${index}`}>{w.message}</li>
            ))}
          </ul>
        </Notice>
      )}

      {/* Room for the sticky bar, so it never covers the last field of an open rule. */}
      <div aria-hidden className="h-24" />
      <div
        role="region"
        aria-label={m["privacy.edit.savebar"]()}
        className="sticky bottom-0 z-10 flex flex-wrap items-center justify-end gap-2 rounded-lg border border-line bg-surface px-4 py-3 shadow-md"
      >
        <Button onClick={() => navigate(back)}>{m["privacy.edit.back"]()}</Button>
        <Button variant="primary" busy={save.isPending} disabled={!name.trim()} onClick={submit}>
          {existing ? m["privacy.edit.save"]() : m["privacy.edit.create"]()}
        </Button>
      </div>
    </div>
  );
}

/** The route element for an administrator's editor. */
export function AdminPipeline() {
  return <PipelineEditorPage area="admin" />;
}

export function MyPipeline() {
  return <PipelineEditorPage area="me" />;
}

export type { PrivacyOptions };
