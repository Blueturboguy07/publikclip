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
  "tests/stop-delete/world.mjs": new Set([
    "6e2f715743deedd8c255d4df5245867b5643e656f17d052824fee159e636f51d",
    "ea698130195d4842cfc40a54b9ef5ca19dccecaaee13cebceb5c360f52acdf2c",
  ]),
  "tests/stop-delete/rules.test.mjs": new Set([
    "facf84e35a76da957173db9eec7cb96debdff72db8d60d88053f8da21f84124a",
    "f54c6d01470ea4e905190a68c768632956d72adc95588c3f1c6c0470046675a9",
    "6830559f09929c4c0ff8461f07cc337256ac73c815b9fa2104447dce8f6e4927",
    "d8966634925677d37b74e53bf43b3ad66b26cf83624a7776625e6fea1cfffb95",
    "159c5a4ca11c5e62a285ee56f4e3e1d49ac2fa6432a7f7887e45382b9f7dff71",
    "a54e68b6df2f6fbe1c9efa8118f3a20a81b185c700d2acfd424cb198dca9357e",
    "f6258a2e4f8e327eb9ab804a6bfc6a14716472990f063a35a0f07d70ef6ece8b",
  ]),
  "tests/stop-delete/pipeline.test.mjs": new Set([
    "930b87a9721339f0c27283689964635e83b436bf0f75571076412ea1712dd067",
  ]),
  "tests/stop-delete/page.test.mjs": new Set([
    "e1a4e4f4dd2aa09d3445ab0d4a5279d8a6323421a0ff0c59e9795f6ad4d1ffbf",
    "50871d7ee29ec0c679bc13464707e01c698a11ff2a673328ba2a7d44b5d34179",
    "3865a36580da264cf45dd80f60e79f8f61db327b79461bdeb6374a60b2836e24",
    "2dcb7b36ed9d05d492fabaad18def232c8f9dd4bbbc50de5c81336d5b3290106",
    "7ad037704ece2be667a91cb9cf300dd953e25621ce60546bd8ec3e90f9c23fb7",
  ]),
  "pipeline/tests/test_business_context_safe_fetch.py": new Set([
    "2033d9097d789fb4eed2b21b5a01eb0145e10f75f2f8467ef1150acf7f925a5e",
    "82e85c30b50f70d4f471593d1100dcda17c8e23b947e09f1aee6abf971a1d095",
    "5f1711395bbe8790c40906e39c1c1ed68e1121fbfa630ba25c5dc8d994be13d8",
    "09da358cd58f27ed251414f8480e0c044ae73f369cf5e909b7941e59b0a10449",
    "8566c5fcf3323da81e053c07857e246f19b331524904f8450fb9702d7f425d3e",
    "5635a38296f1f9d2049d1205554d37f1a5557472c7aeefaf3ceb8f2d0de679f5",
    "e7db349b90d5e21129bf5c5ee2640729af0c2cbe0b3fccc0e8f2ff29c575ff98",
    "8466773d19d17db52d6803ac4bc4f2d4bdded18f817f0d943f47306411400a97",
    "fcfb80e402536f7acaf5b7d962b99a25588dd14e7ab6afac55d9926daed6b30d",
    "ff49020cdcf8bb7623841911ac10769ce68391d47276395c2818f0fb348df85c",
    "e8dfe87fe8bff3366691660236f793798c9daf7a0e25d8f76bd9eb6a236ff9a0",
    "bebd9938d4dfe70c2209e4ff56bda9a1e53b7edef07346a7b7e02bb146670f47",
    "f78efd0f915c3b566e2d3d45d1b1955dcb5bebcb5f20260efd0be15bef1f0a57",
    "57a78da63f241bfb476a270210846752f11c31efc23026df042610c3dfdda264",
  ]),
  "pipeline/tests/test_business_context_integration.py": new Set([
    "554d0b0eed132a27120bb34d0ae7bc3f6f8619f48d8760282edcf36e26834e88",
    "603440d1f7fc8590d3ae5f8580d614042ca711cd3d86bafb0a45fd7cb88caefe",
    "7f5be941c89d8103f94be34eca742bcdda46750508cdaf5f19d75c5a0d12f519",
  ]),
  "pipeline/publikclip_pipeline/context/safe_fetch.py": new Set([
    "6feb2a977a35f96ebfb19687873d716ee91ae330f49f8dda79ec7ef1a1415961",
    "ff3e9a8f3393214c971a30bfa5fba1d4cd13e266b1c34e1b5ab36f2bbdb1d1ae",
    "e45ee7f86a35af2fc05f1d8d55d7c0006f47a7b58f148e77a42bc049c4e00629",
    "3870eefb7a2e2d9a89151b7b2e7c1cccd419c6ca03fbb7d22614e4601405bd6f",
  ]),
  "app/tests/runhelp.test.ts": new Set([
    "f202041aba1055a97a528490ce2548ab0128f5ddb96382bcf27339cb4088d95b",
  ]),
  "app/src-tauri/src/publik_report.rs": new Set([
    "8e251637fa6c126b5060dd4617dcda33572b315c5235a1e4a66e1c139bb1c569",
    "7833ae797528dbd5a5493cf2132f5d9cbcc19cf33070aeca84e6ab56e77a2ca0",
    "1f91040324411d29bc4c581512d2c7846a75a8f33e3746ef150d4cdf63e269eb",
    "18d3b5286cffb2b55602a6f19421c66ac9ef70a583109e1697ee9ffac3299267",
  ]),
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
