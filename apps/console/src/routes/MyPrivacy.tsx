import { Badge, Button, Card, Dialog, EmptyState, Input, Notice, Select, Spinner } from "@llmp/ui";
import { useId, useState } from "react";
import { useNavigate } from "react-router";

import { MyPrivacyHeader } from "../components/MyPrivacyHeader";
import { PipelineCard } from "../components/PipelineCard";
import { PrivacyTestBox } from "../components/PrivacyTest";
import { Tip } from "../components/Tip";
import { TypeCombobox } from "../components/TypeCombobox";
import { PolicyTemplatePicker } from "../components/PolicyTemplatePicker";
import { buildUserEntries, skippedNote } from "../lib/policyTemplates";
import { NER_DOCS_URL } from "../components/PolicyFields";
import { KNOWN_ENTITY_TYPES, entityLabel } from "../lib/entities";
import { FORM, MUTED, PAGE, SUBHEADING } from "../lib/layout";
import {
  KINDS,
  kindLabel,
  useDeleteMyPolicy,
  useDeletePipeline,
  useInForce,
  useMyPolicies,
  usePipelines,
  usePrivacyOptions,
  useSaveMyPolicy,
  useSavePipeline,
} from "../lib/privacy";
import type { PrivacyOptions, PrivacyPipeline, UserPolicy, UserPolicyEntry } from "../lib/types";
import { m } from "../paraglide/messages.js";

/**
 * A user's own privacy pipelines and policies (ADR 0113): theirs alone, and they
 * can only add protection. Under the pipelines, the administrator's that already
 * apply to the user (read only).
 *
 * Administrators' rules run first and the first rule to hide a piece of text
 * decides how, so nothing a user adds can loosen theirs. The gateway enforces
 * that; these pages only avoid offering what would be refused.
 */

interface EntryForm {
  /** "mode" is a known type of data, as the API stores it (it carries no mode). */
  kind: "pattern" | "mode";
  name: string;
  regex: string;
}

const EMPTY_ENTRY: EntryForm = { kind: "mode", name: "", regex: "" };

/** The name the gateway will store, to spot a repeat it would refuse. */
function storedName(name: string): string {
  return name.replace(/[^A-Za-z0-9_]+/g, "_").replace(/^_+|_+$/g, "").toUpperCase();
}

/** Why the policy cannot be saved as it stands, or null when it can. */
function whyNot(name: string, entries: EntryForm[]): string | null {
  if (!name.trim()) return m["my_privacy.policy.need_name"]();
  const seen = new Set<string>();
  for (const [index, entry] of entries.entries()) {
    const stored = storedName(entry.name);
    let reason: string | null = null;
    if (entry.kind === "mode" && !stored) reason = m["my_privacy.entry.need_type"]();
    else if (!stored) reason = m["my_privacy.entry.need_name"]();
    else if (entry.kind === "pattern" && !entry.regex) reason = m["my_privacy.entry.need_regex"]();
    else if (seen.has(`${entry.kind} ${stored}`)) reason = m["my_privacy.entry.repeated"]();
    if (reason) {
      return entries.length > 1
        ? m["my_privacy.entry.numbered"]({ number: index + 1, reason })
        : reason;
    }
    seen.add(`${entry.kind} ${stored}`);
  }
  return null;
}

/**
 * The types a user's policy may name. `entity_types` is what the administrator
 * allows (null: anything) and `offered_types` what the redaction service finds
 * now (null: it cannot be asked). A save refuses a type outside either one.
 */
function typeChoices(options: PrivacyOptions | undefined): string[] {
  const allowed = options?.entity_types ?? null;
  const offered = options?.offered_types ?? null;
  if (allowed && offered) {
    const found = new Set(offered.map((t) => t.toUpperCase()));
    return allowed.filter((t) => found.has(t.toUpperCase()));
  }
  return allowed ?? offered ?? KNOWN_ENTITY_TYPES;
}

function PolicyDialog({
  policy,
  initial,
  onClose,
}: {
  /** null: a new policy. */
  policy: UserPolicy | null;
  /** A new policy filled from a template. */
  initial?: { name: string; entries: UserPolicyEntry[]; note?: string | null };
  onClose: () => void;
}) {
  const save = useSaveMyPolicy();
  const options = usePrivacyOptions("me");
  const reasonId = useId();
  const [name, setName] = useState(policy?.name ?? initial?.name ?? "");
  const [entries, setEntries] = useState<EntryForm[]>(() => {
    const stored = policy?.entries ?? initial?.entries;
    return stored
      ? stored.map((e) => ({ kind: e.kind, name: e.name, regex: e.regex ?? "" }))
      : [EMPTY_ENTRY];
  });
  const types = typeChoices(options.data);
  const reason = whyNot(name, entries);
  const patch = (index: number, change: Partial<EntryForm>) =>
    setEntries(entries.map((e, i) => (i === index ? { ...e, ...change } : e)));
  return (
    <Dialog
      open
      title={policy ? m["my_privacy.policy.edit"]({ name: policy.name }) : m["my_privacy.policy.new"]()}
      onClose={onClose}
      footer={
        <>
          <p id={reasonId} role="status" className={`m-0 mr-auto self-center text-small ${MUTED}`}>
            {reason}
          </p>
          <Button onClick={onClose}>{m["privacy.delete.cancel"]()}</Button>
          <Button
            variant="primary"
            busy={save.isPending}
            disabled={reason !== null}
            aria-describedby={reasonId}
            onClick={() =>
              save.mutate(
                {
                  id: policy?.id,
                  body: {
                    name: name.trim(),
                    entries: entries.map(
                      (e): UserPolicyEntry => ({
                        kind: e.kind,
                        name: e.name,
                        regex: e.kind === "pattern" ? e.regex : null,
                      }),
                    ),
                  },
                },
                { onSuccess: onClose },
              )
            }
          >
            {m["my_privacy.policy.save"]()}
          </Button>
        </>
      }
    >
      <div className={FORM}>
        {save.error && (
          <Notice tone="danger" title={m["privacy.save_error"]()}>
            {/* i18n: server text, the API's own message (it names what RE2 refused). */}
            {save.error.message}
          </Notice>
        )}
        {initial?.note && <Notice>{initial.note}</Notice>}
        {options.data?.ner_available === false && (
          <Notice>
            {m["my_privacy.policy.no_ner"]()}{" "}
            <a href={NER_DOCS_URL} target="_blank" rel="noreferrer" className="underline">
              {m["policy_fields.no_ner_docs"]()}
            </a>
          </Notice>
        )}
        <Input
          label={m["my_privacy.policy.name"]()}
          value={name}
          maxLength={120}
          onChange={(event) => setName(event.target.value)}
        />
        <h3 className={`m-0 ${SUBHEADING}`}>{m["my_privacy.entry.question"]()}</h3>
        {entries.map((e, index) => (
          <div key={index} className="flex flex-col gap-2 rounded-lg border border-line-quiet p-3">
            <Select
              label={m["my_privacy.entry.find"]()}
              value={e.kind}
              onChange={(event) =>
                patch(index, { ...EMPTY_ENTRY, kind: event.target.value as EntryForm["kind"] })
              }
            >
              <option value="mode">{m["my_privacy.entry.find_type"]()}</option>
              <option value="pattern">{m["my_privacy.entry.find_pattern"]()}</option>
            </Select>
            {e.kind === "mode" ? (
              <TypeCombobox
                label={m["my_privacy.entry.type"]()}
                // A type another entry already names would be refused as a repeat.
                types={types.filter(
                  (t) => !entries.some((o, i) => i !== index && o.kind === "mode" && o.name === t),
                )}
                value={e.name}
                disabled={options.isPending}
                onChange={(next) => patch(index, { name: next })}
              />
            ) : (
              <>
                <Input
                  label={m["my_privacy.entry.pattern_name"]()}
                  value={e.name}
                  maxLength={64}
                  onChange={(event) => patch(index, { name: event.target.value })}
                />
                <Input
                  label={m["my_privacy.entry.regex"]()}
                  value={e.regex}
                  maxLength={512}
                  hint={m["my_privacy.entry.regex_hint"]()}
                  className="font-mono"
                  onChange={(event) => patch(index, { regex: event.target.value })}
                />
              </>
            )}
            <div>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setEntries(entries.filter((_, i) => i !== index))}
              >
                {m["my_privacy.entry.remove"]()}
              </Button>
            </div>
          </div>
        ))}
        <div>
          <Button onClick={() => setEntries([...entries, EMPTY_ENTRY])}>
            {m["my_privacy.policy.add_entry"]()}
          </Button>
        </div>
        <p className={`m-0 text-small ${MUTED}`}>{m["my_privacy.entry.only_finds"]()}</p>
      </div>
    </Dialog>
  );
}

export function MyPolicies() {
  const policies = useMyPolicies();
  const remove = useDeleteMyPolicy();
  const [editing, setEditing] = useState<UserPolicy | "new" | null>(null);
  const [picking, setPicking] = useState(false);
  const [fromTemplate, setFromTemplate] = useState<{
    name: string;
    entries: UserPolicyEntry[];
    note: string | null;
  } | null>(null);
  const options = usePrivacyOptions("me");
  const templateOptions = {
    allowedTypes: options.data?.entity_types ?? null,
    nerAvailable: options.data?.ner_available ?? null,
    offeredTypes: options.data?.offered_types ?? null,
  };
  const items = policies.data?.items ?? [];
  return (
    <div className={PAGE}>
      <MyPrivacyHeader tab="policies" />
    <section className="flex flex-col gap-3" aria-label={m["my_privacy.policies.title"]()}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="m-0 flex items-center gap-2 text-heading font-semibold">
          {m["my_privacy.policies.title"]()}
          <Tip text={m["my_privacy.policies.tip"]()} />
        </h2>
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => setEditing("new")}>{m["my_privacy.policy.new"]()}</Button>
          <Button onClick={() => setPicking(true)}>{m["policy_template.new"]()}</Button>
        </div>
      </div>
      <PolicyTemplatePicker
        open={picking}
        busy={options.isPending}
        onClose={() => setPicking(false)}
        skippedFor={(template) => buildUserEntries(template, templateOptions).skipped}
        onPick={(template) => {
          const built = buildUserEntries(template, templateOptions);
          setPicking(false);
          setFromTemplate({
            name: template.name(),
            entries: built.entries,
            note: skippedNote(built.skipped),
          });
          setEditing("new");
        }}
      />
      {remove.error && (
        <Notice tone="danger" title={m["privacy.save_error"]()}>
          {/* i18n: server text, the API's own message. */}
          {remove.error.message}
        </Notice>
      )}
      {policies.isPending && <Spinner label={m["privacy.loading"]()} />}
      {Boolean(policies.error) && (
        <Notice tone="danger" title={m["privacy.load_error"]()}>
          {/* i18n: server text, the API's own message. */}
          {policies.error instanceof Error ? policies.error.message : m["privacy.unknown_error"]()}
        </Notice>
      )}
      {policies.data && items.length === 0 && (
        <p className={`m-0 ${MUTED}`}>{m["my_privacy.policies.empty"]()}</p>
      )}
      {items.map((p) => (
        <Card key={p.id}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-col gap-1">
              {/* i18n: server text, the name the user gave the policy. */}
              <strong className="text-control font-semibold">{p.name}</strong>
              <span className="text-control">
                {p.entries.length === 0
                  ? m["my_privacy.policies.no_entries"]()
                  : p.entries
                      .map((e) => e.kind === "mode" ? entityLabel(e.name) : e.name)
                      .join(" · ")}
              </span>
              {p.used_by.length > 0 && (
                <span className={`text-small ${MUTED}`}>
                  {m["privacy.policies.used_by_names"]({ names: p.used_by.join(", ") })}
                </span>
              )}
            </div>
            <div className="flex gap-1">
              <Button size="sm" onClick={() => setEditing(p)}>
                {m["privacy.row.edit"]()}
              </Button>
              <Button
                size="sm"
                className="text-danger"
                disabled={remove.isPending}
                onClick={() => remove.mutate(p.id)}
              >
                {m["privacy.row.delete"]()}
              </Button>
            </div>
          </div>
        </Card>
      ))}
      {editing && (
        <PolicyDialog
          key={editing === "new" ? `new-${fromTemplate?.name ?? ""}` : editing.id}
          policy={editing === "new" ? null : editing}
          initial={editing === "new" && fromTemplate ? fromTemplate : undefined}
          onClose={() => {
            setEditing(null);
            setFromTemplate(null);
          }}
        />
      )}
    </section>
    </div>
  );
}

export function MyPrivacy() {
  const mine = usePipelines("me");
  const inForce = useInForce();
  const save = useSavePipeline("me");
  const remove = useDeletePipeline("me");
  const navigate = useNavigate();
  const [deleting, setDeleting] = useState<PrivacyPipeline | null>(null);
  const items = mine.data?.items ?? [];
  return (
    <div className={PAGE}>
      <MyPrivacyHeader
        tab="pipelines"
        lead={
          <>
            {m["my_privacy.lead"]()} <Tip text={m["my_privacy.lead_tip"]()} />
          </>
        }
        actions={
          <Button variant="primary" onClick={() => navigate("/privacy/pipelines/new")}>
            {m["privacy.pipelines.new"]()}
          </Button>
        }
      />
      {mine.isPending && <Spinner label={m["privacy.loading"]()} />}
      {Boolean(mine.error) && (
        <Notice tone="danger" title={m["privacy.load_error"]()}>
          {/* i18n: server text, the API's own message. */}
          {mine.error instanceof Error ? mine.error.message : m["privacy.unknown_error"]()}
        </Notice>
      )}
      {Boolean(save.error || remove.error) && (
        <Notice tone="danger" title={m["privacy.save_error"]()}>
          {/* i18n: server text, the API's own message. */}
          {((save.error ?? remove.error) as Error).message}
        </Notice>
      )}
      {mine.data && items.length === 0 && (
        <EmptyState title={m["my_privacy.empty"]()} detail={m["my_privacy.empty_hint"]()} />
      )}
      {KINDS.filter((k) => items.some((p) => p.kind === k)).map((kind) => (
        <section key={kind} className="flex flex-col gap-3" aria-label={kindLabel(kind)}>
          <h2 className="m-0 text-heading font-semibold">{kindLabel(kind)}</h2>
          {items
            .filter((p) => p.kind === kind)
            .map((p) => (
              <PipelineCard
                key={p.id}
                pipeline={p}
                own
                editTo={`/privacy/pipelines/${p.id}`}
                onToggle={(enabled) => save.mutate({ id: p.id, body: { enabled } })}
                onDelete={() => setDeleting(p)}
              />
            ))}
        </section>
      ))}

      <section className="flex flex-col gap-3" aria-label={m["my_privacy.admin.title"]()}>
        <div className="flex flex-wrap items-baseline gap-2">
          <h2 className="m-0 text-heading font-semibold">{m["my_privacy.admin.title"]()}</h2>
          <span className={`flex items-center gap-1 text-small ${MUTED}`}>
            <Badge tone="neutral">{m["my_privacy.admin.read_only"]()}</Badge>
            <Tip text={m["my_privacy.admin.tip"]()} />
          </span>
        </div>
        {inForce.data && inForce.data.items.length === 0 && (
          <p className={`m-0 ${MUTED}`}>{m["my_privacy.admin.none"]()}</p>
        )}
        {inForce.data?.items.map((p) => <PipelineCard key={p.id} pipeline={p} />)}
      </section>

      <Dialog
        open={deleting !== null}
        title={m["privacy.delete.title"]({ name: deleting?.name ?? "" })}
        onClose={() => setDeleting(null)}
        footer={
          <>
            <Button onClick={() => setDeleting(null)}>{m["privacy.delete.cancel"]()}</Button>
            <Button
              variant="danger"
              busy={remove.isPending}
              onClick={() => {
                if (deleting) remove.mutate(deleting.id, { onSuccess: () => setDeleting(null) });
              }}
            >
              {m["privacy.delete.confirm"]()}
            </Button>
          </>
        }
      >
        <p className="m-0">{m["privacy.delete.body"]()}</p>
      </Dialog>
    </div>
  );
}

export function MyPrivacyTest() {
  return (
    <div className={PAGE}>
      <MyPrivacyHeader tab="test" />
      <PrivacyTestBox area="me" />
    </div>
  );
}
