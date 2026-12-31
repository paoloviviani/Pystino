import { Disclosure } from "@llmp/ui";
import type { ReactNode } from "react";

import { m } from "../paraglide/messages.js";

export interface AboutServerProps {
  /** The summary line. Defaults to "About this server". */
  title?: string;
  children: ReactNode;
}

/**
 * Developer detail, folded away: a build hash, a file name, a command to run, an endpoint.
 *
 * An administrator who runs the server needs these now and then; the one who just manages users and
 * models should not meet them on the page they open every day. A native `<details>`, so it is
 * keyboard-operable and announced without any code here, and closed until someone asks.
 */
export function AboutServer({ title, children }: AboutServerProps) {
  return (
    <Disclosure summary={title ?? m["about_server.title"]()}>
      <div className="flex flex-col gap-1.5 text-dense text-ink-muted [overflow-wrap:anywhere]">
        {children}
      </div>
    </Disclosure>
  );
}
