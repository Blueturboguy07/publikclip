#!/usr/bin/env node
// Fails when a file of this repository holds something that must not be public.
//
//   PUBLIC_CHECK_NAMES=<file outside the repository> node scripts/check-public.mjs [folder]
//   node scripts/check-public.mjs --general-only [folder]
//
// Only general patterns live here. The real names to look for (accounts, computers,
// repositories, campaigns) stay in the file PUBLIC_CHECK_NAMES points at, one per line:
// plain text (case is ignored) or /regular expression/flags. Lines starting with # are skipped.
// Hits are printed as file:line and the kind, never the matched text.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Made-up names that are fine in a home folder path or an address.
const PEOPLE = "(?:me|you|user|name|someone|example|runner|alex|sam|shared|public|<[^>]*>|\\$\\{?\\w+\\}?|%\\w+%)";

export const GENERAL = [
  // Case matters: "/users/..." is a web address. A one-letter name is a made-up one.
  ["home folder", new RegExp(`(?:/Users/|/home/|[A-Za-z]:\\\\{1,2}Users\\\\{1,2})(?!${PEOPLE}(?![\\w-]))[A-Za-z][\\w-]+`)],
  ["email", /[A-Za-z0-9._%+-]+@(?!(?:[\w-]+\.)*(?:example|test|invalid|localhost)\b)(?!users\.noreply\.github\.com)(?!anthropic\.com)(?:[A-Za-z0-9-]+\.)+(?:com|org|net|edu|io|co|dev|ai|app)\b/],
  ["private network address", /(?<!version = ")(?<!-)\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b|\b[\w-]+\.ts\.net\b/],
  ["token or key", /AIza[0-9A-Za-z_-]{35}|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}|\bgh[pousr]_[A-Za-z0-9]{36}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bxox[bap]-[A-Za-z0-9-]{20,}|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|\beyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}/],
  // A real channel id looks random. Made-up ones repeat a letter or spell the alphabet.
  ["channel id", /\bUC(?![A-Za-z0-9_-]*(?:(.)\1{5}|abcdef|ABCDEF|123456))[A-Za-z0-9_-]{22}(?![A-Za-z0-9_-])/],
];

// Made-up lines that look private, allowed one by one: the exact line, in that exact file (its
// SHA-256, so that this file does not repeat them). The names list still applies to them.
const ALLOWED = {
  "autoclip/tests/test_app_data.py": new Set([
    "0e7353c5e34d24dfce392e5cec48d1a810111ab2efb65fa47acc3d8fb1d4221a",
    "11c34d1f1f6b647b7e92e26c28c2c793c7ca6847090573fcc3020d34d7aa6029",
    "d51faec5e32d8d1c207c79fe2d200bd7318747e64a6a82a3cf07b5675f81daad",
    "d451d409ce7b697e4f5d26f6c4e3d0e15ed8ff0aa278c92aee6f4d17e5bfd37e",
    "1451cf48b31c640e6db5e4ae61e5963ff22bb05c70f5b261a7836ca3937a1d17",
    "80370233274ecafe38c5bd7a38225856fc0148375db187096674b38a1dfc71eb",
    "fa0766eac81611c9ff375d6888b7c5b327860ec2c5344ca1dc403e0d536222c2",
    "c5ccea2fb023193c1b8ae50693f6e99ef8a4454be289141b64e4ccf98023f702",
    "5a0cd09ffa652ae470937261ff0413ef192cdaa39c08ff5939ed5e00fd5472ad",
    "b03acb4f945dbf516f19f40bb4571559462428102c1b52d9c2b065ee97f4863a",
    "1084960bb03fe00d76728b4a8852e1323ca8cdcdb954fe7d323c758c487a2aef",
  ]),
  "autoclip/tests/test_fixer_env_verdicts.py": new Set([
    "b995d4381117577e5a7041be2d3d3ed608bd652dc2597b4e24071ebd2925feb2",
    "926d06be463d5cfb49f1b6fed7d7664cc020d6e7cd1c11b629e92ac81e9ae123",
    "7376983dd11fd03e2f9b4b564dbb487df91a1ed627ce9cd3924cd977ea380345",
    "d8dd54dbfa0628f5c716177983dea483d3ea6db99f06ae25b137e7bdf2067f68",
    "bb6fa7442d1c6eafc497d6016781fd404a40c842eec70dc29dd756a6db354b49",
    "d2eda15b2da8a82ccd9384bb9095ee9dc96c52852b2576283deac8710684ede6",
    "1330bf927c109e4f1a30c0b3d10a0ab0d969a6b30c69d20dcfe93191ad7fb240",
    "d36d06f356a3230ce0ec00f30782f68017d7381a9db5efbe6d86f8f6beb5d81d",
  ]),
  "autoclip/tests/test_fixer_run.py": new Set([
    "84959c148da76785e24beffce25cc0f8d37da95b42d9ab533b4756c832f027e0",
  ]),
  "autoclip/tests/test_rule_docs_in_footage_links.py": new Set([
    "a4a00b7a1e0943b726f376c77d0040a09a3384973e237062d49e19fc858f2e31",
  ]),
  "autoclip/tests/test_selfheal_adversarial.py": new Set([
    "ad3d7576c4e6b7e303550ecc9e30a3f97486acabfd1c9e10337d866b33c3301f",
    "810f1faa9654cc9b7963fb9fcf0c65bdfbec56910f63877f984400d309185271",
    "57dc0578020d57329d6f68488ade1f7e84642ce63ecd3bfcbe367788b9ac4fca",
    "060edddf9a1061387bb9d177fb4e1f1e28e800b589cbfc01b66381124f57baa8",
    "b9df8b01045d45ac9bc69f281c973021768989c7cf42ffef87270881a10e2911",
    "f03ae8a0b933dd922878373fc7b5eb167adc1aa66ff86d96960d2323ae919566",
  ]),
  "autoclip/tests/test_selfheal_classify.py": new Set([
    "acf5b36207521cbb40971a540d857a75a67092cb04c5cb2bfbbcc5e91f6151b8",
    "ba19c6cca4f9562f5702881ab7cc78757e3a4f38566e510da5de674de7d064a5",
  ]),
  "autoclip/pyproject.toml": new Set([
    "399d86b9285e5151a97df2b1b99dbe8f27463e2b10a70c21c9206e4dfc1cc559",
  ]),
  "pyproject.toml": new Set([
    "399d86b9285e5151a97df2b1b99dbe8f27463e2b10a70c21c9206e4dfc1cc559",
  ]),
  "autoclip/tests/test_selfheal_remote.py": new Set([
    "2a8df177f88d0b856087b8bc1e49977a08859425a659832ad30561351af1b3f6",
    "9703b61bbf40aee22c62ce331f3d0e7523cc5235ac61f1e074af11a8ad59d0d7",
  ]),
  "autoclip/tests/test_selfheal_round5.py": new Set([
    "2d30576f0cc9307429e97bbaad84dd648fd02b57a72a3968a1e34b94525da583",
    "dcbf59f704a59a678277e8c142afbbf60bf5d317da00f45836013f0ac5a13554",
    "e4b4d5a041ba732097e47460ea5845f6dad2eb22b7591b0bc3e3a461811264d4",
  ]),
};
const sha = (line) => createHash("sha256").update(line).digest("hex");

export function namePatterns(text) {
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("#"))
    .map((l) => {
      const re = /^\/(.+)\/([a-z]*)$/.exec(l);
      return ["private name", re ? new RegExp(re[1], re[2]) : new RegExp(l.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i")];
    });
}

/** "file:line kind" for every hit. File names are checked too. */
export function hits(root, files, patterns) {
  return files.flatMap((file) => {
    const full = path.join(root, file);
    const inName = patterns.filter(([, p]) => p.test(file)).map(([kind]) => `${file}:0 ${kind} in the file name`);
    if (!existsSync(full) || !statSync(full).isFile()) return inName;
    const bytes = readFileSync(full);
    const lines = bytes.includes(0) ? [bytes.toString("latin1")] : bytes.toString("utf8").split("\n");
    // A binary file is searched for the real names only: the general patterns match by chance.
    const used = bytes.includes(0) ? patterns.filter(([kind]) => kind === "private name") : patterns;
    return inName.concat(
      lines.flatMap((line, i) => {
        const found = used.filter(([, p]) => p.test(line));
        const allowed = found.length > 0 && ALLOWED[file]?.has(sha(line));
        return found.filter(([kind]) => !allowed || kind === "private name").map(([kind]) => `${file}:${i + 1} ${kind}`);
      }),
    );
  });
}

if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  const args = process.argv.slice(2);
  const general = args.includes("--general-only");
  const root = path.resolve(args.find((a) => !a.startsWith("--")) ?? path.join(path.dirname(fileURLToPath(import.meta.url)), ".."));
  const list = process.env.PUBLIC_CHECK_NAMES;
  if (!general && !list) {
    console.error("Set PUBLIC_CHECK_NAMES to the list of real names, or pass --general-only.");
    process.exit(2);
  }
  const files = execFileSync("git", ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], { cwd: root, encoding: "utf8" })
    .split("\0")
    .filter(Boolean);
  const found = hits(root, files, general ? GENERAL : [...GENERAL, ...namePatterns(readFileSync(list, "utf8"))]);
  if (found.length) {
    console.error(found.join("\n"));
    console.error(`${found.length} hits in ${files.length} files`);
    process.exit(1);
  }
  console.log(`${files.length} files, nothing private found`);
}
