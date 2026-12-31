/**
 * Refresh prices from what the provider publishes now.
 *
 * Opened for a whole provider, or for one model (`modelId`). It shows what would
 * change first and writes nothing until the administrator confirms; what is
 * written is a new price from this moment, so requests already recorded keep the
 * rate they were charged at.
 */

import { Button, Dialog, Notice, Spinner, Table, formatMoney } from "@llmp/ui";
import type { Column } from "@llmp/ui";

import { useApplyPriceRefresh, usePriceRefreshPreview } from "../lib/admin";
import { MUTED } from "../lib/layout";
import { useOptionalToast } from "../lib/toast";
import type { PriceRefreshItem } from "../lib/types";
import { m } from "../paraglide/messages.js";

type Rates = NonNullable<PriceRefreshItem["current"]>;

export function rates(value: Rates | null | undefined): string {
  if (!value) return "—";
  const unit = (amount: string | null | undefined) =>
    amount == null ? "—" : formatMoney(amount, value.currency);
  // A unit a model is not charged by is stored as zero (a self-hosted server's
  // blank units are), so only a nonzero rate names the unit. Token rates, input
  // / output, are what is left.
  const charged = (amount: string | null | undefined) => amount != null && Number(amount) !== 0;
  if (charged(value.per_page)) return `${unit(value.per_page)} / page`;
  if (charged(value.per_minute)) return `${unit(value.per_minute)} / min`;
  if (charged(value.per_mchar)) return `${unit(value.per_mchar)} / Mchar`;
  if (charged(value.per_image) && Number(value.input_per_mtok) === 0)
    return `${unit(value.per_image)} / image`;
  return `${unit(value.input_per_mtok)} / ${unit(value.output_per_mtok)}`;
}

export function PriceRefreshDialog({
  providerId,
  providerName,
  modelId,
  modelName,
  onClose,
}: {
  providerId: string;
  providerName: string;
  /** Limit the refresh to this one model. */
  modelId?: string;
  modelName?: string;
  onClose: () => void;
}) {
  const preview = usePriceRefreshPreview(providerId);
  const apply = useApplyPriceRefresh();
  const toast = useOptionalToast();

  const items = (preview.data?.items ?? []).filter(
    (item) => modelId === undefined || item.model_id === modelId,
  );
  const changed = items.filter((item) => item.status === "changed");
  const left = items.length - changed.length;

  const columns: Column<PriceRefreshItem>[] = [
    {
      key: "model",
      header: m["price_refresh.column.model"](),
      // i18n: server text — the model's own name.
      render: (item) => item.name,
    },
    {
      key: "current",
      header: m["price_refresh.column.current"](),
      render: (item) => rates(item.current),
    },
    {
      key: "new",
      header: m["price_refresh.column.new"](),
      render: (item) => rates(item.new),
    },
  ];

  const submit = () =>
    apply.mutate(
      { providerId, modelIds: changed.map((item) => item.model_id) },
      {
        onSuccess: () => {
          toast?.add({ title: m["price_refresh.toast.done"](), type: "success" });
          onClose();
        },
        onError: () =>
          toast?.add({ title: m["price_refresh.toast.failed"](), type: "error" }),
      },
    );

  const single = items.length === 1 ? items[0] : undefined;
  return (
    <Dialog
      open
      title={
        modelId !== undefined
          ? m["price_refresh.title_model"]({ model: modelName ?? "" })
          : m["price_refresh.title"]({ provider: providerName })
      }
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["price_refresh.close"]()}</Button>
          <Button
            variant="primary"
            busy={apply.isPending}
            disabled={changed.length === 0}
            onClick={submit}
          >
            {m["price_refresh.apply"]({ count: changed.length })}
          </Button>
        </>
      }
    >
      <p className={`${MUTED} mb-3`}>{m["price_refresh.intro"]()}</p>
      {preview.isPending ? (
        <Spinner />
      ) : preview.error ? (
        <Notice tone="danger" title={m["price_refresh.load_error"]()}>
          {/* i18n: server text — the API's own error message. */}
          {preview.error instanceof Error ? preview.error.message : ""}
        </Notice>
      ) : (
        <>
          {changed.length > 0 ? (
            <Table
              columns={columns}
              rows={changed}
              rowKey={(item) => item.model_id}
              caption={m["price_refresh.caption"]()}
            />
          ) : (
            <Notice tone="info" title={m["price_refresh.nothing"]()}>
              {single?.status === "not_listed"
                ? m["price_refresh.not_listed"]()
                : single?.status === "unpriced"
                  ? m["price_refresh.unpriced"]()
                  : null}
            </Notice>
          )}
          {left > 0 && changed.length > 0 && (
            <p className={`${MUTED} mt-3`}>
              {m["price_refresh.left_alone"]({ count: left })}
            </p>
          )}
        </>
      )}
    </Dialog>
  );
}
