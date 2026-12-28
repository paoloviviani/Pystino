import { Button } from "@llmp/ui";
import { useState } from "react";
import { CODE, SECRET, SECRET_DETAIL, SECRET_ROW } from "../lib/layout";
import { Message } from "./Message";
import { m } from "../paraglide/messages.js";

/**
 * Where "how it works" points: the published documentation, not this deployment.
 *
 * Whether a deployment serves the documentation at all is the operator's
 * choice (the full stack does, under /docs/pystino/; a Pystino-only deployment
 * does not), so a same-origin relative link would be a 404 on some installs
 * and the console cannot tell which. The published site (GitHub Pages, built
 * from docs/ by mkdocs) is the one address that is the same everywhere. The
 * anchor is the heading in docs/coding-agents.md and has to move with it.
 */
export const OPENCODE_DOCS_URL =
  "https://paoloviviani.github.io/Pystino/coding-agents/" +
  "#point-opencode-at-the-gateway-with-a-script";

/**
 * The OpenAI-compatible base URL for coding agents (Cline, Continue, Cursor,
 * Aider, OpenAI SDKs). Always ends in `/v1` because those clients append
 * `/models` and `/chat/completions` to the configured base URL.
 */
export function openaiBaseUrl(): string {
  return `${window.location.origin}/v1`;
}

/**
 * The Anthropic-compatible base URL (e.g. Claude Code). No `/v1` suffix
 * because Anthropic clients append `/v1/messages` themselves.
 */
export function anthropicBaseUrl(): string {
  return window.location.origin;
}

/**
 * The one-liner that points opencode at this gateway.
 *
 * The origin is the console's own: the script is served by the gateway, so the
 * address a person is looking at is the address that works from their terminal,
 * with no setting to get wrong. It holds no secret, so showing it before a key
 * exists is fine; the script asks for the key itself.
 */
export function opencodeCommand(): string {
  return `curl -fsSL ${window.location.origin}/opencode/install.sh | bash`;
}

/**
 * "Use an API key with coding agents": shows the OpenAI-compatible `/v1`
 * endpoint (for Cline, Continue, Cursor, Aider, etc.), the Anthropic origin
 * (for Claude Code), how to list exact model IDs, and the opencode setup
 * one-liner. Shown beside the key list and again in the dialog that shows a
 * freshly minted key, which is the moment someone has a key and needs to know
 * where to point their client.
 */
export function OpencodeSetup({ heading }: { heading?: string }) {
  const [copiedTarget, setCopiedTarget] = useState<"command" | "endpoint" | null>(null);
  const [clipboardFailed, setClipboardFailed] = useState(false);
  const command = opencodeCommand();
  const baseUrl = openaiBaseUrl();
  const anthropicUrl = anthropicBaseUrl();

  const copyText = async (text: string, target: "command" | "endpoint") => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedTarget(target);
      setClipboardFailed(false);
    } catch {
      // No clipboard API on an insecure origin, or permission denied. The
      // text is selectable either way; say so rather than let the button look
      // as if it worked.
      setCopiedTarget(null);
      setClipboardFailed(true);
    }
  };

  return (
    <div className={heading ? "grid gap-3 border-t border-line pt-4" : "grid gap-3"}>
      {heading ? <h3 className="text-body font-semibold">{heading}</h3> : null}

      <p className={SECRET_DETAIL}>{m["opencode_setup.endpoint_intro"]()}</p>
      <div className={SECRET_ROW}>
        <code className={SECRET} aria-label={m["opencode_setup.endpoint_aria"]()}>
          {baseUrl}
        </code>
        <Button onClick={() => copyText(baseUrl, "endpoint")}>
          {copiedTarget === "endpoint" ? m["opencode_setup.copied"]() : m["opencode_setup.copy"]()}
        </Button>
      </div>
      <p className={SECRET_DETAIL}>
        <Message
          message={m["opencode_setup.endpoint_detail"]}
          markup={{ code: (children) => <code className={CODE}>{children}</code> }}
          inputs={{
            anthropicUrl,
            modelsUrl: `${baseUrl}/models`,
          }}
        />
      </p>

      <p className={SECRET_DETAIL}>{m["opencode_setup.intro"]()}</p>
      <div className={SECRET_ROW}>
        <code className={SECRET} aria-label={m["opencode_setup.command_aria"]()}>
          {command}
        </code>
        <Button onClick={() => copyText(command, "command")}>
          {copiedTarget === "command" ? m["opencode_setup.copied"]() : m["opencode_setup.copy"]()}
        </Button>
      </div>
      {clipboardFailed && (
        <p className="text-body text-warn">{m["opencode_setup.clipboard_unavailable"]()}</p>
      )}
      <p className={SECRET_DETAIL}>
        <Message
          message={m["opencode_setup.detail"]}
          markup={{
            link: (children) => (
              <a
                href={OPENCODE_DOCS_URL}
                target="_blank"
                rel="noreferrer noopener"
                className="text-ink underline underline-offset-2 hover:text-ink-muted"
              >
                {children}
              </a>
            ),
          }}
        />
      </p>
    </div>
  );
}
