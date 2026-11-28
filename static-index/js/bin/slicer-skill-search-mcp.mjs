#!/usr/bin/env node
// MCP server (stdio) that searches a published slicer-skill static index.
//
// Unlike slicer-skill-search-mcp.py it needs no local clones or index builds:
// it reads what each query needs from the bundle with Range requests and keeps
// it in a local cache directory.
//
//   slicer-skill-search-mcp                                   # the published index
//   slicer-skill-search-mcp --bundle ./static-bundle          # local directory
//
// Options:
//   --bundle URL|DIR   bundle root (or env SLICER_SKILL_INDEX; default the index
//                      published daily at https://pieper.github.io/slicer-skill)
//   --cache-dir DIR    persistent cache (default ~/.cache/slicer-skill-static-index;
//                      "none" to disable)
//   --no-vectors       lexical search only (skips loading the embedding model)
//   --dtype fp32|q8    query embedding model precision (default fp32: exact)
//
// Claude Code:  claude mcp add slicer-skill-static -- node <path>/bin/slicer-skill-search-mcp.mjs

import os from "node:os";
import path from "node:path";

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

import { Bundle } from "../src/bundle.js";
import { transformersEmbedder } from "../src/embed.js";
import { toolSpecs } from "../src/mcp-tools.js";
import { FsBackend } from "../src/store.js";

/** Published daily by .github/workflows/publish-static-index.yml. */
const PUBLISHED = "https://pieper.github.io/slicer-skill";

function arg(name, dflt) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : dflt;
}

/** JSON Schema property -> zod (only the shapes toolSpecs uses). */
function zodFor(prop, required) {
  let s;
  if (prop.enum) s = z.enum(prop.enum);
  else if (prop.type === "integer") s = z.number().int();
  else if (prop.type === "number") s = z.number();
  else s = z.string();
  if (prop.description) s = s.describe(prop.description);
  if (prop.default !== undefined) return s.default(prop.default);
  return required ? s : s.optional();
}

async function main() {
  const location = arg("--bundle", process.env.SLICER_SKILL_INDEX || PUBLISHED);
  const cacheArg = arg("--cache-dir", path.join(os.homedir(), ".cache", "slicer-skill-static-index"));
  const persist = cacheArg === "none" ? null : new FsBackend(cacheArg);
  const embedder = process.argv.includes("--no-vectors")
    ? null
    : transformersEmbedder({ dtype: arg("--dtype", "fp32") });

  const bundle = await Bundle.open(location, { persist, embedder });
  if (persist) bundle.gc().catch(() => {});

  const server = new McpServer({ name: "slicer-skill-static-search", version: "0.1.0" });
  for (const spec of toolSpecs(bundle)) {
    const required = new Set(spec.inputSchema.required || []);
    const shape = Object.fromEntries(
      Object.entries(spec.inputSchema.properties).map(([k, p]) => [k, zodFor(p, required.has(k))]),
    );
    server.registerTool(
      spec.name,
      { description: spec.description, inputSchema: shape, annotations: { readOnlyHint: true } },
      async (args) => ({ content: [{ type: "text", text: await spec.handler(args) }] }),
    );
  }
  await server.connect(new StdioServerTransport());
  console.error(`slicer-skill-static-search: ${bundle.corpusNames.join(", ")} from ${location}`);
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
