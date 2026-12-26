// What of the posting bot ships inside the app, and the check that nothing private does.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { GENERAL, hits, namePatterns } from "./check-public.mjs";

// Everything not listed stays out: tests, vendor copies, saved marketplace pages, docs,
// owner scripts, remote-desk commands, brand pictures, research notes, any database or log.
const TOP = ["pyproject.toml", "uv.lock", "accounts.yaml.example", "vendor/social_auto_upload/LICENSE"];
const SKIP_DIRS = new Set(["__pycache__", "fixtures"]);

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) return SKIP_DIRS.has(e.name) ? [] : walk(full);
    return [full];
  });
}

/** The bot's shipped files, as paths relative to the bot's folder. */
export function botFiles(dir) {
  const src = path.join(dir, "src", "autoclip");
  const code = existsSync(src)
    ? walk(src)
        .filter((f) => f.endsWith(".py"))
        .map((f) => path.relative(dir, f).split(path.sep).join("/"))
    : [];
  return [...TOP.filter((f) => existsSync(path.join(dir, f))), ...code].sort();
}

/** "file:line kind" for every shipped line that must not be public. The list of real names is used when set. */
export function privateLines(dir) {
  const list = process.env.PUBLIC_CHECK_NAMES;
  return hits(dir, botFiles(dir), list ? [...GENERAL, ...namePatterns(readFileSync(list, "utf8"))] : GENERAL);
}
