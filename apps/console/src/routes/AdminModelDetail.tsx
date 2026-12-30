import {
  Badge,
  Button,
  Card,
  Dialog,
  Input,
  Money,
  Notice,
  Select,
  Spinner,
  SummaryStrip,
  Table,
} from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { formatMoney, useExactMoney } from "@llmp/ui";
import type { ReactNode } from "react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import {
  CapabilityPicker,
  KNOWN_FEATURES,
  KNOWN_INPUTS,
  KNOWN_OUTPUTS,
} from "../components/CapabilityPicker";
import { ApiName } from "../components/ApiName";
import { ModelAccess } from "../components/ModelAccess";
import { PageHeader } from "../components/PageHeader";
import { PriceRefreshDialog } from "../components/PriceRefreshDialog";
import { pricePartsOf, unitOf } from "../lib/modelCatalogue";
import { pricePartLabel } from "../lib/priceLabels";
import { formatDateTime, formatNumber } from "../lib/format";
import { Message } from "../components/Message";
import { m } from "../paraglide/messages.js";
import {
  useCreatePrice,
  useDeleteModel,
  useModel,
  usePrices,
  useProbeModel,
  useUpdateModel,
} from "../lib/admin";
import {
  CHIPS,
  CODE,
  DETAIL_LABEL,
  DETAIL_VALUE,
  DETAILS,
  FORM,
  FORM_ROW,
  MUTED,
  PAGE,
} from "../lib/layout";
import type { AdminModel, ModelKind, Price } from "../lib/types";
import { useScopeName } from "../lib/scope";
import { useOptionalToast } from "../lib/toast";

/**
 * One model, and everything that is true of it.
 *
 * Pricing used to be its own screen, with its own model picker. That made the
 * two halves of one question — "what is this model, and what does it cost?" —
 * into two navigations and a re-selection, and it made the dangerous state
 * (catalogued, granted, unpriced, therefore billing zero) something you had to
 * go and look for on another page. They are one page now, and the price is
 * beside the grants that decide who can spend it.
 *
 * A page rather than a bigger dialog: there is a price *history* here, and a
 * dialog that scrolls is a dialog that should have been a page. It also makes
 * the model addressable — a link in a ticket, a bookmark, a reload that lands
 * where it left off.
 */
export function AdminModelDetail() {
  const modelsPath = useScopeName() === "me" ? "/me/models" : "/admin/models";
  const { modelId = null } = useParams();
  const model = useModel(modelId);

  if (model.isPending) {
    return (
      <div className={PAGE}>
        <Spinner label={m["model_detail.loading"]()} />
      </div>
    );
  }

  if (model.error || !model.data) {
    return (
      <div className={PAGE}>
        <Notice tone="danger" title={m["model_detail.load_error.title"]()}>
          {/* i18n: server text — the API's own error message. */}
          {model.error instanceof Error
            ? model.error.message
            : m["model_detail.unknown_error"]()}{" "}
          <Link to={modelsPath}>{m["model_detail.back_link"]()}</Link>
        </Notice>
      </div>
    );
  }

  return <ModelPage model={model.data} />;
}

function ModelPage({ model }: { model: AdminModel }) {
  // Either audience (lib/scope.ts). A private model is never public, never
  // granted and never the target of an alias, so those sections are left out.
  const mine = useScopeName() === "me";
  const modelsPath = mine ? "/me/models" : "/admin/models";
  const providersPath = mine ? "/me/providers" : "/admin/providers";
  const update = useUpdateModel();
  const del = useDeleteModel();
  const navigate = useNavigate();
  const toast = useOptionalToast();
  const [confirming, setConfirming] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const adminScope = useScopeName() === "admin";
  // Always an array: the gateway sends `[]` on the listing as well as the
  // detail, so this cannot be undefined on a deployment whose gateway is behind
  // and a `.length` here would crash the page rather than hide a section.
  const pointingHere = model.aliases_pointing_here ?? [];

  return (
    <div className={PAGE}>
      <PageHeader
        level={mine ? "section" : "page"}
        title={model.name}
        subtitle={
          <Message
            message={m["model_detail.subtitle"]}
            markup={{
              link: (children) => <Link to={modelsPath}>{children}</Link>,
              code: (children) => <code className={CODE}>{children}</code>,
            }}
            inputs={{
              // i18n: server text — the model's own names, the provider's own name.
              upstream: model.upstream_model,
              provider: model.provider_name,
            }}
          />
        }
        actions={
          <>
            <Button
              busy={update.isPending}
              onClick={() =>
                update.mutate(
                  { id: model.id, is_active: !model.is_active },
                  {
                    onSuccess: () =>
                      toast?.add({
                        title: m["model_detail.toast.updated"](),
                        type: "success",
                      }),
                    onError: () =>
                      toast?.add({
                        title: m["model_detail.toast.update_failed"](),
                        type: "error",
                      }),
                  },
                )
              }
            >
              {model.is_active
                ? m["model_detail.action.deactivate"]()
                : m["model_detail.action.activate"]()}
            </Button>
            {adminScope && model.kind !== "search" && (
              <Button onClick={() => setRefreshing(true)}>
                {m["model_detail.action.refresh_price"]()}
              </Button>
            )}
            <Button variant="ghost" onClick={() => setConfirming(true)}>
              {m["model_detail.action.delete"]()}
            </Button>
          </>
        }
      />

      {update.error ? (
        <Notice tone="danger" title={m["model_detail.toast.update_failed"]()}>
          {/* i18n: server text — the API's own error message. */}
          {update.error instanceof Error
            ? update.error.message
            : m["model_detail.unknown_error"]()}
        </Notice>
      ) : null}

      {refreshing && (
        <PriceRefreshDialog
          providerId={model.provider_id}
          providerName={model.provider_name}
          modelId={model.id}
          modelName={model.name}
          onClose={() => setRefreshing(false)}
        />
      )}
      <Dialog
        open={confirming}
        title={m["model_detail.delete.title"]({ name: model.name })}
        onClose={() => setConfirming(false)}
        footer={
          <>
            <Button onClick={() => setConfirming(false)}>
              {m["model_detail.delete.cancel"]()}
            </Button>
            <Button
              variant="danger"
              busy={del.isPending}
              onClick={() =>
                del.mutate(model.id, {
                  onSuccess: () => {
                    toast?.add({
                      title: m["model_detail.toast.deleted"](),
                      type: "success",
                    });
                    navigate(modelsPath);
                  },
                  onError: () =>
                    toast?.add({
                      title: m["model_detail.toast.delete_failed"](),
                      type: "error",
                    }),
                })
              }
            >
              {m["model_detail.delete.confirm"]()}
            </Button>
          </>
        }
      >
        {del.error ? (
          <Notice tone="danger">
            {/* i18n: server text — the API's own error message. */}
            {del.error instanceof Error
              ? del.error.message
              : m["model_detail.unknown_error"]()}
          </Notice>
        ) : null}
        <p>
          <Message
            message={m["model_detail.delete.body"]}
            markup={{
              code: (children) => <code className={CODE}>{children}</code>,
            }}
          />
        </p>
        <p className={MUTED}>{m["model_detail.delete.spend_note"]()}</p>
        {/* What is about to stop working, by name. Not a warning about the
            aliases themselves — they survive, with their grants, and read as
            unavailable; this is the list of names that will start answering 503,
            because "delete this model" is not a complete statement of what it
            costs and this is where it is completed (ADR 0101, decision 8). */}
        {pointingHere.length > 0 ? (
          <Notice tone="warn">
            <p>
              {pointingHere.length === 1
                ? m["model_detail.aliases.affected_one"]()
                : m["model_detail.aliases.affected_many"]({
                    count: formatNumber(pointingHere.length),
                  })}
            </p>
            <ul>
              {pointingHere.map((alias) => (
                <li key={alias.id}>
                  <code className={CODE}>{alias.name}</code>
                </li>
              ))}
            </ul>
            <p>{m["model_detail.aliases.affected_note"]()}</p>
          </Notice>
        ) : null}
      </Dialog>

      {/* The two states worth interrupting someone about, and they are not
          symmetrical: an inactive model serves nobody and is obvious the moment
          anyone tries it, while an unpriced one serves everybody and records a
          cost of zero, which nobody notices until the reconciliation. */}
      {/* A price appended now applies from now on; it cannot rewrite what
          earlier requests were charged. */}
      {!model.current_price && (
        <Notice tone="warn" title={m["model_detail.no_price.title"]()}>
          {m["model_detail.no_price.body"]()}
        </Notice>
      )}
      {!model.provider_is_active && (
        <Notice
          tone="danger"
          title={m["model_detail.provider_inactive.title"]({
            provider: model.provider_name,
          })}
        >
          {m["model_detail.provider_inactive.body"]()}
        </Notice>
      )}

      {model.provider_out_of_credit_at && (
        <Notice
          tone="warn"
          title={m["model_detail.out_of_credit.title"]({
            provider: model.provider_name,
          })}
        >
          {m["model_detail.out_of_credit.body"]({
            time: formatDateTime(model.provider_out_of_credit_at),
          })}
        </Notice>
      )}

      <Card title={m["model_detail.details_card"]()}>
        <dl className={DETAILS}>
          <Detail label={m["model_detail.detail.status"]()}>
            {model.is_active ? (
              <Badge tone="ok">{m["model_detail.badge.active"]()}</Badge>
            ) : (
              <Badge>{m["model_detail.badge.inactive"]()}</Badge>
            )}
          </Detail>
          {!mine && (
            <Detail label={m["model_detail.detail.visibility"]()}>
              <div className={CHIPS}>
                {model.is_public ? (
                  <Badge tone="accent">
                    {m["model_detail.badge.public"]()}
                  </Badge>
                ) : (
                  <Badge>{m["model_detail.badge.private"]()}</Badge>
                )}
                <Button
                  busy={
                    update.isPending &&
                    update.variables?.is_public !== undefined
                  }
                  onClick={() =>
                    update.mutate(
                      { id: model.id, is_public: !model.is_public },
                      {
                        onSuccess: () =>
                          toast?.add({
                            title: m["model_detail.toast.updated"](),
                            type: "success",
                          }),
                        onError: () =>
                          toast?.add({
                            title: m["model_detail.toast.update_failed"](),
                            type: "error",
                          }),
                      },
                    )
                  }
                >
                  {model.is_public
                    ? m["model_detail.action.restrict"]()
                    : m["model_detail.action.make_public"]()}
                </Button>
              </div>
            </Detail>
          )}
          <Detail label={m["model_detail.detail.callers_name"]()}>
            {mine ? (
              <ApiName name={model.name} />
            ) : (
              <code className={CODE}>{model.name}</code>
            )}
          </Detail>
          <Detail label={m["model_detail.detail.upstream"]()}>
            <code className={CODE}>{model.upstream_model}</code>
          </Detail>
          <Detail label={m["model_detail.detail.provider"]()}>
            <Link to={providersPath}>{model.provider_name}</Link>
          </Detail>
        </dl>
      </Card>

      {/* `grid-cols-1` and not a bare grid: an implicit column is as wide as
          the price history's table, and pushed the forms off a phone's edge. */}
      <div className="grid grid-cols-1 items-start gap-5 xl:grid-cols-2">
        <div className="flex flex-col gap-5">
          <Describe model={model} />
        </div>
        <div className="flex flex-col gap-5">
          <Pricing model={model} />
          {!mine && (
            <ModelAccess
              id={model.id}
              name={model.name}
              grantedToUsers={model.granted_to_users}
              revokedNote={() => m["model_detail.access.revoke_note"]()}
              cardDescription={() => m["model_detail.access.description"]()}
            />
          )}

          {/* The reverse direction over the routing table: which names resolve to
          **this** model. Here because deleting or deactivating it is what
          breaks them, and an administrator should not have to know that an
          alias exists to be told one is about to stop working (ADR 0101). */}
          {!mine && pointingHere.length > 0 ? (
            <Card
              title={m["model_detail.aliases.title"]()}
              description={m["model_detail.aliases.description"]()}
            >
              <div className={CHIPS}>
                {pointingHere.map((alias) => (
                  <Link
                    key={alias.id}
                    to="/admin/routing"
                    className="underline"
                  >
                    <code className={CODE}>{alias.name}</code>
                  </Link>
                ))}
              </div>
            </Card>
          ) : null}
        </div>
      </div>
    </div>
  );
}

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className={DETAIL_LABEL}>{label}</dt>
      <dd className={DETAIL_VALUE}>{children}</dd>
    </>
  );
}

/**
 * Correcting what the catalogue claimed.
 *
 * Discovery imports the provider's own description, and a provider's catalogue
 * is a claim rather than a contract — a model advertised as supporting tool
 * calling may do it badly or not at all. Without somewhere to record that, the
 * only options are to believe it or to stop importing.
 *
 * `kind` is editable for the sharper version of the same problem: it is
 * inferred from modality tags, and inferring it wrong takes a model off the
 * only route that would serve it.
 */
/**
 * What each kind usually accepts and produces. Choosing a kind ticks these, so
 * a transcription model arrives accepting audio and producing text without the
 * administrator knowing the vocabulary. Only boxes still at the previous
 * kind's usual values are replaced: a hand-edited set is left alone.
 */
const KIND_DEFAULTS: Record<string, { inputs: string[]; outputs: string[] }> = {
  chat: { inputs: ["text"], outputs: ["text"] },
  embedding: { inputs: ["text"], outputs: ["embeddings"] },
  rerank: { inputs: ["text"], outputs: ["text"] },
  image: { inputs: ["text"], outputs: ["image"] },
  transcription: { inputs: ["audio"], outputs: ["text"] },
  speech: { inputs: ["text"], outputs: ["audio"] },
  decision: { inputs: ["text"], outputs: ["text"] },
};

const sameSet = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((item) => b.includes(item));

function Describe({ model }: { model: AdminModel }) {
  const update = useUpdateModel();
  const toast = useOptionalToast();
  const [kind, setKind] = useState<ModelKind>(model.kind);
  // The name callers send is the identity of the model — a request carries it,
  // every report is grouped by it — so it is shown, never edited here. What an
  // operator names freely is the display name, which a picker shows. It is
  // saved with the rest of the page: one Save, not one per box.
  const [displayName, setDisplayName] = useState(model.display_name ?? "");
  const [inputs, setInputs] = useState<string[]>(model.input_modalities);
  const [outputs, setOutputs] = useState<string[]>(model.output_modalities);
  const [features, setFeatures] = useState<string[]>(model.supported_features);
  const [context, setContext] = useState(
    model.context_window ? String(model.context_window) : "",
  );
  const [maxInput, setMaxInput] = useState(
    model.max_input_tokens ? String(model.max_input_tokens) : "",
  );
  const [maxOutput, setMaxOutput] = useState(
    model.max_output_tokens ? String(model.max_output_tokens) : "",
  );
  const [effort, setEffort] = useState(model.default_reasoning_effort ?? "");
  // Comma-separated, blank = unknown (a client then offers its usual levels).
  const [efforts, setEfforts] = useState(
    (model.reasoning_efforts ?? []).join(", "),
  );
  const probe = useProbeModel();
  const found = probe.data;
  const proposed = found?.proposal;
  const hasProposal =
    proposed !== undefined &&
    (proposed.context_window !== null ||
      proposed.add_features.length > 0 ||
      proposed.input_modalities.length > 0 ||
      proposed.max_output_tokens !== null ||
      proposed.max_input_tokens !== null ||
      proposed.default_reasoning_effort !== null ||
      proposed.reasoning_efforts.length > 0);
  // Applying fills the form; the administrator still presses Save, so nothing
  // the probe suggests is written without that confirmation.
  const applyProposal = () => {
    if (!proposed) return;
    if (proposed.context_window !== null)
      setContext(String(proposed.context_window));
    if (proposed.add_features.length > 0)
      setFeatures((current) =>
        [...new Set([...current, ...proposed.add_features])].sort(),
      );
    if (proposed.input_modalities.length > 0)
      setInputs(proposed.input_modalities);
    if (proposed.max_output_tokens !== null)
      setMaxOutput(String(proposed.max_output_tokens));
    if (proposed.max_input_tokens !== null)
      setMaxInput(String(proposed.max_input_tokens));
    if (proposed.default_reasoning_effort !== null)
      setEffort(proposed.default_reasoning_effort);
    if (proposed.reasoning_efforts.length > 0)
      setEfforts(proposed.reasoning_efforts.join(", "));
  };

  return (
    <Card
      title={m["model_detail.describe.card"]()}
      description={m["model_detail.describe.description"]()}
    >
      <div className={FORM}>
        {update.error ? (
          <Notice tone="danger">
            {/* i18n: server text — the API's own error message. */}
            {update.error instanceof Error
              ? update.error.message
              : m["model_detail.unknown_error"]()}
          </Notice>
        ) : null}
        {update.isSuccess && !update.isPending && (
          <Notice tone="info">{m["model_detail.describe.saved"]()}</Notice>
        )}

        {((model.provider_self_hosted && model.kind === "chat") ||
          model.provider_syncs_metadata) && (
          <div className="flex flex-col gap-2">
            <div>
              <Button
                busy={probe.isPending}
                onClick={() => probe.mutate(model.id)}
              >
                {model.provider_syncs_metadata
                  ? m["model_detail.resync.button"]()
                  : m["model_detail.probe.button"]()}
              </Button>
            </div>
            {probe.error ? (
              <Notice tone="danger">
                {/* i18n: server text — the API's own error message. */}
                {probe.error instanceof Error
                  ? probe.error.message
                  : m["model_detail.unknown_error"]()}
              </Notice>
            ) : null}
            {found && (
              <Notice
                tone={found.warnings.length > 0 ? "warn" : "info"}
                title={
                  model.provider_syncs_metadata
                    ? m["model_detail.resync.title"]()
                    : m["model_detail.probe.title"]({
                        server: found.server ?? "?",
                      })
                }
              >
                {!model.provider_syncs_metadata && (
                  <div>
                    {found.tools === true
                      ? m["model_detail.probe.tools_yes"]()
                      : found.tools === false
                        ? m["model_detail.probe.tools_no"]()
                        : m["model_detail.probe.tools_unknown"]()}
                  </div>
                )}
                {found.reported_context_window !== null && (
                  <div>
                    {m["model_detail.probe.window"]({
                      tokens: String(found.reported_context_window),
                    })}
                  </div>
                )}
                {/* i18n: server text — what the server probe found. */}
                {found.warnings.map((warning) => (
                  <div key={warning}>{warning}</div>
                ))}
                {hasProposal ? (
                  <div className="mt-2">
                    <Button onClick={applyProposal}>
                      {model.provider_syncs_metadata
                        ? m["model_detail.resync.apply"]()
                        : m["model_detail.probe.apply"]()}
                    </Button>
                  </div>
                ) : (
                  <div>
                    {model.provider_syncs_metadata
                      ? m["model_detail.resync.nothing_to_add"]()
                      : m["model_detail.probe.nothing_to_add"]()}
                  </div>
                )}
              </Notice>
            )}
          </div>
        )}

        <Input
          label={m["model_detail.detail.display_name"]()}
          value={displayName}
          placeholder={model.name}
          onChange={(event) => setDisplayName(event.target.value)}
          hint={m["model_detail.display_name_hint"]()}
        />

        <Select
          label={m["model_detail.describe.kind"]()}
          value={kind}
          onChange={(event) => {
            const next = event.target.value as ModelKind;
            const before = KIND_DEFAULTS[kind];
            const after = KIND_DEFAULTS[next];
            if (after) {
              if (
                inputs.length === 0 ||
                (before && sameSet(inputs, before.inputs))
              )
                setInputs(after.inputs);
              if (
                outputs.length === 0 ||
                (before && sameSet(outputs, before.outputs))
              )
                setOutputs(after.outputs);
            }
            setKind(next);
          }}
          hint={m["model_detail.describe.kind_hint"]()}
        >
          <option value="chat">{m["model_detail.kind.chat"]()}</option>
          <option value="embedding">
            {m["model_detail.kind.embedding"]()}
          </option>
          <option value="rerank">{m["model_detail.kind.rerank"]()}</option>
          <option value="image">{m["model_detail.kind.image"]()}</option>
          <option value="transcription">
            {m["model_detail.kind.transcription"]()}
          </option>
          <option value="speech">{m["model_detail.kind.speech"]()}</option>
          <option value="decision">{m["model_detail.kind.decision"]()}</option>
        </Select>

        {/* Follows from the kind, so it is folded away: opened when the
            model differs from the usual for its kind. */}
        <details
          className="flex flex-col gap-4"
          open={
            !(
              KIND_DEFAULTS[kind] &&
              sameSet(inputs, KIND_DEFAULTS[kind].inputs) &&
              sameSet(outputs, KIND_DEFAULTS[kind].outputs)
            )
          }
        >
          <summary className="cursor-pointer text-body font-medium">
            {m["model_detail.describe.types_summary"]({
              accepts: inputs.join(", ") || "-",
              produces: outputs.join(", ") || "-",
            })}
          </summary>
          <CapabilityPicker
            label={m["model_detail.describe.accepts"]()}
            otherLabel={m["model_detail.describe.accepts_other"]()}
            hint={m["model_detail.describe.accepts_hint"]()}
            known={KNOWN_INPUTS}
            value={inputs}
            onChange={(next) => {
              // "Images in tool results" means nothing without image input, so
              // it is dropped with it rather than saved on a model that cannot use it.
              if (!next.includes("image")) {
                setFeatures((current) =>
                  current.filter((item) => item !== "tool_images"),
                );
              }
              setInputs(next);
            }}
          />
          <CapabilityPicker
            label={m["model_detail.describe.produces"]()}
            otherLabel={m["model_detail.describe.produces_other"]()}
            hint={m["model_detail.describe.produces_hint"]()}
            known={KNOWN_OUTPUTS}
            value={outputs}
            onChange={setOutputs}
          />
        </details>
        <CapabilityPicker
          label={m["model_detail.describe.features"]()}
          otherLabel={m["model_detail.describe.features_other"]()}
          hint={m["model_detail.describe.features_hint"]()}
          known={KNOWN_FEATURES}
          value={features}
          onChange={setFeatures}
          inputs={inputs}
        />
        <Input
          label={m["model_detail.describe.context_window"]()}
          type="number"
          min="1"
          value={context}
          onChange={(event) => setContext(event.target.value)}
          hint={m["model_detail.describe.context_hint"]()}
        />
        <Input
          label={m["model_detail.describe.max_input"]()}
          type="number"
          min="1"
          value={maxInput}
          onChange={(event) => setMaxInput(event.target.value)}
          hint={m["model_detail.describe.max_input_hint"]()}
        />
        <Select
          label={m["model_detail.describe.default_effort"]()}
          value={effort}
          onChange={(event) => setEffort(event.target.value)}
          hint={m["model_detail.describe.default_effort_hint"]()}
        >
          <option value="">{m["model_detail.describe.effort_none"]()}</option>
          {["none", "minimal", "low", "medium", "high", "xhigh", "max"].map(
            (value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ),
          )}
        </Select>
        <Input
          label={m["model_detail.describe.efforts"]()}
          placeholder={m["model_detail.describe.efforts_example"]()}
          value={efforts}
          onChange={(event) => setEfforts(event.target.value)}
          hint={m["model_detail.describe.efforts_hint"]()}
        />
        <Input
          label={m["model_detail.describe.max_output"]()}
          type="number"
          min="1"
          value={maxOutput}
          onChange={(event) => setMaxOutput(event.target.value)}
          hint={m["model_detail.describe.max_output_hint"]()}
        />

        <div>
          <Button
            variant="primary"
            busy={update.isPending}
            onClick={() =>
              update.mutate(
                {
                  id: model.id,
                  display_name: displayName.trim() || null,
                  kind,
                  input_modalities: inputs,
                  output_modalities: outputs,
                  supported_features: features,
                  context_window: context === "" ? null : Number(context),
                  default_reasoning_effort: effort === "" ? null : effort,
                  reasoning_efforts: parseEfforts(efforts),
                  max_input_tokens: maxInput === "" ? null : Number(maxInput),
                  max_output_tokens:
                    maxOutput === "" ? null : Number(maxOutput),
                },
                {
                  onSuccess: () =>
                    toast?.add({
                      title: m["model_detail.describe.toast_saved"](),
                      type: "success",
                    }),
                  onError: () =>
                    toast?.add({
                      title: m["model_detail.describe.toast_failed"](),
                      type: "error",
                    }),
                },
              )
            }
          >
            {m["model_detail.describe.save"]()}
          </Button>
        </div>
      </div>
    </Card>
  );
}

/**
 * Price history and the form that appends to it.
 *
 * There is no edit, and that is the design rather than a missing feature: a
 * price is effective-dated and append-only, so a future date schedules a change
 * and a past one cannot rewrite what already-recorded requests cost (ADR 0008).
 */
function Pricing({ model }: { model: AdminModel }) {
  const prices = usePrices(model.id);
  const now = new Date();
  // A rate is money too, so the strip's current-rate line follows the reader's
  // precision preference — read by hand rather than via <Money> because it
  // sits inside a sentence.
  const exact = useExactMoney();
  const items = prices.data?.items ?? [];
  // Newest first, so the head of the list is what requests are charged now
  // (or scheduled to be, when its date is in the future).
  const current = items[0];
  // Chat and decision models read as "in / out". Any other kind shows the rates
  // it is metered on, and falls back to "in / out" when it has none in its own
  // unit (a transcription model billed per token).
  const unit = unitOf(model.kind);
  const parts =
    current && unit !== "chat" && model.kind !== "decision"
      ? pricePartsOf(model.kind, current, model.provider_self_hosted)
      : [];
  // These kinds also charge for the tokens a reply reports, beside their own
  // unit, so the headline adds any token rate the parts leave out. Not OCR,
  // which is metered on pages only.
  if (
    current &&
    parts.length > 0 &&
    (model.kind === "transcription" ||
      model.kind === "image" ||
      model.kind === "speech")
  ) {
    const tokenRates = [
      { key: "in", amount: current.input_per_mtok },
      { key: "out", amount: current.output_per_mtok },
    ] as const;
    for (const rate of tokenRates) {
      if (Number(rate.amount) !== 0 && !parts.some((p) => p.key === rate.key)) {
        parts.push(rate);
      }
    }
  }
  const currentRates = !current
    ? ""
    : parts.length > 0
      ? parts
          .map((part) => pricePartLabel(part, current.currency, exact))
          .join(" · ")
      : m["model_detail.price.current_rates"]({
          // Money is a string end to end; `formatMoney` reads it without
          // parsing it, and the message carries both figures as parameters.
          rin: formatMoney(current.input_per_mtok, current.currency, { exact }),
          rout: formatMoney(current.output_per_mtok, current.currency, {
            exact,
          }),
        });

  const columns: Column<Price>[] = [
    {
      key: "effective",
      header: m["model_detail.price.column.effective"](),
      render: (price) => (
        <>
          <div>{formatDateTime(price.effective_from)}</div>
          {new Date(price.effective_from) > now && (
            <Badge tone="accent">{m["model_detail.price.scheduled"]()}</Badge>
          )}
        </>
      ),
    },
    {
      key: "input",
      header: m["model_detail.price.column.input"](),
      numeric: true,
      render: (price) => (
        <Money amount={price.input_per_mtok} currency={price.currency} />
      ),
    },
    {
      key: "output",
      header: m["model_detail.price.column.output"](),
      numeric: true,
      render: (price) => (
        <Money amount={price.output_per_mtok} currency={price.currency} />
      ),
    },
    // Cache rates and the per-image rate are all optional, and a dash is not the
    // same claim as a zero: "not priced this way" and "free" are different
    // facts, and one of them is a decision somebody made.
    {
      key: "cache",
      header: m["model_detail.price.column.cache"](),
      numeric: true,
      render: (price) =>
        price.cache_read_per_mtok || price.cache_write_per_mtok ? (
          <>
            <div>
              <Rate
                amount={price.cache_read_per_mtok}
                currency={price.currency}
              />
            </div>
            <div className={MUTED}>
              <Rate
                amount={price.cache_write_per_mtok}
                currency={price.currency}
              />
            </div>
          </>
        ) : (
          <span className={MUTED}>—</span>
        ),
    },
    {
      key: "image",
      header: m["model_detail.price.column.image"](),
      numeric: true,
      // Both unit rates share a column: a model is priced per image or per
      // page, never both, and two mostly-empty columns on a narrow screen
      // pushed the source badge off the edge. The header names whichever this
      // model uses.
      render: (price) => (
        <span>
          <Rate amount={price.per_image} currency={price.currency} />
          {price.per_image_by_size &&
            Object.keys(price.per_image_by_size).length > 0 && (
              // i18n: literal (sizes and amounts, not text)
              <span className="block text-dense text-ink-muted">
                {Object.entries(price.per_image_by_size)
                  .map(([size, rate]) => `${size} ${rate}`)
                  .join(" · ")}
              </span>
            )}
          {price.per_extra_megapixel && (
            <span className="block text-dense text-ink-muted">
              {m["model_detail.price.extra_megapixel"]()}{" "}
              <Rate
                amount={price.per_extra_megapixel}
                currency={price.currency}
              />
            </span>
          )}
        </span>
      ),
      hideBelow: "md",
    },
    {
      key: "page",
      header: m["model_detail.price.column.page"](),
      numeric: true,
      render: (price) => (
        <Rate amount={price.per_page} currency={price.currency} />
      ),
      hideBelow: "md",
    },
    {
      key: "minute",
      header: m["model_detail.price.column.minute"](),
      numeric: true,
      render: (price) => (
        <Rate amount={price.per_minute} currency={price.currency} />
      ),
      hideBelow: "md",
    },
    // Only a speech model is priced by the character.
    ...(model.kind === "speech"
      ? [
          {
            key: "mchar",
            header: m["model_detail.price.column.mchar"](),
            numeric: true,
            render: (price: Price) => (
              <Rate amount={price.per_mchar} currency={price.currency} />
            ),
          },
        ]
      : []),
    {
      key: "search",
      header: m["model_detail.price.column.search"](),
      numeric: true,
      render: (price) => (
        <Rate amount={price.per_search} currency={price.currency} />
      ),
      hideBelow: "lg",
    },
    {
      key: "source",
      header: m["model_detail.price.column.source"](),
      // i18n: server text — the price's source is the API's enum value.
      render: (price) => (
        <Badge>
          {price.source === "self_hosted_default"
            ? m["model_detail.price.source.self_hosted"]()
            : price.source}
        </Badge>
      ),
    },
  ];

  return (
    <>
      <Card
        title={m["model_detail.price.card"]()}
        flush
        description={m["model_detail.price.description"]()}
      >
        {prices.isPending ? (
          <Spinner />
        ) : prices.error ? (
          <Notice
            tone="danger"
            title={m["model_detail.price.load_error.title"]()}
          >
            {/* i18n: server text — the API's own error message. */}
            {prices.error instanceof Error
              ? prices.error.message
              : m["model_detail.unknown_error"]()}
          </Notice>
        ) : (
          <>
            <div className="p-5">
              <SummaryStrip
                headline={m["model_detail.price.count"]({
                  count: items.length,
                })}
                detail={
                  current
                    ? m["model_detail.price.current"]({ rates: currentRates })
                    : m["model_detail.price.no_current"]()
                }
                active={items.length > 0}
              />
            </div>
            <Table
              columns={columns}
              rows={items}
              rowKey={(price) => price.id}
              empty={m["model_detail.price.empty"]()}
              caption={m["model_detail.price.caption"]({ name: model.name })}
            />
          </>
        )}
      </Card>
      <AppendPrice model={model} current={current} />
    </>
  );
}

function Rate({
  amount,
  currency,
}: {
  amount: string | null;
  currency: string;
}) {
  // A dash only for a rate that is not set; a stated zero shows as €0.00.
  if (amount === null || amount === undefined || amount === "") {
    return <span className={MUTED}>—</span>;
  }
  return <Money amount={amount} currency={currency} />;
}

/**
 * `1024x1024=0.04, 1792x1024=0.08` into `{ "1024x1024": "0.04", ... }`.
 * Empty is `null` (no per-size rates); anything unreadable is `undefined`, which
 * the form shows as an error and refuses to send. Amounts stay strings.
 */
export function parseSizeRates(
  text: string,
): Record<string, string> | null | undefined {
  const trimmed = text.trim();
  if (trimmed === "") return null;
  const rates: Record<string, string> = {};
  for (const part of trimmed.split(",")) {
    const match = /^\s*([A-Za-z0-9_-]{1,32})\s*=\s*(\d+(?:\.\d+)?)\s*$/.exec(
      part,
    );
    const size = match?.[1];
    const rate = match?.[2];
    if (size === undefined || rate === undefined) return undefined;
    rates[size.toLowerCase()] = rate;
  }
  return rates;
}

function AppendPrice({
  model,
  current,
}: {
  model: AdminModel;
  current: Price | undefined;
}) {
  const create = useCreatePrice();
  const toast = useOptionalToast();
  const [input, setInput] = useState("");
  const [output, setOutput] = useState("");
  const [cacheRead, setCacheRead] = useState("");
  const [cacheWrite, setCacheWrite] = useState("");
  const [perImage, setPerImage] = useState("");
  const [perSize, setPerSize] = useState("");
  const [perExtraMp, setPerExtraMp] = useState("");
  const [perPage, setPerPage] = useState("");
  const [perMinute, setPerMinute] = useState("");
  const [perMchar, setPerMchar] = useState("");
  const [perSearch, setPerSearch] = useState("");
  const [effective, setEffective] = useState("");

  const sizes = parseSizeRates(perSize);
  const speech = model.kind === "speech";
  // What the form must hold before it can be sent: the rule `create_price`
  // applies on the gateway, by the model's kind.
  const noTokens = input === "" && output === "";
  const bothTokens = input !== "" && output !== "";
  // A kind with a unit of its own is priced by that rate alone, or by both
  // token rates. OCR is metered on pages only, so it needs the page rate,
  // except on a self-hosted server, where both token rates still do. With one token rate typed the other is missing, not zero.
  const unitOrTokens = (unit: boolean) => bothTokens || (unit && noTokens);
  const complete = (() => {
    switch (model.kind) {
      case "embedding":
      case "rerank":
        return input !== "";
      case "speech":
        return input !== "" || perMchar !== "";
      case "transcription":
        return unitOrTokens(perMinute !== "");
      case "ocr":
        return (
          perPage !== "" || (model.provider_self_hosted && bothTokens)
        );
      case "image":
        return unitOrTokens(perImage !== "" || sizes != null);
      default:
        return bothTokens;
    }
  })();

  // A new row replaces the whole current price, never merges with it, so
  // starting from the current figures is how a one-unit change is made without
  // dropping the rest.
  const copyCurrent = () => {
    if (!current) return;
    const text = (value: string | null | undefined) => value ?? "";
    setInput(text(current.input_per_mtok));
    setOutput(text(current.output_per_mtok));
    setCacheRead(text(current.cache_read_per_mtok));
    setCacheWrite(text(current.cache_write_per_mtok));
    setPerImage(text(current.per_image));
    setPerSize(
      Object.entries(current.per_image_by_size ?? {})
        .map(([size, rate]) => `${size}=${rate}`)
        .join(", "),
    );
    setPerExtraMp(text(current.per_extra_megapixel));
    setPerPage(text(current.per_page));
    setPerMinute(text(current.per_minute));
    setPerMchar(text(current.per_mchar));
    setPerSearch(text(current.per_search));
  };

  const submit = () => {
    if (sizes === undefined) return;
    create.mutate(
      {
        modelId: model.id,
        // A blank that `complete` let through is a rate this kind does not
        // need; any other blank keeps the button disabled.
        input_per_mtok: input === "" ? "0" : input,
        output_per_mtok: output === "" ? "0" : output,
        // Omitted rather than sent as zero: zero is a real price meaning
        // "free", and a model with no cache rate is billed at the input rate,
        // which is a different statement from being billed nothing.
        cache_read_per_mtok: cacheRead === "" ? null : cacheRead,
        cache_write_per_mtok: cacheWrite === "" ? null : cacheWrite,
        per_image: perImage === "" ? null : perImage,
        per_image_by_size: sizes,
        per_extra_megapixel: perExtraMp === "" ? null : perExtraMp,
        per_page: perPage === "" ? null : perPage,
        per_minute: perMinute === "" ? null : perMinute,
        per_mchar: perMchar === "" ? null : perMchar,
        per_search: perSearch === "" ? null : perSearch,
        // A datetime-local value carries no zone; converting through Date makes
        // the browser's zone explicit rather than letting the server guess.
        effective_from: effective ? new Date(effective).toISOString() : null,
      },
      {
        onSuccess: () => {
          toast?.add({
            title: m["model_detail.append.toast_done"](),
            type: "success",
          });
          setInput("");
          setOutput("");
          setCacheRead("");
          setCacheWrite("");
          setPerImage("");
          setPerSize("");
          setPerExtraMp("");
          setPerPage("");
          setPerMinute("");
          setPerMchar("");
          setPerSearch("");
          setEffective("");
        },
        onError: () =>
          toast?.add({
            title: m["model_detail.append.toast_failed"](),
            type: "error",
          }),
      },
    );
  };

  return (
    <Card title={m["model_detail.append.card"]()}>
      <div className={FORM}>
        {create.error ? (
          <Notice tone="danger">
            {/* i18n: server text — the API's own error message. */}
            {create.error instanceof Error
              ? create.error.message
              : m["model_detail.unknown_error"]()}
          </Notice>
        ) : null}
        {create.isSuccess && !create.isPending && (
          <Notice tone="info">{m["model_detail.append.saved"]()}</Notice>
        )}
        <p className={MUTED}>{m["model_detail.append.replaces"]()}</p>
        {model.provider_self_hosted && (
          <p className={MUTED}>
            {m["model_detail.append.self_hosted_blank"]()}
          </p>
        )}

        <div className={FORM_ROW}>
          <Input
            label={m["model_detail.append.input"]()}
            type="number"
            min="0"
            step="0.000001"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            hint={m["model_detail.append.input_hint"]()}
          />
          <Input
            label={m["model_detail.append.output"]()}
            type="number"
            min="0"
            step="0.000001"
            value={output}
            onChange={(event) => setOutput(event.target.value)}
          />
          <Input
            label={m["model_detail.append.cache_read"]()}
            type="number"
            min="0"
            step="0.000001"
            value={cacheRead}
            onChange={(event) => setCacheRead(event.target.value)}
            hint={m["model_detail.append.cache_read_hint"]()}
          />
          <Input
            label={m["model_detail.append.cache_write"]()}
            type="number"
            min="0"
            step="0.000001"
            value={cacheWrite}
            onChange={(event) => setCacheWrite(event.target.value)}
          />
          <Input
            label={m["model_detail.append.per_image"]()}
            type="number"
            min="0"
            step="0.000001"
            value={perImage}
            onChange={(event) => setPerImage(event.target.value)}
            hint={m["model_detail.append.per_image_hint"]()}
          />
          {model.kind === "image" && (
            <Input
              label={m["model_detail.append.per_image_by_size"]()}
              value={perSize}
              placeholder={m[
                "model_detail.append.per_image_by_size_placeholder"
              ]()}
              onChange={(event) => setPerSize(event.target.value)}
              hint={m["model_detail.append.per_image_by_size_hint"]()}
              error={
                sizes === undefined
                  ? m["model_detail.append.per_image_by_size_invalid"]()
                  : undefined
              }
            />
          )}
          {model.kind === "image" && (
            <Input
              label={m["model_detail.append.per_extra_megapixel"]()}
              type="number"
              min="0"
              step="0.000001"
              value={perExtraMp}
              onChange={(event) => setPerExtraMp(event.target.value)}
              hint={m["model_detail.append.per_extra_megapixel_hint"]()}
            />
          )}
          <Input
            label={m["model_detail.append.per_page"]()}
            type="number"
            min="0"
            step="0.0000001"
            value={perPage}
            onChange={(event) => setPerPage(event.target.value)}
            hint={m["model_detail.append.per_page_hint"]()}
          />
          <Input
            label={m["model_detail.append.per_minute"]()}
            type="number"
            min="0"
            step="0.0000001"
            value={perMinute}
            onChange={(event) => setPerMinute(event.target.value)}
            hint={m["model_detail.append.per_minute_hint"]()}
          />
          {speech && (
            <Input
              label={m["model_detail.append.per_mchar"]()}
              type="number"
              min="0"
              step="0.000001"
              value={perMchar}
              onChange={(event) => setPerMchar(event.target.value)}
              hint={m["model_detail.append.per_mchar_hint"]()}
            />
          )}
          <Input
            label={m["model_detail.append.per_search"]()}
            type="number"
            min="0"
            step="0.0000001"
            value={perSearch}
            onChange={(event) => setPerSearch(event.target.value)}
            hint={m["model_detail.append.per_search_hint"]()}
          />
          <Input
            label={m["model_detail.append.effective"]()}
            type="datetime-local"
            value={effective}
            onChange={(event) => setEffective(event.target.value)}
            hint={m["model_detail.append.effective_hint"]()}
          />
        </div>

        <div className="flex gap-2">
          <Button
            variant="primary"
            busy={create.isPending}
            disabled={!complete}
            onClick={submit}
          >
            {m["model_detail.append.submit"]()}
          </Button>
          <Button variant="secondary" disabled={!current} onClick={copyCurrent}>
            {m["model_detail.append.copy_current"]()}
          </Button>
        </div>
      </div>
    </Card>
  );
}

/** "off, low,high" as the list the API takes; blank is null (unknown). */
function parseEfforts(text: string): string[] | null {
  const items = text
    .split(/[\s,]+/)
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
  return items.length > 0 ? items : null;
}
