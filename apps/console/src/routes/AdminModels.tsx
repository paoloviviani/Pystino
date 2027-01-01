import {
  Badge,
  Button,
  Card,
  Checkbox,
  Dialog,
  Disclosure,
  Input,
  Notice,
  Pagination,
  Select,
  Spinner,
  Table,
  RowActions,
} from "@llmp/ui";
import { useExactMoney } from "@llmp/ui";
import { useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ModelCatalogue, ModelFilters } from "../components/ModelCatalogue";
import type { KindTabInfo } from "../components/ModelCatalogue";
import {
  KIND_ORDER,
  NO_FILTERS,
  buildRows,
  filtersActive,
  pricePartsOf,
  priceFitsKind,
} from "../lib/modelCatalogue";
import type { CatalogueRow, Filters } from "../lib/modelCatalogue";
import { pricePartLabel } from "../lib/priceLabels";
import {
  CapabilityPicker,
  KNOWN_FEATURES,
  KNOWN_INPUTS,
  KNOWN_OUTPUTS,
} from "../components/CapabilityPicker";
import { PageHeader } from "../components/PageHeader";
import { formatNumber } from "../lib/format";
import { kindCounts, matchesSearch, searchWords } from "../lib/discoveryFilter";
import { Message } from "../components/Message";
import { priceForm } from "../lib/priceFields";
import { m } from "../paraglide/messages.js";
import {
  useCreateModel,
  useDeleteModel,
  useAliases,
  useDiscovery,
  useImportModels,
  useModels,
  useProviderPlugins,
  useProviders,
  useUpdateModel,
} from "../lib/admin";
import { CHIPS, CODE, FORM, MUTED, PAGE, ROW_ACTIONS, SUBHEADING } from "../lib/layout";
import { usePaginated } from "../lib/paging";
import type {
  AdminModel,
  DiscoveredModel,
  ManualImportPrice,
  ModelKind,
  PublicSource,
} from "../lib/types";
import { byokErrorText } from "../lib/byokErrors";
import { useScopeName } from "../lib/scope";
import { useOptionalToast } from "../lib/toast";


export function AdminModels() {
  // Either audience (lib/scope.ts): the deployment's catalogue, or a user's own
  // private models. A private model has no grants, public flag or aliases, so
  // those columns and the model page's matching sections are left out.
  const mine = useScopeName() === "me";
  const modelsPath = mine ? "/me/models" : "/admin/models";

  // A provider catalogue import can bring hundreds of models in one click, so
  // this is one of the two screens that genuinely needs the pager.
  const paged = usePaginated();
  const [filters, setFilters] = useState<Filters>(NO_FILTERS);
  const [params, setParams] = useSearchParams();
  // The server narrows and counts (`GET /admin/models`: provider_id, local,
  // status, kind, catalogue), so the tabs and filters are about the whole
  // catalogue and not about the one page that happens to be loaded.
  // `catalogue` leaves out search tiers and the deployment's own plumbing
  // (the extractor's `markitdown` row, ADR 0071 and migration 0041): still
  // served by the API, not a choice an operator makes on this screen.
  const scopeQuery = {
    catalogue: "true",
    provider_id: filters.provider,
    local: filters.localOnly ? "true" : "",
  };
  // Counts do not depend on the selected kind or status, so one cheap request
  // names the tabs and the list below asks for the selected kind.
  const overview = useModels({ limit: 1, q: paged.query }, scopeQuery);
  // Aliases are names a caller can use but not models of a provider, so they
  // are not rows here, and not in the tab counts: they are edited on the
  // Routing tab, and this page only says how many there are. An
  // administrator's catalogue only: a private model has no aliases.
  const aliases = useAliases(!mine);
  const aliasCount = Array.isArray(aliases.data) ? aliases.data.length : 0;
  const unfiltered = !filtersActive(filters) && paged.query === "";
  const counts = overview.data?.counts ?? {};
  const kinds = Object.keys(counts);
  const tabs: KindTabInfo[] = [
    ...KIND_ORDER.filter((kind) => kinds.includes(kind)),
    ...kinds.filter((kind) => !(KIND_ORDER as string[]).includes(kind)).sort(),
  ].map((kind) => ({
    kind,
    count: counts[kind]?.total ?? 0,
    needPrice: counts[kind]?.needs_price ?? 0,
  }));
  const asked = params.get("kind");
  const selected = tabs.find((tab) => tab.kind === asked)?.kind ?? tabs[0]?.kind ?? "";
  const models = useModels(
    paged.page,
    { ...scopeQuery, kind: selected, status: filters.status },
    selected !== "",
  );
  const selectKind = (kind: string) => {
    paged.setOffset(0);
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        next.set("kind", kind);
        return next;
      },
      { replace: true },
    );
  };
  const changeFilters = (next: Filters) => {
    paged.setOffset(0);
    setFilters(next);
  };

  const update = useUpdateModel();
  const deleteModel = useDeleteModel();
  const toast = useOptionalToast();

  const navigate = useNavigate();
  const [creating, setCreating] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [deleting, setDeleting] = useState<AdminModel | null>(null);
  const providers = useProviders();
  const catalogueRows = buildRows(
    models.data?.items ?? [],
    [],
    modelsPath,
    "/admin/routing",
  );

  const renderActions = (row: CatalogueRow) => {
    const model = row.model;
    // An alias is edited on the Routing tab, which is what its link opens; the
    // row menu below is for served models only.
    if (row.alias || !model) {
      return (
        <div className={ROW_ACTIONS}>
          <span className="max-sm:hidden">
            <Button variant="secondary" onClick={() => navigate(row.href)}>
              {m["admin_models.action.edit"]()}
            </Button>
          </span>
          {/* Keeps Edit above Edit when the rows around it have a menu. */}
          <span aria-hidden="true" className="size-8" />
        </div>
      );
    }
    return (
      <div className={ROW_ACTIONS}>
        {/* On a phone the name is the link and the menu is all that is kept. */}
        <span className="max-sm:hidden">
          <Button variant="secondary" onClick={() => navigate(row.href)}>
            {m["admin_models.action.edit"]()}
          </Button>
        </span>
        <RowActions
          label={m["table.row_actions"]({ name: model.display_name || model.name })}
          actions={[
            {
              // On a phone this menu is all that is kept: Edit lives in it.
              key: "edit",
              label: m["admin_models.action.edit"](),
              onSelect: () => navigate(row.href),
            },
            {
              key: "toggle",
              label: model.is_active
                ? m["admin_models.action.deactivate"]()
                : m["admin_models.action.activate"](),
              onSelect: () =>
                update.mutate(
                  { id: model.id, is_active: !model.is_active },
                  {
                    onSuccess: () =>
                      toast?.add({ title: m["admin_models.toast.updated"](), type: "success" }),
                    onError: () =>
                      toast?.add({
                        title: m["admin_models.toast.update_failed"](),
                        type: "error",
                      }),
                  },
                ),
              disabled: update.isPending && update.variables?.id === model.id,
            },
            {
              key: "delete",
              label: m["admin_models.action.delete"](),
              onSelect: () => setDeleting(model),
              destructive: true,
            },
          ]}
        />
      </div>
    );
  };

  return (
    <div className={PAGE}>
      <PageHeader
        level={mine ? "section" : "page"}
        title={mine ? m["byok_models.title"]() : m["admin_models.title"]()}
        subtitle={mine ? m["byok_models.subtitle"]() : m["admin_models.subtitle"]()}
        actions={
          <>
            {/* Discovery is the primary way models arrive: most deployments import
                a provider's catalogue and only hand-add what it does not list. */}
            <Button variant="primary" onClick={() => setDiscovering(true)}>
              {m["admin_models.discover"]()}
            </Button>
            <Button variant="secondary" onClick={() => setCreating(true)}>
              {m["admin_models.add_model"]()}
            </Button>
          </>
        }
      />

      {update.error ? (
        <Notice tone="danger" title={m["admin_models.load_error.update"]()}>
          {/* i18n: server text — the API's own error message. */}
          {byokErrorText(update.error, m["admin_models.unknown_error"]())}
        </Notice>
      ) : null}

      {deleteModel.error ? (
        <Notice tone="danger" title={m["admin_models.load_error.delete"]()}>
          {/* i18n: server text — the API's own error message. */}
          {byokErrorText(deleteModel.error, m["admin_models.unknown_error"]())}
        </Notice>
      ) : null}

      <Card>
        {/* The search row and its growing field are a one-off shape (a lone
            input that must shrink before the row wraps), so they are inline
            here rather than constants in lib/layout. */}
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-56 flex-1">
            <Input
              label={m["admin_models.search"]()}
              value={paged.search}
              onChange={(event) => paged.setSearch(event.target.value)}
              placeholder={m["admin_models.search_placeholder"]()}
            />
          </div>
          <ModelFilters providers={providers.data?.items ?? []} filters={filters} onChange={changeFilters} />
        </div>
        {/* Under the row, not under the field: a hint there lifts the search
            box above the filters, which are aligned by their bottom edges. */}
        <div className="mt-2 flex flex-wrap items-baseline gap-x-4 gap-y-1 text-small text-ink-faint">
          {models.data ? (
            <p role="status">
              {m["admin_models.search_hint_matching"]({ count: tabs.reduce((n, tab) => n + tab.count, 0) })}
            </p>
          ) : null}
          {aliasCount > 0 ? (
            <p>
              <Message
                message={m["admin_models.aliases_elsewhere"]}
                markup={{ link: (children) => <Link to="/admin/routing">{children}</Link> }}
                inputs={{ count: aliasCount }}
              />
            </p>
          ) : null}
        </div>
      </Card>

      <Card flush>
        {overview.isPending || (selected !== "" && models.isPending) ? (
          <Spinner label={m["admin_models.loading"]()} />
        ) : overview.error || models.error ? (
          <Notice tone="danger" title={m["admin_models.load_error.title"]()}>
            {/* i18n: server text — the API's own error message. */}
            {byokErrorText(overview.error ?? models.error, m["admin_models.unknown_error"]())}
          </Notice>
        ) : (
          <>
            {tabs.length === 0 ? (
              <Table
                columns={[]}
                rows={[]}
                rowKey={() => ""}
                empty={paged.query ? m["admin_models.empty_query"]() : m["admin_models.empty"]()}
                caption={m["admin_models.caption"]()}
              />
            ) : (
              <ModelCatalogue
                tabs={tabs}
                selected={selected}
                onSelect={selectKind}
                rows={catalogueRows}
                providers={providers.data?.items ?? []}
                emptyFiltered={!unfiltered}
                mine={mine}
                renderActions={renderActions}
                caption={(section) => m["admin_models.section.caption"]({ section })}
              />
            )}
            <Pagination
              total={models.data?.total ?? 0}
              limit={paged.limit}
              offset={paged.offset}
              onOffsetChange={paged.setOffset}
              noun={m["admin_models.noun"]()}
              busy={models.isFetching}
            />
          </>
        )}
      </Card>

      <CreateModelDialog open={creating} onClose={() => setCreating(false)} />
      <DiscoveryDialog open={discovering} onClose={() => setDiscovering(false)} />
      <DeleteModelDialog model={deleting} onClose={() => setDeleting(null)} />
    </div>
  );
}

/**
 * Removing a model from the catalogue outright, as opposed to deactivating it.
 *
 * Deactivation takes it out of service but leaves the row, and a catalogue
 * pruned of a hundred stale imports is the case delete exists for. The ledger
 * does not suffer: past usage keeps the model's name and its user/group
 * attribution, which is what the dialog says, because "delete" beside money
 * has to answer "what happens to the records" before the click.
 */
function DeleteModelDialog({ model, onClose }: { model: AdminModel | null; onClose: () => void }) {
  const del = useDeleteModel();
  const toast = useOptionalToast();

  return (
    <Dialog
      open={model !== null}
      title={m["admin_models.delete.title"]({
        name: model?.name ?? m["admin_models.delete.title_fallback"](),
      })}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["admin_models.delete.cancel"]()}</Button>
          <Button
            variant="danger"
            busy={del.isPending}
            onClick={() =>
              model &&
              del.mutate(model.id, {
                onSuccess: () => {
                  toast?.add({ title: m["admin_models.delete.toast_done"](), type: "success" });
                  onClose();
                },
                onError: () =>
                  toast?.add({
                    title: m["admin_models.delete.toast_failed"](),
                    type: "error",
                  }),
              })
            }
          >
            {m["admin_models.delete.confirm"]()}
          </Button>
        </>
      }
    >
      {/* Every dialog on every other screen stacks its content with FORM's
          rhythm. The three in this file did not, so their blocks sat flush
          against one another — on the discovery dialog a select, a checkbox and
          a warning read as one undifferentiated column. */}
      <div className={FORM}>
        {del.error ? (
          <Notice tone="danger">
            {/* i18n: server text — the API's own error message. */}
            {del.error instanceof Error ? del.error.message : m["admin_models.unknown_error"]()}
          </Notice>
        ) : null}
        <p>
          <Message
            message={m["admin_models.delete.body"]}
            markup={{ code: (children) => <code className={CODE}>{children}</code> }}
            inputs={{ name: model?.name ?? "" }}
          />
        </p>
        <p className={MUTED}>{m["admin_models.delete.spend_note"]()}</p>
      </div>
    </Dialog>
  );
}

function CreateModelDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const mine = useScopeName() === "me";
  const create = useCreateModel();
  const providers = useProviders();
  const toast = useOptionalToast();
  const [name, setName] = useState("");
  const [upstream, setUpstream] = useState("");
  const [providerId, setProviderId] = useState("");
  const [kind, setKind] = useState<ModelKind>("chat");
  const [inputs, setInputs] = useState<string[]>([]);
  const [outputs, setOutputs] = useState<string[]>([]);
  const [features, setFeatures] = useState<string[]>([]);
  // Bumped after a successful create to remount the pickers. Clearing the
  // arrays is not enough on its own: each picker owns the text in its Other
  // box, so without this the previous model's typed-in capabilities are still
  // sitting there and rejoin the set the moment any checkbox is touched.
  const [generation, setGeneration] = useState(0);

  // Only active providers: creating a model on a deactivated endpoint produces
  // something that cannot serve a request the moment it exists.
  const choices = (providers.data?.items ?? []).filter(
    // Search backends are not catalogue importers: their grant anchor is
    // created with the provider, and a tier is a body field (ADR 0071). They
    // have their own screen. Internal rows are the deployment's own plumbing
    // (the extractor's markitdown row): a fixed builtin catalogue, nothing to
    // adopt from and nothing a hand-made model could route to — the model
    // list hides those rows for the same reason.
    (provider) => provider.is_active && provider.kind !== "search" && provider.kind !== "internal",
  );

  return (
    <Dialog
      open={open}
      title={m["admin_models.create.title"]()}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["admin_models.create.cancel"]()}</Button>
          <Button
            variant="primary"
            busy={create.isPending}
            disabled={!name.trim() || !upstream.trim() || !providerId || (mine && name.trim().startsWith("my/"))}
            onClick={() =>
              create.mutate(
                {
                  name: name.trim(),
                  upstream_model: upstream.trim(),
                  provider_id: providerId,
                  kind,
                  input_modalities: inputs,
                  output_modalities: outputs,
                  supported_features: features,
                },
                {
                  onSuccess: () => {
                    toast?.add({ title: m["admin_models.create.toast_done"](), type: "success" });
                    setName("");
                    setUpstream("");
                    setInputs([]);
                    setOutputs([]);
                    setFeatures([]);
                    setGeneration((current) => current + 1);
                    onClose();
                  },
                  onError: () =>
                    toast?.add({
                      title: m["admin_models.create.toast_failed"](),
                      type: "error",
                    }),
                },
              )
            }
          >
            {m["admin_models.create.submit"]()}
          </Button>
        </>
      }
    >
      <div className={FORM}>
        {create.error ? (
          <Notice tone="danger">
            {/* i18n: server text — the API's own error message. */}
            {byokErrorText(create.error, m["admin_models.unknown_error"]())}
          </Notice>
        ) : null}

        {/* First question first, the same order discovery asks in: a model is
            routed through one endpoint (ADR 0027), so nothing after this —
            not the name's shape, not what the upstream id will even look
            like — is answerable before it. Sitting last, below fields the
            answer constrains, it read as an afterthought rather than the
            decision the rest hangs on. */}
        <Select
          label={m["admin_models.create.provider"]()}
          value={providerId}
          onChange={(e) => setProviderId(e.target.value)}
        >
          <option value="">{m["admin_models.create.choose_provider"]()}</option>
          {choices.map((provider) => (
            <option key={provider.id} value={provider.id}>
              {provider.name} ({provider.base_url})
            </option>
          ))}
        </Select>
        {choices.length === 0 && !providers.isPending && (
          <Notice tone="warn">{m["admin_models.create.no_provider"]()}</Notice>
        )}

        <Input
          label={m["admin_models.create.name"]()}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={m["admin_models.create.name_placeholder"]()}
          hint={
            mine && name.trim().startsWith("my/")
              ? m["byok_error.reserved_prefix"]()
              : mine
                ? m["byok_models.create.name_hint"]({ example: `my/${name.trim() || "name"}` })
                : m["admin_models.create.name_hint"]()
          }
        />
        <Input
          label={m["admin_models.create.upstream"]()}
          value={upstream}
          onChange={(e) => setUpstream(e.target.value)}
          placeholder={m["admin_models.create.upstream_placeholder"]()}
          hint={m["admin_models.create.upstream_hint"]()}
        />

        <Select
          label={m["admin_models.create.kind"]()}
          value={kind}
          onChange={(e) => setKind(e.target.value as ModelKind)}
          hint={kind === "decision" ? m["admin_models.create.kind_hint"]() : undefined}
        >
          <option value="chat">{m["admin_models.kind.chat"]()}</option>
          <option value="embedding">{m["admin_models.kind.embedding"]()}</option>
          <option value="rerank">{m["admin_models.kind.rerank"]()}</option>
          <option value="image">{m["admin_models.kind.image"]()}</option>
          <option value="transcription">{m["admin_models.kind.transcription"]()}</option>
          <option value="speech">{m["admin_models.kind.speech"]()}</option>
          {/* A decision model is the deployment's own machinery; the gateway
              refuses it for a private provider, so it is not offered. */}
          {!mine && <option value="decision">{m["admin_models.kind.decision"]()}</option>}
        </Select>

        {/* Describing it now rather than importing-then-editing. Left empty this
            reads "not stated", which is honest for a model nobody has described. */}
        <CapabilityPicker
          key={`inputs-${generation}`}
          label={m["admin_models.create.accepts"]()}
          otherLabel={m["admin_models.create.accepts_other"]()}
          known={KNOWN_INPUTS}
          value={inputs}
          onChange={(next) => {
            // Accepting images pre-ticks "Images in tool results" (the default
            // every catalogued vision model gets); dropping them clears it,
            // since it means nothing without image input.
            const hadImage = inputs.includes("image");
            const hasImage = next.includes("image");
            if (hasImage && !hadImage) {
              setFeatures((current) => [...new Set([...current, "tool_images"])]);
            } else if (!hasImage && hadImage) {
              setFeatures((current) => current.filter((item) => item !== "tool_images"));
            }
            setInputs(next);
          }}
        />
        <CapabilityPicker
          key={`outputs-${generation}`}
          label={m["admin_models.create.produces"]()}
          otherLabel={m["admin_models.create.produces_other"]()}
          known={KNOWN_OUTPUTS}
          value={outputs}
          onChange={setOutputs}
        />
        <CapabilityPicker
          key={`features-${generation}`}
          label={m["admin_models.create.features"]()}
          otherLabel={m["admin_models.create.features_other"]()}
          known={KNOWN_FEATURES}
          value={features}
          onChange={setFeatures}
          inputs={inputs}
        />

        {/* Both are deliberate: a new model is invisible until someone chooses to
            expose it, and an unpriced model would record a cost of zero. */}
        <p className={`${MUTED} text-control`}>
          {mine ? m["byok_models.create.starting_note"]() : m["admin_models.create.starting_note"]()}
        </p>
      </div>
    </Dialog>
  );
}

/**
 * Grant and revoke a model, per group and per person.
 *
 * Access is the union of the two (ADR 0027), which is why they sit in one dialog:
 * "who can use this" is a single question, and answering it from two screens
 * invites the reading that one overrides the other. Nothing here can *remove*
 * access a group grants — there are no denials.
 */

// -- the discovery dialog, and the hand-typed price a row can carry ----------
// A provider that publishes no price for a model does not make the model
// unimportable; it makes the price the operator's to supply. These pieces hold
// that price while it is typed: one draft per row, judged by shape, sent as
// the string that was typed.

/** One row's hand-typed price, while it is being typed. Strings throughout:
 * what the operator typed is what the import sends, and the gateway stores. */
interface ManualPriceDraft {
  input: string;
  output: string;
  perPage: string;
  perMinute: string;
  perMchar: string;
  perImage: string;
  perExtraMegapixel: string;
  cacheRead: string;
  cacheWrite: string;
  currency: string;
}

const EMPTY_DRAFT: ManualPriceDraft = {
  input: "",
  output: "",
  perPage: "",
  perMinute: "",
  perMchar: "",
  perImage: "",
  perExtraMegapixel: "",
  cacheRead: "",
  cacheWrite: "",
  currency: "",
};

/** Kinds whose price row can carry cache rates here: the token-priced ones whose
 * prompt a provider may serve from a cache. The gateway takes them on any kind,
 * as the model page's price form does; an OCR row is priced per page and has no
 * cached slice to price. Embedding is asked too (owner, 2026-10-18), although
 * the providers seen so far report no cached embedding tokens. */
const CACHE_KINDS = new Set(["chat", "embedding"]);
const takesCacheRates = (row: DiscoveredModel) => CACHE_KINDS.has(row.kind);

/**
 * The rates a kind is metered on, mirrored from the gateway's `_KIND_RATES` so
 * a row asks for what the import will demand and no more: a chat model bills
 * output tokens too, an embedding model generates none, an OCR model charges
 * by the page, a transcription model by the minute of audio, and a search tier is metered per request — never priced per
 * token at all.
 */
const RATE_FIELDS: Record<
  string,
  ("input" | "output" | "perPage" | "perMinute" | "perImage")[]
> = {
  // Per character or per input token: see `ALTERNATIVE_RATES`.
  speech: [],
  chat: ["input", "output"],
  embedding: ["input"],
  // Scores, not text: input tokens only, like an embedding.
  rerank: ["input"],
  // Per picture, as Cortecs and most image providers quote it; the optional
  // per-extra-megapixel rate is asked beside it (`takesExtraMegapixel`).
  // (OpenAI's newer image models are priced per token instead: the token
  // rates are offered beside it, and the import takes either.)
  image: [],
  ocr: ["perPage"],
  transcription: ["perMinute"],
  decision: ["input", "output"],
};

const RATE_LABELS: Record<string, () => string> = {
  input: m["admin_models.discover.manual_rate.input"],
  output: m["admin_models.discover.manual_rate.output"],
  perPage: m["admin_models.discover.manual_rate.per_page"],
  perMinute: m["admin_models.discover.manual_rate.per_minute"],
  perImage: m["admin_models.discover.manual_rate.per_image"],
  perMchar: m["admin_models.discover.manual_rate.per_mchar"],
};

const takesExtraMegapixel = (row: DiscoveredModel) => row.kind === "image";

/** Kinds priced one of two ways, where the import takes either: none of these
 * rates is required alone, and `lib/priceFields` says when they are enough, as
 * on the model page. An image model is priced per picture or per token, a
 * speech model per character or per input token. */
const ALTERNATIVE_RATES: Record<
  string,
  {
    fields: ("perImage" | "perMchar" | "input" | "output")[];
    hintOn: "perImage" | "perMchar";
    hint: () => string;
    needsOne: () => string;
  }
> = {
  image: {
    fields: ["perImage", "input", "output"],
    hintOn: "perImage",
    hint: m["admin_models.discover.manual_rate.image_hint"],
    needsOne: m["admin_models.discover.manual_rate.image_needs_one"],
  },
  speech: {
    fields: ["perMchar", "input"],
    hintOn: "perMchar",
    hint: m["admin_models.discover.manual_rate.speech_hint"],
    needsOne: m["admin_models.discover.manual_rate.speech_needs_one"],
  },
};

/** The draft's boxes, by the names the price rules know them by. */
const DRAFT_NAMES = {
  perImage: "per_image",
  perMchar: "per_mchar",
  input: "input_per_mtok",
  output: "output_per_mtok",
} as const;

/** Whether the rates typed for a kind priced either way make up a price. */
function enoughRates(kind: string, draft: ManualPriceDraft): boolean {
  const typed = Object.entries(DRAFT_NAMES).flatMap(([field, name]) =>
    draft[field as keyof typeof DRAFT_NAMES] === "" ? [] : [name],
  );
  return priceForm(kind).complete((field) => (typed as string[]).includes(field));
}

/** Money is a string end to end, so a draft is judged by shape and never by
 * parsing it into a float: digits and one decimal point, nothing else. */
const AMOUNT_PATTERN = /^\d+(\.\d+)?$/;
const CURRENCY_PATTERN = /^[A-Za-z]{3}$/;

function rateError(value: string): string | null {
  if (value === "") return m["admin_models.discover.manual_rate.required"]();
  return AMOUNT_PATTERN.test(value) ? null : m["admin_models.discover.manual_rate.amount_invalid"]();
}

/** A cache rate is optional: empty is fine and sends nothing; anything typed is
 * judged by shape like the other rates. */
function optionalRateError(value: string): string | null {
  if (value === "") return null;
  return AMOUNT_PATTERN.test(value) ? null : m["admin_models.discover.manual_rate.amount_invalid"]();
}

function currencyError(value: string): string | null {
  if (value === "") return null;
  return CURRENCY_PATTERN.test(value)
    ? null
    : m["admin_models.discover.manual_rate.currency_invalid"]();
}

/** The payload for a hand-typed price, or null while it is incomplete — the
 * Import button is held until every ticked unpriced row has one. The currency
 * is omitted when empty, which the gateway reads as its billing currency:
 * the same default the model page's price form sends, and the only one the
 * console can offer, because the deployment's currency is not readable here. */
function manualPricePayload(
  row: DiscoveredModel,
  draft: ManualPriceDraft | undefined,
): ManualImportPrice | undefined {
  if (!draft) return undefined;
  const fields = RATE_FIELDS[row.kind] ?? ["input"];
  if (fields.some((field) => draft[field] === "")) return undefined;
  const either = ALTERNATIVE_RATES[row.kind];
  if (either) {
    if (!enoughRates(row.kind, draft)) return undefined;
    if (either.fields.some((field) => optionalRateError(draft[field]))) return undefined;
  }
  if (currencyError(draft.currency) !== null) return undefined;
  if (takesCacheRates(row) && (optionalRateError(draft.cacheRead) || optionalRateError(draft.cacheWrite)))
    return undefined;
  if (takesExtraMegapixel(row) && optionalRateError(draft.perExtraMegapixel)) return undefined;
  const price: ManualImportPrice = {};
  if (fields.includes("input")) price.input_per_mtok = draft.input;
  if (fields.includes("output")) price.output_per_mtok = draft.output;
  if (fields.includes("perPage")) price.per_page = draft.perPage;
  if (fields.includes("perMinute")) price.per_minute = draft.perMinute;
  if (either) {
    for (const field of either.fields) {
      if (draft[field] !== "") price[DRAFT_NAMES[field]] = draft[field];
    }
  }
  if (takesExtraMegapixel(row) && draft.perExtraMegapixel !== "")
    price.per_extra_megapixel = draft.perExtraMegapixel;
  if (takesCacheRates(row)) {
    if (draft.cacheRead !== "") price.cache_read_per_mtok = draft.cacheRead;
    if (draft.cacheWrite !== "") price.cache_write_per_mtok = draft.cacheWrite;
  }
  if (draft.currency !== "") price.currency = draft.currency.toUpperCase();
  return price;
}

/** Why a row cannot be imported yet, in words, or null when it can. */
function manualPriceProblem(
  row: DiscoveredModel,
  draft: ManualPriceDraft | undefined,
): string | null {
  if (!draft) return m["admin_models.discover.manual_rate.enter_price"]();
  const fields = RATE_FIELDS[row.kind] ?? ["input"];
  for (const field of fields) {
    const error = rateError(draft[field]);
    if (error) {
      return m["admin_models.discover.manual_rate.field_problem"]({
        label: RATE_LABELS[field] ?? field,
        error,
      });
    }
  }
  if (takesCacheRates(row)) {
    for (const [label, value] of [
      [m["admin_models.discover.manual_rate.cache_read"], draft.cacheRead],
      [m["admin_models.discover.manual_rate.cache_write"], draft.cacheWrite],
    ] as const) {
      const error = optionalRateError(value);
      if (error) {
        return m["admin_models.discover.manual_rate.field_problem"]({ label, error });
      }
    }
  }
  const either = ALTERNATIVE_RATES[row.kind];
  if (either) {
    if (!enoughRates(row.kind, draft)) {
      return either.needsOne();
    }
    for (const field of either.fields) {
      const error = optionalRateError(draft[field]);
      if (error) {
        return m["admin_models.discover.manual_rate.field_problem"]({
          label: RATE_LABELS[field] ?? field,
          error,
        });
      }
    }
  }
  if (takesExtraMegapixel(row)) {
    const error = optionalRateError(draft.perExtraMegapixel);
    if (error) {
      return m["admin_models.discover.manual_rate.field_problem"]({
        label: m["admin_models.discover.manual_rate.per_extra_megapixel"],
        error,
      });
    }
  }
  const currency = currencyError(draft.currency);
  return currency
    ? m["admin_models.discover.manual_rate.currency_problem"]({ error: currency })
    : null;
}

/**
 * The price fields for one unpriced row, shown under its name once the row is
 * ticked. They sit in the row rather than in a second dialog because the price
 * is part of the decision the checkbox asks for, and stacked full-width so a
 * phone — where this dialog is used — gets one field per line instead of the
 * narrow column the reason text used to wrap into.
 */
function ManualPriceFields({
  row,
  draft,
  onChange,
}: {
  row: DiscoveredModel;
  draft: ManualPriceDraft;
  onChange: (next: ManualPriceDraft) => void;
}) {
  const fields = RATE_FIELDS[row.kind] ?? ["input"];
  // What was typed is judged as it is typed; an empty box is not an error yet.
  // The row says once, above the boxes, that a price is needed, instead of a red
  // "required" under every empty field.
  const typedError = (value: string) => (value === "" ? undefined : (rateError(value) ?? undefined));
  const rate = (
    field: "input" | "output" | "perPage" | "perMinute" | "perImage" | "perMchar",
    optional = false,
    hint?: string,
  ) => (
    <Input
      key={field}
      label={RATE_LABELS[field]?.() ?? field}
      type="text"
      inputMode="decimal"
      autoComplete="off"
      value={draft[field]}
      onChange={(event) => onChange({ ...draft, [field]: event.target.value })}
      error={(optional ? optionalRateError(draft[field]) : typedError(draft[field])) ?? undefined}
      hint={hint}
    />
  );
  const cache = takesCacheRates(row);
  const either = ALTERNATIVE_RATES[row.kind];
  const megapixel = takesExtraMegapixel(row);
  const more = cache || megapixel;
  return (
    <div className="mt-2 flex w-full flex-col gap-4">
      <p className={MUTED}>{m["admin_models.discover.manual_rate.enter_price"]()}</p>
      {/* The main rates side by side: a chat model's two figures are one
          decision, and stacked they filled a whole screen per model. */}
      <div className="grid gap-4 sm:grid-cols-2">
        {fields.map((field) => rate(field))}
        {either?.fields.map((field) =>
          rate(field, true, field === either.hintOn ? either.hint() : undefined),
        )}
      </div>
      {more && (
        <Disclosure flush summary={m["admin_models.discover.manual_rate.more"]()}>
          <div className="grid gap-4 sm:grid-cols-2">
            {megapixel && (
              <Input
                label={m["admin_models.discover.manual_rate.per_extra_megapixel"]()}
                type="text"
                inputMode="decimal"
                autoComplete="off"
                value={draft.perExtraMegapixel}
                onChange={(event) => onChange({ ...draft, perExtraMegapixel: event.target.value })}
                error={optionalRateError(draft.perExtraMegapixel) ?? undefined}
                hint={m["admin_models.discover.manual_rate.per_extra_megapixel_hint"]()}
              />
            )}
            {cache && (
              <>
                <Input
                  label={m["admin_models.discover.manual_rate.cache_read"]()}
                  type="text"
                  inputMode="decimal"
                  autoComplete="off"
                  value={draft.cacheRead}
                  onChange={(event) => onChange({ ...draft, cacheRead: event.target.value })}
                  error={optionalRateError(draft.cacheRead) ?? undefined}
                  hint={m["admin_models.discover.manual_rate.cache_hint"]()}
                />
                <Input
                  label={m["admin_models.discover.manual_rate.cache_write"]()}
                  type="text"
                  inputMode="decimal"
                  autoComplete="off"
                  value={draft.cacheWrite}
                  onChange={(event) => onChange({ ...draft, cacheWrite: event.target.value })}
                  error={optionalRateError(draft.cacheWrite) ?? undefined}
                />
              </>
            )}
          </div>
        </Disclosure>
      )}
      <Input
        label={m["admin_models.discover.manual_rate.currency"]()}
        type="text"
        autoComplete="off"
        value={draft.currency}
        onChange={(event) => onChange({ ...draft, currency: event.target.value })}
        error={currencyError(draft.currency) ?? undefined}
        hint={m["admin_models.discover.manual_rate.currency_hint"]()}
      />
    </div>
  );
}

/**
 * Search and filters over a provider's list.
 *
 * Eden AI offers dozens of models and the router-style providers hundreds, so
 * a flat list is a scroll rather than a choice. Everything here is a view over
 * rows already loaded: no request, and no effect on what is ticked.
 */
function DiscoveryFilters({
  query,
  onQuery,
  kinds,
  activeKind,
  onKind,
  total,
  shown,
  selectedCount,
  selectedOnly,
  onSelectedOnly,
  canSelectShown,
  allShownTicked,
  onToggleShown,
}: {
  query: string;
  onQuery: (value: string) => void;
  kinds: [string, number][];
  activeKind: string | null;
  onKind: (kind: string | null) => void;
  total: number;
  shown: number;
  selectedCount: number;
  selectedOnly: boolean;
  onSelectedOnly: (value: boolean) => void;
  canSelectShown: boolean;
  allShownTicked: boolean;
  onToggleShown: () => void;
}) {
  const chip = (active: boolean) =>
    active
      ? "rounded-full border border-accent bg-accent-soft px-3 py-1 text-dense font-medium text-accent"
      : "rounded-full border border-line px-3 py-1 text-dense text-ink-muted hover:border-accent";
  return (
    <div className="flex flex-col gap-3">
      <Input
        label={m["admin_models.discover.search.label"]()}
        hideLabel
        type="search"
        autoFocus
        autoComplete="off"
        placeholder={m["admin_models.discover.search.placeholder"]()}
        value={query}
        onChange={(event) => onQuery(event.target.value)}
        onKeyDown={(event) => {
          // Esc empties the box first; only an already empty box lets the
          // dialog take the key and close.
          if (event.key === "Escape" && query !== "") {
            event.preventDefault();
            event.stopPropagation();
            onQuery("");
          }
        }}
      />
      {kinds.length > 1 || activeKind !== null ? (
        <div className="flex flex-wrap gap-2" role="group" aria-label={m["admin_models.discover.kind_filter"]()}>
          <button type="button" className={chip(activeKind === null)} aria-pressed={activeKind === null} onClick={() => onKind(null)}>
            {m["admin_models.discover.kind_all"]({ count: kinds.reduce((sum, [, n]) => sum + n, 0) })}
          </button>
          {kinds.map(([kind, count]) => (
            <button
              key={kind}
              type="button"
              className={chip(activeKind === kind)}
              aria-pressed={activeKind === kind}
              onClick={() => onKind(activeKind === kind ? null : kind)}
            >
              {/* i18n: server text — the kind is the API's enum value. */}
              {kind} ({count})
            </button>
          ))}
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <span className={MUTED} role="status">
          {m["admin_models.discover.shown_of"]({ shown, total })}
          {" · "}
          {m["admin_models.discover.selected_count"]({ count: selectedCount })}
        </span>
        <Button onClick={onToggleShown} disabled={!canSelectShown}>
          {allShownTicked
            ? m["admin_models.discover.deselect_shown"]()
            : m["admin_models.discover.select_shown"]()}
        </Button>
        <Checkbox
          checked={selectedOnly}
          disabled={selectedCount === 0 && !selectedOnly}
          onChange={(event) => onSelectedOnly(event.target.checked)}
          label={m["admin_models.discover.selected_only"]()}
        />
      </div>
    </div>
  );
}

/**
 * A model's price in full, on one line, in the units its kind is metered on.
 *
 * Built from `pricePartsOf`, the rule the Models screen's price cells use, so
 * the two screens agree on what a model costs and on what "no price" is. A row
 * with no rate in its unit says "No price yet" (with the provider's reason when
 * it gave one), never `$0.00`: an unpriced model serves and records a cost of
 * zero, which is a quiet way to give money away.
 */
function DiscoveryPrice({
  row,
  exact,
  misfit,
  selfHosted,
}: {
  row: DiscoveredModel;
  exact: boolean;
  /** The provider is the administrator's own server: zero is a price there. */
  selfHosted: boolean;
  /** The kind the price was quoted for, when it cannot bill the chosen one. */
  misfit?: string;
}) {
  const parts = row.currency && !misfit ? pricePartsOf(row.kind, row, selfHosted) : [];
  if (parts.length === 0) {
    // A search backend with no stated rate is metered per request all the same.
    if (row.kind === "search") {
      return <span className={MUTED}>{m["admin_models.discover.per_request"]()}</span>;
    }
    // A Pystino upstream reports what it charged: no price is needed to import.
    if (row.price_source === "reported" && !misfit) {
      return <span className={MUTED}>{m["admin_models.discover.cost_from_upstream"]()}</span>;
    }
    return (
      <div className={MUTED}>
        {/* Not "cannot import": a price typed below is what makes the row
            importable, and the reason beside it says so. */}
        <Badge tone="warn">{m["admin_models.discover.badge.no_price_yet"]()}</Badge>
        {misfit ? (
          <> {m["admin_models.discover.price_for_other_kind"]({ kind: misfit })}</>
        ) : row.blocked_reason ? (
          <>
            {" "}
            {/* i18n: server text — the provider's own reason. */}
            {row.blocked_reason}
          </>
        ) : null}
      </div>
    );
  }
  return (
    <div className="flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 tabular-nums">
      {parts.map((part, index) => (
        <span key={`${part.key}-${part.size ?? ""}`} className="whitespace-nowrap">
          {index > 0 ? <span aria-hidden="true">· </span> : null}
          {pricePartLabel(part, row.currency ?? "", exact)}
        </span>
      ))}
      {/* Only a third party's figures are marked. A badge on every row would
          be noise; the question is which of these prices a third party
          supplied, and that is the answer to it. */}
      {row.price_source === "community" && (
        <span>
          <Badge>
            {(row.price_lists ?? []).map((list) => PUBLIC_LIST_NAMES[list]).join(" · ") ||
              "community"}
          </Badge>
        </span>
      )}
    </div>
  );
}

/** The public price lists by their own names, which are not translated. */
const PUBLIC_LIST_NAMES = { litellm: "LiteLLM", models_dev: "models.dev" } as const;

/** The kinds an imported model can be set to. Search tiers are not here: a tier
 * is created with its backend and has no kind to choose. */
const IMPORT_KINDS = [
  "chat",
  "embedding",
  "rerank",
  "ocr",
  "transcription",
  "speech",
  "decision",
  "image",
] as const;

const KIND_TITLES: Record<string, () => string> = {
  chat: m["admin_models.section.chat"],
  embedding: m["admin_models.section.embedding"],
  rerank: m["admin_models.section.rerank"],
  ocr: m["admin_models.section.ocr"],
  transcription: m["admin_models.section.transcription"],
  speech: m["admin_models.section.speech"],
  decision: m["admin_models.section.decision"],
  image: m["admin_models.section.image"],
};

const kindTitle = (kind: string) => KIND_TITLES[kind]?.() ?? kind;

/**
 * What the provider offers against what we carry.
 *
 * Fetched on open rather than on mount: it calls out to the provider, and a page
 * that hangs on load because a third party is slow is worse than one with a
 * button. Nothing is adopted without an explicit choice — auto-importing would
 * let a provider's release notes change what users can spend money on.
 */
function DiscoveryDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const exact = useExactMoney();
  const providers = useProviders();
  const [providerId, setProviderId] = useState("");
  // "What is on offer" is only a meaningful question about one endpoint, so
  // nothing is fetched until one is chosen — the provider is the first choice
  // here, and the only one that has to be made before anything can be shown.
  //
  // Filling missing prices from the community catalogue (ADR 0053) is a
  // *refinement* of that answer, not a fork in the road: the model list always
  // comes from the provider, and this decides only whether a price the provider
  // left out is taken from the public price lists. Asking it first, as a modal
  // before the provider was even known, made an operator choose between two
  // sources for a provider they had not named yet — and the wrong choice
  // returned an empty screen rather than an explanation.
  const [fillMissing, setFillMissing] = useState(false);
  const [publicSource, setPublicSource] = useState<PublicSource>("both");
  const discovery = useDiscovery(
    open && providerId ? providerId : null,
    fillMissing,
    publicSource,
  );
  const importModels = useImportModels();
  const toast = useOptionalToast();
  const [selected, setSelected] = useState<string[]>([]);
  // The price typed on an unpriced row, keyed by upstream id, reset whenever
  // the catalogue under review changes — a draft carried across providers (or
  // across a fill tick that changes which rows need one) would be a price
  // applied to a row nobody reviewed it against.
  const [manualPrices, setManualPrices] = useState<Record<string, ManualPriceDraft>>({});
  // What the administrator says a row is, where discovery guessed otherwise,
  // keyed by upstream id like the prices. Absent means "as discovered".
  const [kindChoice, setKindChoice] = useState<Record<string, string>>({});
  const forgetManualPrices = () => {
    setManualPrices({});
    setKindChoice({});
  };
  // The row as the administrator has set it: the price fields, the rates the
  // import will demand and the payload all follow the chosen kind, not the
  // guessed one.
  const effective = (row: DiscoveredModel): DiscoveredModel => {
    const chosen = kindChoice[row.upstream_model];
    return chosen ? { ...row, kind: chosen as DiscoveredModel["kind"] } : row;
  };
  // The view over the list, not the list: filtering hides rows, it never
  // drops a tick or a typed price. `selected` and `manualPrices` stay keyed by
  // upstream id and are indexed from the full response below, so an import
  // after three different searches still sends every ticked row.
  const [query, setQuery] = useState("");
  const [kindFilter, setKindFilter] = useState<string | null>(null);
  const [selectedOnly, setSelectedOnly] = useState(false);
  const resetView = () => {
    setQuery("");
    setKindFilter(null);
    setSelectedOnly(false);
  };

  const plugins = useProviderPlugins();
  // The search backends whose models are engines to import one by one (Eden AI).
  const engineBackends = new Set(
    (Array.isArray(plugins.data) ? plugins.data : []).filter((entry) => entry.offers_search_models).map((entry) => entry.name),
  );
  const chosenProvider = (providers.data?.items ?? []).find((provider) => provider.id === providerId);
  const chosenProviderSelfHosted =
    (Array.isArray(plugins.data) ? plugins.data : []).find(
      (entry) => entry.name === (chosenProvider?.plugin ?? ""),
    )?.self_hosted === true;
  const choices = (providers.data?.items ?? []).filter(
    // A search backend has one model and no list to read, so most are not
    // catalogue importers: their grant anchor is created with the provider and
    // they have their own screen. The exception is a backend whose models are
    // engines (Eden AI), which lists them with a price per request. Internal
    // rows are the deployment's own plumbing, not endpoints to adopt a
    // catalogue from.
    (provider) =>
      provider.is_active &&
      provider.kind !== "internal" &&
      (provider.kind !== "search" || engineBackends.has(provider.plugin ?? "")),
  );

  // A row the provider listed and nobody prices. The only reason discovery
  // ever blocks a row is that missing price, and that is now supplied here —
  // so such a row is tickable, with its price fields on the row itself.
  // Search tiers stay out: their meter counts requests, so no price belongs on
  // one, whatever the row says. Anything else the server refuses is its call,
  // reported per item.
  const listedUnpriced = (row: DiscoveredModel) =>
    row.kind !== "search" && row.price_source === null && row.blocked_reason !== null;
  // The chosen kind cannot be billed by what discovery found, so the server
  // will demand a typed price (`import_models`).
  const priceMisfits = (row: DiscoveredModel) => {
    const { kind } = effective(row);
    if (row.kind === "search" || kind === row.kind || row.price_source === null) return false;
    // Another gateway reports its own charge, except for speech.
    if (row.price_source === "reported") return kind === "speech";
    return !priceFitsKind(kind, row, chosenProviderSelfHosted);
  };
  const needsManualPrice = (row: DiscoveredModel) => listedUnpriced(row) || priceMisfits(row);

  const toggle = (id: string) =>
    setSelected((current) =>
      current.includes(id) ? current.filter((entry) => entry !== id) : [...current, id],
    );

  const allRows = useMemo(() => discovery.data?.available ?? [], [discovery.data]);
  const words = searchWords(query);
  // Kind counts answer "what would this chip show", so they follow the search
  // but not the kind choice itself.
  const searched = allRows.filter((row) => matchesSearch(row, words));
  const kinds = kindCounts(searched);
  // A kind that the search emptied would leave the filter pointing at nothing
  // with no chip to undo it; treat it as unset instead.
  const activeKind = kindFilter && kinds.some(([kind]) => kind === kindFilter) ? kindFilter : null;
  const visibleRows = searched.filter(
    (row) =>
      (activeKind === null || row.kind === activeKind) &&
      (!selectedOnly || selected.includes(row.upstream_model)),
  );
  const filtering = words.length > 0 || activeKind !== null || selectedOnly;
  const pickable = (row: DiscoveredModel) => row.blocked_reason === null || needsManualPrice(row);
  const visiblePickable = visibleRows.filter(pickable);
  const allShownTicked =
    visiblePickable.length > 0 &&
    visiblePickable.every((row) => selected.includes(row.upstream_model));
  const toggleShown = () =>
    setSelected((current) => {
      const shown = visiblePickable.map((row) => row.upstream_model);
      if (allShownTicked) return current.filter((id) => !shown.includes(id));
      return [...current, ...shown.filter((id) => !current.includes(id))];
    });

  const rowsById = new Map(
    allRows.map((row) => [row.upstream_model, row]),
  );
  const selectedRows = selected
    .map((id) => rowsById.get(id))
    .filter((row) => row !== undefined);
  // Every ticked unpriced row must carry a complete price before the import
  // can go: the server would refuse it per item, and a button that goes
  // nowhere is the honest version of that refusal.
  const manualBlocked = selectedRows.some(
    (row) =>
      needsManualPrice(row) &&
      manualPriceProblem(effective(row), manualPrices[row.upstream_model]) !== null,
  );
  // The first ticked unpriced row whose price is complete — the source for
  // "apply this price to all ticked", for a provider with many models at one
  // rate. Only offered when there is something to copy onto.
  const priceSourceRow = selectedRows.find(
    (row) =>
      needsManualPrice(row) &&
      manualPriceProblem(effective(row), manualPrices[row.upstream_model]) === null &&
      manualPrices[row.upstream_model] !== undefined,
  );
  const copyableCount = selectedRows.filter(needsManualPrice).length;

  const applyPriceToAll = () => {
    if (!priceSourceRow) return;
    const source = manualPrices[priceSourceRow.upstream_model];
    if (!source) return;
    setManualPrices((current) => {
      const next: Record<string, ManualPriceDraft> = { ...current };
      for (const row of selectedRows) {
        if (needsManualPrice(row)) next[row.upstream_model] = source;
      }
      return next;
    });
  };

  /**
   * One model as an entry of two lines, not a table row: line 1 is the choice
   * (tick, name, upstream id, what it can do, context), line 2 is the price in
   * full, in the units the kind is metered on. A single Price column could only
   * say "input / output", which is `$0.00 / $0.00` for a transcription model
   * priced per minute; and every column beyond the name had to be hidden on a
   * phone, so the price was the first figure to go. Two lines need no columns:
   * the same entry fits 390px without sideways scroll.
   */
  const entry = (row: DiscoveredModel) => {
    const caps = [
      ...(row.kind !== "chat" ? [row.kind] : []),
      ...row.input_modalities.filter((item) => item !== "text"),
      ...row.supported_features,
    ];
    return (
      <li
        key={row.upstream_model}
        className="flex flex-col gap-1.5 border-b border-line-quiet py-3 text-control first:pt-1 last:border-b-0"
      >
        <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
          <Checkbox
            className="min-w-0 flex-1 basis-48"
            checked={selected.includes(row.upstream_model)}
            disabled={row.blocked_reason !== null && !needsManualPrice(row)}
            aria-label={m["admin_models.discover.import_aria"]({ name: row.suggested_name })}
            onChange={() => toggle(row.upstream_model)}
            label={
              <>
                <span className="block break-words">{row.suggested_name}</span>
                {row.upstream_model !== row.suggested_name && (
                  <span className={`${MUTED} ${CODE} block break-all`}>{row.upstream_model}</span>
                )}
              </>
            }
          />
          {/* Shown before importing, because "does this one do tool calling"
              and "can it read an image" are the questions asked at exactly
              this moment. */}
          {caps.length === 0 ? (
            <span className={MUTED}>{m["capabilities.not_stated"]()}</span>
          ) : (
            <div className={CHIPS}>
              {caps.map((item) => (
                <Badge key={item}>{item.replace(/_/g, " ")}</Badge>
              ))}
            </div>
          )}
          {row.context_window ? (
            <span className={`${MUTED} whitespace-nowrap tabular-nums`}>
              {m["admin_models.discover.context_tokens"]({
                count: formatNumber(row.context_window),
              })}
            </span>
          ) : null}
        </div>
        <div className="flex flex-col gap-2 pl-6">
          <DiscoveryPrice
            row={selected.includes(row.upstream_model) ? effective(row) : row}
            exact={exact}
            selfHosted={chosenProviderSelfHosted}
            misfit={
              selected.includes(row.upstream_model) && priceMisfits(row)
                ? kindTitle(row.kind)
                : undefined
            }
          />
          {selected.includes(row.upstream_model) && row.kind !== "search" && (
            <Select
              label={m["admin_models.discover.kind.label"]()}
              value={kindChoice[row.upstream_model] ?? row.kind}
              onChange={(event) =>
                setKindChoice((current) => ({ ...current, [row.upstream_model]: event.target.value }))
              }
              hint={m["admin_models.discover.kind.found"]({ kind: kindTitle(row.kind) })}
            >
              {IMPORT_KINDS.map((kind) => (
                <option key={kind} value={kind}>
                  {kindTitle(kind)}
                </option>
              ))}
            </Select>
          )}
          {(row.warnings ?? []).map((warning) => (
            <div key={warning} className={MUTED}>
              <Badge tone="warn">{m["admin_models.discover.badge.server_warning"]()}</Badge>{" "}
              {/* i18n: server text — what the server probe found. */}
              {warning}
            </div>
          ))}
          {selected.includes(row.upstream_model) && needsManualPrice(row) && (
            <ManualPriceFields
              row={effective(row)}
              draft={manualPrices[row.upstream_model] ?? EMPTY_DRAFT}
              onChange={(next) =>
                setManualPrices((current) => ({ ...current, [row.upstream_model]: next }))
              }
            />
          )}
        </div>
      </li>
    );
  };

  return (
    <Dialog
      open={open}
      title={m["admin_models.discover.title"]()}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["admin_models.discover.close"]()}</Button>
          <Button
            variant="primary"
            busy={importModels.isPending}
            disabled={selected.length === 0 || !providerId || manualBlocked}
            onClick={() =>
              importModels.mutate(
                {
                  providerId,
                  models: selected.map((upstream_model) => {
                    const row = rowsById.get(upstream_model);
                    const manual_price =
                      row && needsManualPrice(row)
                        ? manualPricePayload(effective(row), manualPrices[upstream_model])
                        : undefined;
                    // Sent only when it differs from what discovery found.
                    const kind =
                      row && kindChoice[upstream_model] && kindChoice[upstream_model] !== row.kind
                        ? kindChoice[upstream_model]
                        : undefined;
                    return {
                      upstream_model,
                      ...(manual_price ? { manual_price } : {}),
                      ...(kind ? { kind } : {}),
                    };
                  }),
                  fillMissingPrices: fillMissing,
                  publicSource,
                },
                {
                  onSuccess: () => {
                    toast?.add({
                      title: m["admin_models.discover.toast_done"](),
                      type: "success",
                    });
                    setSelected([]);
                    forgetManualPrices();
                  },
                  onError: () =>
                    toast?.add({
                      title: m["admin_models.discover.toast_failed"](),
                      type: "error",
                    }),
                },
              )
            }
          >
            {m["admin_models.discover.import"]({ count: selected.length || "" })}
          </Button>
        </>
      }
    >
      <div className={FORM}>
        <Select
          label={m["admin_models.discover.provider"]()}
          value={providerId}
          onChange={(event) => {
            setProviderId(event.target.value);
            setSelected([]);
            forgetManualPrices();
            resetView();
          }}
        >
          <option value="">{m["admin_models.discover.choose_provider"]()}</option>
          {choices.map((provider) => (
            <option key={provider.id} value={provider.id}>
              {provider.name}
            </option>
          ))}
        </Select>

        {/* Off by default: a provider's own catalogue is the authority where one
            exists, and this is only needed for the APIs that publish nothing.
            Ticking it never overwrites a price the provider published, and each
            filled row is badged with its list — both facts the screen shows by
            doing rather than by explaining. The first version said all of that in
            three lines of prose above the list, on a dialog that has to fit a
            phone: the rationale belongs here, in the comment. */}
        <div className="flex flex-wrap items-end gap-x-4 gap-y-2">
          <Checkbox
            checked={fillMissing}
            onChange={(event) => {
              setFillMissing(event.target.checked);
              setSelected([]);
              forgetManualPrices();
            }}
            label={
              <>
                {m["admin_models.discover.fill_missing"]()}
                <span className={`${MUTED} ml-1`}>{m["admin_models.discover.community_gloss"]()}</span>
              </>
            }
          />
          <Select
            label={m["admin_models.discover.source"]()}
            value={publicSource}
            disabled={!fillMissing}
            onChange={(event) => {
              setPublicSource(event.target.value as PublicSource);
              setSelected([]);
              forgetManualPrices();
            }}
          >
            <option value="both">{m["admin_models.discover.source_both"]()}</option>
            <option value="litellm">{PUBLIC_LIST_NAMES.litellm}</option>
            <option value="models_dev">{PUBLIC_LIST_NAMES.models_dev}</option>
          </Select>
        </div>

        {providerId && discovery.isPending && (
          <Spinner label={m["admin_models.discover.asking"]()} />
        )}
        {discovery.error ? (
          <Notice tone="danger" title={m["admin_models.discover.load_error.title"]()}>
            {/* i18n: server text — the API's own error message. */}
            {byokErrorText(discovery.error, m["admin_models.unknown_error"]())}
          </Notice>
        ) : null}
        {importModels.error ? (
          <Notice tone="danger" title={m["admin_models.discover.toast_failed"]()}>
            {/* i18n: server text — the API's own error message. */}
            {byokErrorText(importModels.error, m["admin_models.unknown_error"]())}
          </Notice>
        ) : null}

            {importModels.data && (
              <Notice tone="info" title={m["admin_models.discover.import_finished"]()}>
                {importModels.data.results.map((result) => (
                  <div key={result.upstream_model}>
                    {result.imported
                      ? result.price_source === "reported"
                        ? m["admin_models.discover.result_imported_reported"]({
                            name: String(result.name),
                          })
                      : result.priced
                        ? result.price_source === "community"
                          ? m["admin_models.discover.result_imported_community"]({
                              // `name` can be null when the provider offered a
                              // model with no name to suggest; the string it
                              // would have interpolated is what the message gets.
                              name: String(result.name),
                            })
                          : result.price_source === "manual"
                            ? m["admin_models.discover.result_imported_manual"]({
                                name: String(result.name),
                              })
                            : m["admin_models.discover.result_imported_priced"]({
                                name: String(result.name),
                              })
                        : m["admin_models.discover.result_imported_unpriced"]({
                            name: String(result.name),
                          })
                      : // i18n: server text — the skip reason is the provider's.
                        m["admin_models.discover.result_skipped"]({
                          name: result.upstream_model,
                          reason: String(result.reason),
                        })}
                    {/* i18n: server text — a manual price the catalogue or the
                        community file outranked is the API's own sentence. A
                        skipped row's reason is already in the message above. */}
                    {result.imported && result.reason ? `: ${result.reason}` : ""}
                    {/* i18n: server text — what the server probe found. */}
                    {result.imported && (result.warnings ?? []).length > 0
                      ? `. ${(result.warnings ?? []).join(" ")}`
                      : ""}
                  </div>
                ))}
              </Notice>
            )}

        {discovery.data && (
          <>
            {/* Where the unpriced rows come from a server the administrator
                runs, the way out is the provider's type, not a price per
                model. Said once, at the place the question is being asked. */}
            {allRows.some(listedUnpriced) && !chosenProviderSelfHosted && (
              <Notice tone="info" title={m["admin_models.discover.own_server.title"]()}>
                {m["admin_models.discover.own_server.body"]()}{" "}
                <Link className="underline" to="/admin/providers">{m["admin_models.discover.own_server.link"]()}</Link>
              </Notice>
            )}
            {/* Why some prices are missing, for a provider that is not a
                server of one's own (those are reported below). */}
            {!discovery.data.server && (discovery.data.warnings ?? []).length > 0 && (
              <Notice tone="warn" title={m["admin_models.discover.warnings_title"]()}>
                {/* i18n: server text — what could not be read. */}
                {discovery.data.warnings.map((warning) => (
                  <div key={warning}>{warning}</div>
                ))}
              </Notice>
            )}
            {/* A self-hosted server's own identity, and what is wrong with it as a whole. */}
            {discovery.data.server && (
              <Notice
                tone={discovery.data.warnings.length > 0 ? "warn" : "info"}
                title={m["admin_models.discover.server_title"]({
                  server: discovery.data.server,
                })}
              >
                {/* i18n: server text — what the server probe found. */}
                {discovery.data.warnings.map((warning) => (
                  <div key={warning}>{warning}</div>
                ))}
                {discovery.data.warnings.length === 0 &&
                  m["admin_models.discover.server_ok"]()}
              </Notice>
            )}
            {/* The dangerous direction of drift: still served, no longer offered.
                These fail only when someone calls them. */}
            {discovery.data.missing_upstream.length > 0 && (
              <Notice tone="warn" title={m["admin_models.discover.missing_title"]()}>
                {/* Ours on the left, the id it asks for on the right. It read
                    "demo-model (gpt-4o-mini)", which looks like one model with
                    two names rather than one of ours aimed at an id the provider
                    does not have — and the id is the half you have to fix. The
                    arrow carries that direction in the space a sentence wanted
                    two lines for; the notice's own title already says what the
                    problem is, so the row does not repeat it. */}
                {discovery.data.missing_upstream.map((row) => (
                  <div key={row.id} className="flex flex-wrap items-baseline gap-x-2">
                    <Link to={`/admin/models/${row.id}`}>{row.name}</Link>
                    <span aria-hidden>→</span>
                    <code className={CODE}>{row.upstream_model}</code>
                    {/* A deactivated model cannot be called, so this row is a
                        tidy-up rather than a request waiting to fail. */}
                    {!row.is_active && <Badge>{m["admin_models.discover.badge.inactive"]()}</Badge>}
                    <span className="sr-only">{m["admin_models.discover.missing_sr"]()}</span>
                  </div>
                ))}
              </Notice>
            )}

            {/* Two sections, not one list: a search tier and a chat model are
                different things that answer the same prompt differently — one
                is metered per request with no rate, the other priced per
                million tokens. Mixing them made the search tiers look like
                unpriced models nobody could import. The kind tag on each
                discovered row is what splits them. */}
            {(() => {
              const chatRows = visibleRows.filter((row) => row.kind !== "search");
              const searchRows = visibleRows.filter((row) => row.kind === "search");
              return (
                <>
                  {allRows.length > 0 && (
                    <DiscoveryFilters
                      query={query}
                      onQuery={setQuery}
                      kinds={kinds}
                      activeKind={activeKind}
                      onKind={setKindFilter}
                      total={allRows.length}
                      shown={visibleRows.length}
                      selectedCount={selected.length}
                      selectedOnly={selectedOnly}
                      onSelectedOnly={setSelectedOnly}
                      canSelectShown={visiblePickable.length > 0}
                      allShownTicked={allShownTicked}
                      onToggleShown={toggleShown}
                    />
                  )}
                  {filtering && visibleRows.length === 0 && (
                    <div className="flex flex-wrap items-baseline gap-2" role="status">
                      <span>
                        {words.length > 0
                          ? m["admin_models.discover.no_match_query"]({ query: query.trim() })
                          : m["admin_models.discover.no_match"]()}
                      </span>
                      <Button
                        onClick={() => {
                          resetView();
                        }}
                      >
                        {m["admin_models.discover.clear_filters"]()}
                      </Button>
                    </div>
                  )}
                  {selectedRows.filter((row) => row.kind !== "search").length > 1 && (
                    <Select
                      label={m["admin_models.discover.kind.bulk"]()}
                      value=""
                      onChange={(event) => {
                        const kind = event.target.value;
                        if (kind === "") return;
                        setKindChoice((current) => {
                          const next = { ...current };
                          for (const row of selectedRows) {
                            if (row.kind !== "search") next[row.upstream_model] = kind;
                          }
                          return next;
                        });
                      }}
                    >
                      <option value="">{m["admin_models.discover.kind.bulk_choose"]()}</option>
                      {IMPORT_KINDS.map((kind) => (
                        <option key={kind} value={kind}>
                          {kindTitle(kind)}
                        </option>
                      ))}
                    </Select>
                  )}
                  {priceSourceRow && copyableCount > 1 && (
                    <div className="flex items-baseline gap-2">
                      {/* A provider with many models at one rate would
                          otherwise mean retyping the same figures per row. The
                          copy overwrites the other ticked rows' drafts, which
                          is what "apply" says; each row's own validation still
                          holds before the import can go. */}
                      <Button onClick={applyPriceToAll}>
                        {m["admin_models.discover.apply_to_all"]()}
                      </Button>
                    </div>
                  )}
                  {!(filtering && visibleRows.length === 0) &&
                    (chatRows.length === 0 ? (
                      searchRows.length === 0 && (
                        <p className={MUTED}>{m["admin_models.discover.empty"]()}</p>
                      )
                    ) : (
                      <ul
                        className="flex flex-col"
                        aria-label={m["admin_models.discover.caption_models"]({
                          count: chatRows.length,
                        })}
                      >
                        {chatRows.map(entry)}
                      </ul>
                    ))}
                  {searchRows.length > 0 && (
                    <div>
                      <h4 className={`${SUBHEADING} mb-1`}>
                        {m["admin_models.discover.search_models"]()}
                      </h4>
                      <p className={`${MUTED} mb-2 text-control`}>
                        {m["admin_models.discover.search_models_body"]()}
                      </p>
                      <ul
                        className="flex flex-col"
                        aria-label={m["admin_models.discover.caption_search_models"]({
                          count: searchRows.length,
                        })}
                      >
                        {searchRows.map(entry)}
                      </ul>
                    </div>
                  )}
                </>
              );
            })()}
          </>
        )}
      </div>
    </Dialog>
  );
}
