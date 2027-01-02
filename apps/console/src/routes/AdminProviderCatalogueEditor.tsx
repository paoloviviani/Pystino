import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router";
import {
  Button,
  Card,
  Disclosure,
  Input,
  Notice,
  Select,
  Spinner,
  Textarea,
  useToast,
} from "@llmp/ui";
import { PageHeader } from "../components/PageHeader";
import { ProvidersTabs } from "../components/ProvidersTabs";
import {
  useCatalogueEntry,
  useCreateCatalogueEntry,
  useProviderPlugins,
  useSaveCatalogueEntry,
  useValidateCatalogueEntry,
} from "../lib/admin";
import { FORM, FORM_ROW, PAGE, ROW_ACTIONS } from "../lib/layout";
import { m } from "../paraglide/messages.js";

type Mode = "form" | "yaml";
type TriBool = "" | "true" | "false";

interface FormState {
  id: string;
  name: string;
  plugin: string;
  baseUrl: string;
  prefix: string;
  description: string;
  region: string;
  regionNote: string;
  modelsDevTag: string;
  priceFileTag: string;
  thinkingField: string;
  zdr: TriBool;
  trainsOnCustomerData: TriBool;
  retentionNote: string;
}

const EMPTY_FORM: FormState = {
  id: "",
  name: "",
  plugin: "generic",
  baseUrl: "",
  prefix: "",
  description: "",
  region: "",
  regionNote: "",
  modelsDevTag: "",
  priceFileTag: "",
  thinkingField: "",
  zdr: "",
  trainsOnCustomerData: "",
  retentionNote: "",
};

const TEMPLATES: { label: string; form: Partial<FormState>; yaml: string }[] = [
  {
    label: "Blank",
    form: {
      id: "my-provider",
      name: "My Provider",
      plugin: "generic",
      baseUrl: "https://api.example.com/v1",
    },
    yaml: "id: my-provider\nname: My Provider\nplugin: generic\nbase_url: https://api.example.com/v1\n",
  },
  {
    label: "API lists prices",
    form: {
      id: "my-priced-api",
      name: "My Priced API",
      plugin: "generic",
      baseUrl: "https://api.example.com/v1",
    },
    yaml: [
      "id: my-priced-api",
      "name: My Priced API",
      "plugin: generic",
      "base_url: https://api.example.com/v1",
      "model_list:",
      "  currency: USD",
      "  price_per: million_tokens",
      "  fields:",
      "    input_price: pricing.prompt",
      "    output_price: pricing.completion",
      "    cache_read_price: pricing.input_cache_read",
      "    context_window: context_length",
      "    max_output_tokens: max_output_length",
    ].join("\n"),
  },
  {
    label: "Public price lists",
    form: {
      id: "my-public-prices",
      name: "My Public Prices Provider",
      plugin: "generic",
      baseUrl: "https://api.example.com/v1",
    },
    yaml: [
      "id: my-public-prices",
      "name: My Public Prices Provider",
      "plugin: generic",
      "base_url: https://api.example.com/v1",
      "models_dev_tag: ''",
      "price_file_tag: ''",
    ].join("\n"),
  },
  {
    label: "Self-hosted / thinking",
    form: {
      id: "my-self-hosted",
      name: "My Self-Hosted Server",
      plugin: "generic",
      baseUrl: "http://localhost:11434/v1",
      thinkingField: "reasoning",
    },
    yaml: [
      "id: my-self-hosted",
      "name: My Self-Hosted Server",
      "plugin: generic",
      "base_url: http://localhost:11434/v1",
      "thinking_field: reasoning",
    ].join("\n"),
  },
  {
    label: "Anthropic-compatible",
    form: {
      id: "my-anthropic-api",
      name: "My Anthropic-Compatible API",
      plugin: "anthropic",
      baseUrl: "https://api.example.com",
    },
    yaml: [
      "id: my-anthropic-api",
      "name: My Anthropic-Compatible API",
      "plugin: anthropic",
      "base_url: https://api.example.com",
    ].join("\n"),
  },
];

function formToPayload(form: FormState, isCreate: boolean): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    id: form.id.trim(),
  };
  if (isCreate || form.name.trim()) payload.name = form.name.trim();
  if (isCreate || form.plugin) payload.plugin = form.plugin;
  if (form.baseUrl.trim()) payload.base_url = form.baseUrl.trim();
  if (form.prefix.trim()) payload.prefix = form.prefix.trim();
  if (form.description.trim()) payload.description = form.description.trim();
  if (form.region.trim()) payload.region = form.region.trim();
  if (form.regionNote.trim()) payload.region_note = form.regionNote.trim();
  if (form.modelsDevTag.trim()) payload.models_dev_tag = form.modelsDevTag.trim();
  if (form.priceFileTag.trim()) payload.price_file_tag = form.priceFileTag.trim();
  if (form.thinkingField) payload.thinking_field = form.thinkingField;

  const retention: Record<string, unknown> = {};
  if (form.zdr !== "") retention.zero_data_retention = form.zdr === "true";
  if (form.trainsOnCustomerData !== "") {
    retention.trains_on_customer_data = form.trainsOnCustomerData === "true";
  }
  if (form.retentionNote.trim()) retention.note = form.retentionNote.trim();
  if (Object.keys(retention).length > 0) payload.retention = retention;

  return payload;
}

export function AdminProviderCatalogueEditor({
  mode: pageMode,
}: {
  mode: "create" | "edit";
}) {
  const navigate = useNavigate();
  const { entryId } = useParams<{ entryId: string }>();
  const toast = useToast();
  const isCreate = pageMode === "create";

  const plugins = useProviderPlugins();
  const detail = useCatalogueEntry(isCreate ? undefined : entryId);
  const create = useCreateCatalogueEntry();
  const save = useSaveCatalogueEntry();
  const validate = useValidateCatalogueEntry();

  const [editorMode, setEditorMode] = useState<Mode>("form");
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [yamlText, setYamlText] = useState("");
  const [hydrated, setHydrated] = useState(false);
  const [validationState, setValidationState] = useState<{
    valid: boolean;
    errors: string[];
  } | null>(null);

  useEffect(() => {
    if (isCreate || hydrated || !detail.data) return;
    const e = detail.data.entry;
    setForm({
      id: e.id,
      name: e.name,
      plugin: e.plugin,
      baseUrl: e.base_url ?? "",
      prefix: e.prefix ?? "",
      description: e.description ?? "",
      region: e.region ?? "",
      regionNote: e.region_note ?? "",
      modelsDevTag: e.models_dev_tag ?? "",
      priceFileTag: e.price_file_tag ?? "",
      thinkingField: e.thinking_field ?? "",
      zdr:
        e.retention.zero_data_retention === null ||
        e.retention.zero_data_retention === undefined
          ? ""
          : e.retention.zero_data_retention
            ? "true"
            : "false",
      trainsOnCustomerData:
        e.retention.trains_on_customer_data === null ||
        e.retention.trains_on_customer_data === undefined
          ? ""
          : e.retention.trains_on_customer_data
            ? "true"
            : "false",
      retentionNote: e.retention.note ?? "",
    });
    setYamlText(detail.data.yaml);
    setHydrated(true);
  }, [detail.data, hydrated, isCreate]);

  const inferencePlugins = (plugins.data ?? []).filter(
    (p) => p.kind === "provider" || p.kind === "router",
  );
  const chosenPlugin = inferencePlugins.find((p) => p.name === form.plugin);
  const pending = create.isPending || save.isPending;

  const switchToYaml = () => {
    setValidationState(null);
    const payload = formToPayload(form, isCreate);
    if (!payload.id) {
      setEditorMode("yaml");
      return;
    }
    validate.mutate(
      { entry: payload },
      {
        onSuccess: (res) => {
          if (res.normalized_yaml) setYamlText(res.normalized_yaml);
          setEditorMode("yaml");
        },
        onError: () => setEditorMode("yaml"),
      },
    );
  };

  const handleValidate = () => {
    setValidationState(null);
    const body =
      editorMode === "yaml"
        ? { yaml: yamlText }
        : { entry: formToPayload(form, isCreate) };
    validate.mutate(body, {
      onSuccess: (res) => {
        setValidationState({ valid: res.valid, errors: res.errors });
        if (res.valid && res.normalized_yaml && editorMode === "form") {
          setYamlText(res.normalized_yaml);
        }
      },
      onError: (err) =>
        setValidationState({ valid: false, errors: [err.message] }),
    });
  };

  const handleSave = () => {
    setValidationState(null);
    const body =
      editorMode === "yaml"
        ? { yaml: yamlText }
        : { entry: formToPayload(form, isCreate) };

    const onSuccess = () => {
      toast.add({
        title: "Catalogue entry saved — active immediately",
        type: "ok",
      });
      navigate("/admin/providers/catalogue");
    };
    const onError = (err: Error) => {
      setValidationState({ valid: false, errors: [err.message] });
    };

    if (isCreate) {
      create.mutate(body, { onSuccess, onError });
    } else if (entryId) {
      save.mutate({ entryId, body }, { onSuccess, onError });
    }
  };

  if (!isCreate && detail.isLoading) {
    return (
      <div className="flex justify-center py-12">
        <Spinner />
      </div>
    );
  }

  return (
    <div className={PAGE}>
      <PageHeader
        title={
          isCreate
            ? m["admin_catalogue.editor.create_title"]()
            : `${m["admin_catalogue.editor.edit_title"]()} — ${entryId ?? ""}`
        }
        subtitle={m["admin_catalogue.editor.subtitle"]()}
        actions={
          <div className="flex gap-2">
            <Button
              variant="secondary"
              onClick={() => navigate("/admin/providers/catalogue")}
            >
              Cancel
            </Button>
            <Button
              variant="secondary"
              onClick={handleValidate}
              disabled={validate.isPending}
            >
              {m["admin_catalogue.action.validate"]()}
            </Button>
            <Button onClick={handleSave} disabled={pending}>
              Save
            </Button>
          </div>
        }
      />

      <ProvidersTabs tab="catalogue" />

      {isCreate && (
        <div className="flex flex-wrap gap-2">
          {TEMPLATES.map((tpl) => (
            <Button
              key={tpl.label}
              variant="secondary"
              size="sm"
              onClick={() => {
                setForm({ ...EMPTY_FORM, ...tpl.form });
                setYamlText(tpl.yaml);
                setEditorMode("form");
                setValidationState(null);
              }}
            >
              {tpl.label}
            </Button>
          ))}
        </div>
      )}

      {validationState && (
        <Notice tone={validationState.valid ? "info" : "danger"}>
          {validationState.valid
            ? m["admin_catalogue.editor.valid"]()
            : validationState.errors.join("\n")}
        </Notice>
      )}

      <div className="flex gap-2">
        <Button
          variant={editorMode === "form" ? "primary" : "secondary"}
          size="sm"
          onClick={() => setEditorMode("form")}
        >
          {m["admin_catalogue.editor.mode_form"]()}
        </Button>
        <Button
          variant={editorMode === "yaml" ? "primary" : "secondary"}
          size="sm"
          onClick={switchToYaml}
        >
          {m["admin_catalogue.editor.mode_yaml"]()}
        </Button>
      </div>

      {editorMode === "yaml" ? (
        <Card title={m["admin_catalogue.editor.yaml_card"]()}>
          <div className={FORM}>
            <Textarea
              label={m["admin_catalogue.editor.yaml_card"]()}
              rows={22}
              className="font-mono text-small"
              value={yamlText}
              onChange={(e) => {
                setYamlText(e.target.value);
                setValidationState(null);
              }}
              placeholder={
                "providers:\n  - id: my-provider\n    name: My Provider\n    plugin: generic\n    base_url: https://api.example.com/v1"
              }
            />
          </div>
        </Card>
      ) : (
        <div className={FORM}>
          <Card title={m["admin_catalogue.editor.identity_card"]()}>
            <div className={FORM}>
              <div className={FORM_ROW}>
                <Input
                  label={m["admin_catalogue.field.id"]()}
                  value={form.id}
                  disabled={!isCreate}
                  onChange={(e) => setForm({ ...form, id: e.target.value })}
                  placeholder="my-provider"
                />
                <Input
                  label={m["admin_catalogue.field.name"]()}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="My Provider"
                />
                <Select
                  label={m["admin_catalogue.field.plugin"]()}
                  value={form.plugin}
                  onChange={(e) => setForm({ ...form, plugin: e.target.value })}
                >
                  {inferencePlugins.map((p) => (
                    <option key={p.name} value={p.name}>
                      {p.label}
                    </option>
                  ))}
                </Select>
              </div>
              <div className={FORM_ROW}>
                <Input
                  label={m["admin_catalogue.field.base_url"]()}
                  value={form.baseUrl}
                  onChange={(e) => setForm({ ...form, baseUrl: e.target.value })}
                  placeholder="https://api.example.com/v1"
                />
                <Input
                  label={m["admin_catalogue.field.prefix"]()}
                  value={form.prefix}
                  onChange={(e) => setForm({ ...form, prefix: e.target.value })}
                  placeholder="optional/"
                />
              </div>
              <Input
                label={m["admin_catalogue.field.description"]()}
                value={form.description}
                onChange={(e) =>
                  setForm({ ...form, description: e.target.value })
                }
              />
            </div>
          </Card>

          <Card title={m["admin_catalogue.editor.pricing_card"]()}>
            <div className={FORM_ROW}>
              {!chosenPlugin?.self_hosted && (
                <Input
                  label={m["admin_catalogue.field.models_dev_tag"]()}
                  value={form.modelsDevTag}
                  onChange={(e) =>
                    setForm({ ...form, modelsDevTag: e.target.value })
                  }
                />
              )}
              <Input
                label={m["admin_catalogue.field.price_file_tag"]()}
                value={form.priceFileTag}
                onChange={(e) =>
                  setForm({ ...form, priceFileTag: e.target.value })
                }
              />
              {chosenPlugin?.takes_thinking_field !== false && (
                <Select
                  label={m["admin_catalogue.field.thinking_field"]()}
                  value={form.thinkingField}
                  onChange={(e) =>
                    setForm({ ...form, thinkingField: e.target.value })
                  }
                >
                  <option value="">Unchanged</option>
                  <option value="reasoning_content">reasoning_content</option>
                  <option value="reasoning">reasoning</option>
                  <option value="reasoning_text">reasoning_text</option>
                </Select>
              )}
            </div>
          </Card>

          <Disclosure summary={m["admin_catalogue.editor.compliance_card"]()}>
            <div className={FORM}>
              <div className={FORM_ROW}>
                <Input
                  label={m["admin_catalogue.field.region"]()}
                  value={form.region}
                  onChange={(e) => setForm({ ...form, region: e.target.value })}
                  placeholder="eu, us, global..."
                />
                <Select
                  label={m["admin_catalogue.field.zdr"]()}
                  value={form.zdr}
                  onChange={(e) =>
                    setForm({ ...form, zdr: e.target.value as TriBool })
                  }
                >
                  <option value="">Unknown</option>
                  <option value="true">Yes</option>
                  <option value="false">No</option>
                </Select>
                <Select
                  label={m["admin_catalogue.field.trains"]()}
                  value={form.trainsOnCustomerData}
                  onChange={(e) =>
                    setForm({
                      ...form,
                      trainsOnCustomerData: e.target.value as TriBool,
                    })
                  }
                >
                  <option value="">Unknown</option>
                  <option value="true">Yes</option>
                  <option value="false">No</option>
                </Select>
              </div>
              <Textarea
                rows={2}
                label={m["admin_catalogue.field.region_note"]()}
                value={form.regionNote}
                onChange={(e) =>
                  setForm({ ...form, regionNote: e.target.value })
                }
              />
              <Textarea
                rows={2}
                label={m["admin_catalogue.field.retention_note"]()}
                value={form.retentionNote}
                onChange={(e) =>
                  setForm({ ...form, retentionNote: e.target.value })
                }
              />
            </div>
          </Disclosure>

          {!isCreate && detail.data && (
            <Disclosure summary={m["admin_catalogue.editor.current_yaml"]()}>
              <pre className="overflow-x-auto font-mono text-small">
                {detail.data.yaml}
              </pre>
            </Disclosure>
          )}
        </div>
      )}

      <div className={ROW_ACTIONS}>
        <Button
          variant="secondary"
          onClick={() => navigate("/admin/providers/catalogue")}
        >
          Cancel
        </Button>
        <Button onClick={handleSave} disabled={pending}>
          Save
        </Button>
      </div>
    </div>
  );
}
