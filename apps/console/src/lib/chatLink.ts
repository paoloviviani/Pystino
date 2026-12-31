/**
 * The chat's address as a link target, or null when there is none to offer.
 *
 * `GATEWAY_CHAT__URL` is free text an operator typed, and it ends up in an
 * `href`: only an http(s) address or a path on this origin passes, the same
 * shapes the gateway accepts for its own redirect (`chat_usage_url`).
 */
export function chatLink(chatUrl: string | undefined): string | null {
  const url = chatUrl?.trim() ?? "";
  return /^(https?:\/\/|\/(?!\/))/.test(url) ? url : null;
}
