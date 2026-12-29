import { Button, Dialog, Input, Notice } from "@llmp/ui";
import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiError } from "../lib/api";
import { useChangePassword } from "../lib/queries";
import { useOptionalToast } from "../lib/toast";
import type { Me } from "../lib/types";
import { m } from "../paraglide/messages.js";

/** The gateway's own floor, repeated so a short password is said at the field. */
const MIN_LENGTH = 10;

/**
 * Changing your own password in the bundled Authelia, giving the current one.
 *
 * Passwords live in this component and in the mutation's variables, and in
 * neither after it closes: every close clears the fields and resets the
 * mutation, which has no cache time of its own.
 */
export function ChangePasswordDialog({
  me,
  open,
  onClose,
}: {
  me: Me;
  open: boolean;
  onClose: () => void;
}) {
  const change = useChangePassword();
  const toast = useOptionalToast();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [repeat, setRepeat] = useState("");
  const [signOutOthers, setSignOutOthers] = useState(false);
  // Field errors wait for a first attempt: nobody is told their password is
  // too short while still typing it.
  const [attempted, setAttempted] = useState(false);
  const [error, setError] = useState<{ title: string; message: string } | null>(null);
  const form = useRef<HTMLFormElement>(null);

  // Counted in code points, as the gateway counts.
  const tooShort = [...next].length < MIN_LENGTH;
  const mismatch = next !== repeat;

  const focusField = (name: "current" | "new" | "repeat") =>
    (form.current?.elements.namedItem(name) as HTMLInputElement | null)?.focus();

  const clearFields = () => {
    setCurrent("");
    setNext("");
    setRepeat("");
    // Emptied by us, so not something to complain about at the fields.
    setAttempted(false);
  };

  const close = () => {
    // Not while the request is out: closing would drop its answer, and the
    // reader would not know which password they now have.
    if (change.isPending) return;
    clearFields();
    setSignOutOthers(false);
    setError(null);
    change.reset();
    onClose();
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setAttempted(true);
    setError(null);
    const invalid = !current ? "current" : tooShort ? "new" : mismatch ? "repeat" : null;
    if (invalid) focusField(invalid);
    if (invalid || change.isPending) return;
    change.mutate(
      { current_password: current, new_password: next, sign_out_others: signOutOthers },
      {
        onSuccess: () => {
          toast?.add({ title: m["shell.password.done"](), type: "success" });
          clearFields();
          setSignOutOthers(false);
          change.reset();
          onClose();
        },
        onError: (caught: unknown) => {
          const title = m["shell.password.error_title"]();
          // A dropped connection, or an error page that is not the gateway's:
          // the change may have gone through.
          if (!(caught instanceof ApiError) || (caught.status >= 500 && !caught.fromGateway)) {
            setError({
              title: m["shell.password.unconfirmed_title"](),
              message: m["shell.password.unconfirmed"](),
            });
            return;
          }
          if (caught.code === "sessions_not_ended") {
            clearFields();
            change.reset();
            // i18n: server text — the API's own error message.
            setError({ title: m["shell.password.done"](), message: caught.message });
            return;
          }
          if (caught.code === "wrong_password") {
            setCurrent("");
            setAttempted(false);
            focusField("current");
          }
          // i18n: server text — the API's own error message.
          setError({ title, message: caught.message });
        },
      },
    );
  };

  return (
    <Dialog
      open={open}
      title={m["shell.password.title"]()}
      onClose={close}
    >
      <form ref={form} noValidate onSubmit={submit} className="flex max-w-md flex-col gap-4">
        {error ? (
          <Notice tone="danger" title={error.title}>
            {error.message}
          </Notice>
        ) : null}
        {/* For password managers, which save an entry under this login. */}
        <input
          type="text"
          autoComplete="username"
          value={me.bundled_login ?? ""}
          readOnly
          tabIndex={-1}
          aria-hidden="true"
          className="sr-only"
        />
        <Input
          label={m["shell.password.current"]()}
          type="password"
          name="current"
          autoComplete="current-password"
          required
          value={current}
          error={attempted && !current ? m["shell.password.current_required"]() : undefined}
          onChange={(event) => setCurrent(event.target.value)}
        />
        <Input
          label={m["shell.password.new"]()}
          type="password"
          name="new"
          autoComplete="new-password"
          required
          value={next}
          hint={m["shell.password.new_hint"]()}
          error={attempted && tooShort ? m["shell.password.too_short"]() : undefined}
          onChange={(event) => setNext(event.target.value)}
        />
        <Input
          label={m["shell.password.repeat"]()}
          type="password"
          name="repeat"
          autoComplete="new-password"
          required
          value={repeat}
          error={attempted && mismatch ? m["shell.password.mismatch"]() : undefined}
          onChange={(event) => setRepeat(event.target.value)}
        />
        <label className="flex cursor-pointer items-start gap-2 text-body">
          <input
            type="checkbox"
            className="mt-1 accent-accent"
            checked={signOutOthers}
            onChange={(event) => setSignOutOthers(event.target.checked)}
          />
          <span>
            {m["shell.password.sign_out_others"]()}
            <span className="block text-dense text-ink-faint">
              {me.chat_enabled
                ? m["shell.password.sign_out_others_hint_chat"]()
                : m["shell.password.sign_out_others_hint"]()}
            </span>
          </span>
        </label>
        {/* Inside the form rather than in the dialog's footer, so that the
            submit button is the form's own and Enter reaches it. */}
        <div className="flex flex-wrap justify-end gap-2">
          <Button onClick={close} disabled={change.isPending}>
            {m["shell.password.cancel"]()}
          </Button>
          <Button type="submit" variant="primary" busy={change.isPending}>
            {m["shell.password.save"]()}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
