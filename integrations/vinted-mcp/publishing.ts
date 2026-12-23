import { runtimeRequire } from "../vinted-core/auth/utils";

/** Uses the shared, installed browser adapter so the two MCPs have the same
 * approval hashes, photo validation and durable single-submission behavior.
 * Arguments travel over stdin, never through a shell or process command line.
 */
export function handlePublishing(name: string, args: any): Promise<any> {
  const { spawn } = runtimeRequire("node:child_process");
  const python = process.env.VINTED_LISTING_PYTHON || "/opt/flipboard/.venv/bin/python";
  return new Promise((resolve, reject) => {
    const child = spawn(python, ["-m", "skelbiu_mcp.publishing", "--platform", "vinted", name], {
      stdio: ["pipe", "pipe", "pipe"], env: { ...process.env }
    });
    let output = "";
    let error = "";
    const timer = setTimeout(() => { child.kill("SIGTERM"); reject(new Error("Listing tool timed out; inspect publication status before retrying.")); }, 240000);
    child.stdout.on("data", (data: any) => { output += data.toString(); if (output.length > 2000000) child.kill(); });
    child.stderr.on("data", (data: any) => { error += data.toString(); if (error.length > 20000) error = error.slice(-20000); });
    child.on("error", () => { clearTimeout(timer); reject(new Error("Shared listing adapter unavailable. Set VINTED_LISTING_PYTHON to the installed Flipboard Python.")); });
    child.on("close", (code: number) => {
      clearTimeout(timer);
      if (code !== 0) {
        // The last exception line is sufficient; do not expose browser logs.
        const message = error.trim().split("\n").at(-1) || "Listing adapter failed";
        reject(new Error(message.slice(0, 500)));
        return;
      }
      try { resolve(JSON.parse(output)); } catch { reject(new Error("Invalid listing adapter response; inspect status before retrying.")); }
    });
    child.stdin.on("error", () => undefined);
    child.stdin.end(JSON.stringify(args));
  });
}

export const publishingTools = [
  { name: "get_listing_snapshot", description: "Read the original vinted.lt listing's own photo gallery and structured attributes from its visible page. Excludes profile and recommendation images. No mutation, credentials or hidden listing APIs.",
    inputSchema: { type: "object", properties: { url: { type: "string" } }, required: ["url"], additionalProperties: false },
    annotations: { readOnlyHint: true, openWorldHint: true } },
  { name: "inspect_listing_form", description: "Inspect the authenticated vinted.lt account and category-specific listing fields using the normal browser form. Does not save or publish a listing. Shared browser adapter requires VINTED_LISTING_PYTHON (default installed Flipboard Python).",
    inputSchema: { type: "object", properties: { title: { type: "string" }, category: { type: "array", items: { type: "string" } }, attributes: { type: "object", additionalProperties: { type: "string" } } }, additionalProperties: false },
    annotations: { readOnlyHint: true, openWorldHint: true } },
  { name: "prepare_listing", description: "Create a durable LOCAL preview without publishing. listing requires title, description, EUR price/currency, category path, condition, attributes, parcel_size, verified account, stable request_id for this physical item, ordered photos [{path,sha256}]. Show the exact details and photos to the user for approval before publish_listing. vinted.lt only.",
    inputSchema: { type: "object", properties: { listing: { type: "object", additionalProperties: true } }, required: ["listing"], additionalProperties: false },
    annotations: { readOnlyHint: false, destructiveHint: false, openWorldHint: false } },
  { name: "publish_listing", description: "Publish a prepared listing ONLY after the user approves its exact price, details, account and photos. Uses the normal browser form and submits once. No promotion purchases. Uncertain results require manual reconciliation; never resubmit them. Durable across server restarts. vinted.lt only.",
    inputSchema: { type: "object", properties: { draft_id: { type: "string" }, approval_hash: { type: "string" } }, required: ["draft_id", "approval_hash"], additionalProperties: false },
    annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true } }
];
