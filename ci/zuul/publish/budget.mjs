#!/usr/bin/env node
// Publishing time budgets (#2482; ci/zuul/publish.md): one source for the per-copy pusher limit and the job's timeout.
//
// Zuul's publishing jobs (aid-publish-apps, aid-release, aid-publish-images) share the tenant's max-job-timeout
// (deploy/zuul/server/config/main.yaml, 7200 s) across pre-run, build, push, record and post-run, and aid-zuul-config's
// publish_endpoints sets CI_PUBLISH_TIMEOUT_SECONDS=900 (15 minutes) per copy through the pusher.
//
//   node ci/zuul/publish/budget.mjs check --job <apps|release|images> --stage <build|push> \
//     --started-at <epoch> [--record-count <n>] [--planned <n>] [--min-build-seconds <n>] [--public-publish true|false]
//   node ci/zuul/publish/budget.mjs outcome <apps-state-dir>
//
// Fixed-copy jobs (aid-release: 3 pusher copies, or 6 with public-registry copies; aid-publish-images: at most 3
// images) fit their fixed copies plus reserves inside the 7200 s job timeout (any variable-size public-registry mirror
// of pre-existing index entries is budget-checked per image). aid-publish-apps has a variable plan that grows with
// apps/, so its build stage bounds each app build and admits another only while push + record reserves remain, and its
// push stage completes each app's required copies before starting the next, deferring the rest to a continuation run.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export const TENANT_CONFIG_PATH = "deploy/zuul/server/config/main.yaml";
// Matches aid-zuul-config's publish_endpoints (zuul.d/publish.yaml): 15 minutes per copy, including its retries.
export const DEFAULT_COPY_TIMEOUT_SECONDS = 900;
// Matches ci/publish-image.mjs's upper validation ceiling.
export const MAX_COPY_TIMEOUT_SECONDS = 3600;
// Minimum remaining budget to start a copy or build unit; below this, stop cleanly and hand off to the next stage.
export const MIN_COPY_SECONDS = 60;
export const MIN_BUILD_SECONDS = 60;
// Conservative reserves around build/push inside the Zuul job timeout:
// pre-run ran before build wrote started-at; post-run runs report and scratch-cleanup after the run playbooks.
export const PRE_RUN_RESERVE_SECONDS = 300;
export const POST_RUN_RESERVE_SECONDS = 300;
// record stage reserves: apps scales with the count of apps to record into release-index; release records one release.
export const RECORD_BASE_SECONDS = 180;
export const RECORD_PER_APP_SECONDS = 30;
export const RELEASE_RECORD_RESERVE_SECONDS = 300;
// Fixed maximum image copies in aid-release (aid, aid-broker, aid-ingress) and aid-publish-images (zuul-node,
// zuul-post-node, build-farm-worker). When public-registry publishing is enabled, aid-release also copies those 3
// images to the public registry (6 fixed copies total; any mirror backfill of earlier index entries is variable-size).
export const FIXED_JOB_COPIES = Object.freeze({ release: 3, images: 4 });

/** Read the aid tenant's max-job-timeout (seconds) from deploy/zuul/server/config/main.yaml. */
export function maxJobTimeout(root = process.cwd(), tenant = "aid") {
  const path = join(root, TENANT_CONFIG_PATH);
  const text = readFileSync(path, "utf8");
  // Scope to the target tenant block when main.yaml defines multiple tenants.
  const blocks = text.split(/(?=^- [a-z])/m).filter((b) => /^- tenant:[ \t]*$/m.test(b));
  const matchedBlocks = blocks.filter((b) =>
    new RegExp(`^[ \t]+name:[ \t]*${tenant}[ \t]*(?:#.*)?$`, "m").test(b),
  );
  const scope = matchedBlocks.length === 1 ? matchedBlocks[0] : text;
  const matches = [...scope.matchAll(/^[ \t]*max-job-timeout:[ \t]*(\d+)[ \t]*(?:#.*)?$/gm)];
  if (matches.length !== 1) {
    throw new Error(`${TENANT_CONFIG_PATH}: expected one integer max-job-timeout for tenant '${tenant}', found ${matches.length}`);
  }
  const seconds = Number(matches[0][1]);
  if (!Number.isSafeInteger(seconds) || seconds <= 0) {
    throw new Error(`${TENANT_CONFIG_PATH}: invalid max-job-timeout '${matches[0][1]}'`);
  }
  return seconds;
}

/** Effective job timeout: CI_PUBLISH_JOB_TIMEOUT_SECONDS (tests) or the tenant's max-job-timeout. */
export function jobTimeoutSeconds(env = process.env, root = process.cwd()) {
  if (env.CI_PUBLISH_JOB_TIMEOUT_SECONDS !== undefined && String(env.CI_PUBLISH_JOB_TIMEOUT_SECONDS).trim() !== "") {
    const seconds = Number(env.CI_PUBLISH_JOB_TIMEOUT_SECONDS);
    if (!Number.isFinite(seconds) || seconds <= 0) {
      throw new Error(`CI_PUBLISH_JOB_TIMEOUT_SECONDS must be a positive number, not '${env.CI_PUBLISH_JOB_TIMEOUT_SECONDS}'`);
    }
    return Math.floor(seconds);
  }
  return maxJobTimeout(root);
}

/** Configured per-copy limit: CI_PUBLISH_TIMEOUT_SECONDS if set, else DEFAULT_COPY_TIMEOUT_SECONDS (900 s). */
export function copyTimeoutSeconds(env = process.env) {
  const raw = env.CI_PUBLISH_TIMEOUT_SECONDS;
  if (raw === undefined || String(raw).trim() === "") return DEFAULT_COPY_TIMEOUT_SECONDS;
  const seconds = Number(raw);
  if (!Number.isFinite(seconds) || seconds <= 0 || seconds > MAX_COPY_TIMEOUT_SECONDS) {
    throw new Error(`CI_PUBLISH_TIMEOUT_SECONDS must be in (0, ${MAX_COPY_TIMEOUT_SECONDS}], not '${raw}'`);
  }
  return seconds;
}

/** Seconds reserved for the job's record stage. */
export function recordReserveSeconds(job, recordCount = 0) {
  if (job === "apps") {
    const count = Number(recordCount);
    if (!Number.isInteger(count) || count < 0) throw new Error(`invalid recordCount '${recordCount}'`);
    return RECORD_BASE_SECONDS + RECORD_PER_APP_SECONDS * count;
  }
  if (job === "release") return RELEASE_RECORD_RESERVE_SECONDS;
  if (job === "images") return 0;
  throw new Error(`unknown publish job '${job}'`);
}

/**
 * Compute whether build or push may start another unit of work, and how many seconds that unit gets.
 * Pure over `now` (epoch seconds) so tests run on a simulated clock at multiples of production size.
 */
export function checkBudget({
  job,
  stage,
  startedAt,
  now = Math.floor(Date.now() / 1000),
  jobTimeout,
  copyLimit = DEFAULT_COPY_TIMEOUT_SECONDS,
  recordCount = 0,
  planned = 0,
  minBuildSeconds = 0,
  publicPublish = false,
}) {
  if (!["apps", "release", "images"].includes(job)) throw new Error(`unknown publish job '${job}'`);
  if (!["build", "push"].includes(stage)) throw new Error(`unknown publish stage '${stage}'`);
  if (!Number.isFinite(startedAt) || startedAt < 0) throw new Error(`invalid startedAt '${startedAt}'`);
  if (!Number.isFinite(now) || now < 0) throw new Error(`invalid now '${now}'`);
  if (!Number.isFinite(jobTimeout) || jobTimeout <= 0) throw new Error(`invalid jobTimeout '${jobTimeout}'`);
  if (!Number.isFinite(copyLimit) || copyLimit <= 0 || copyLimit > MAX_COPY_TIMEOUT_SECONDS) {
    throw new Error(`invalid copyLimit '${copyLimit}'`);
  }
  const elapsed = Math.max(0, Math.floor(now - startedAt));
  if (stage === "build") {
    const count = Number(planned);
    if (!Number.isInteger(count) || count < 0) throw new Error(`invalid planned '${planned}'`);
    const minBuild = Number(minBuildSeconds);
    if (!Number.isFinite(minBuild) || minBuild < 0) throw new Error(`invalid minBuildSeconds '${minBuildSeconds}'`);
    // Reserve pre-run, post-run, record for the apps built so far plus the next one, and at least one full copy cycle
    // (pusher + public registry when publicPublish is true) so push always has enough room to make forward progress.
    const recordReserve = recordReserveSeconds(job, count + 1);
    const copyUnits = publicPublish ? 2 : 1;
    const pushReserve = copyUnits * copyLimit;
    const reserved = PRE_RUN_RESERVE_SECONDS + POST_RUN_RESERVE_SECONDS + recordReserve + pushReserve;
    const remaining = Math.floor(jobTimeout - elapsed - reserved);
    const requiredBuild = Math.max(MIN_BUILD_SECONDS, Math.ceil(minBuild));
    const canStart = remaining >= requiredBuild;
    const reason = canStart
      ? ""
      : `job timeout ${jobTimeout}s (${TENANT_CONFIG_PATH}): ${elapsed}s elapsed, ${remaining}s left after ${reserved}s reserved for push, record and post-run (need at least ${requiredBuild}s for next build)`;
    return {
      jobTimeout, elapsed, reserved, remaining,
      copyLimit: Math.floor(copyLimit),
      timeout: canStart ? remaining : 0,
      capped: false,
      canStart,
      reason,
    };
  }
  const recordReserve = recordReserveSeconds(job, recordCount);
  const reserved = PRE_RUN_RESERVE_SECONDS + POST_RUN_RESERVE_SECONDS + recordReserve;
  const remaining = Math.floor(jobTimeout - elapsed - reserved);
  const minCopy = Math.min(MIN_COPY_SECONDS, copyLimit);
  const canStart = remaining >= minCopy;
  const effectiveCopyLimit = Math.max(1, Math.floor(copyLimit));
  const timeout = canStart ? Math.max(1, Math.floor(Math.min(copyLimit, remaining))) : 0;
  const capped = canStart && timeout < effectiveCopyLimit;
  const reason = canStart
    ? ""
    : `job timeout ${jobTimeout}s (${TENANT_CONFIG_PATH}): ${elapsed}s elapsed, ${remaining}s left after ${reserved}s reserved for pre-run, record and post-run (need at least ${Math.ceil(minCopy)}s)`;
  return {
    jobTimeout, elapsed, reserved, remaining,
    copyLimit: effectiveCopyLimit,
    timeout,
    capped,
    canStart,
    reason,
  };
}

/** Static reconciliation check for the fixed-copy jobs (aid-release and aid-publish-images). */
export function reconcileFixedJob({ job, jobTimeout, copyLimit = DEFAULT_COPY_TIMEOUT_SECONDS, publicPublish = false }) {
  const baseCopies = FIXED_JOB_COPIES[job];
  if (!baseCopies) throw new Error(`${job} does not have a fixed copy count`);
  const copies = job === "release" && publicPublish ? baseCopies * 2 : baseCopies;
  const pushMax = copies * copyLimit;
  const reserved = PRE_RUN_RESERVE_SECONDS + POST_RUN_RESERVE_SECONDS + recordReserveSeconds(job);
  const buildMargin = jobTimeout - pushMax - reserved;
  return { job, copies, copyLimit, pushMax, reserved, jobTimeout, buildMargin, fits: buildMargin >= 0 };
}

function readLines(path) {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8").split("\n").map((line) => line.trim()).filter(Boolean);
}

function unique(items) {
  return [...new Set(items)];
}

/** Write `<appsDir>/outcome.json` summarizing recorded, mirrored, failed and time-budget-deferred work for report-apps. */
export function writeAppsOutcome(appsDir) {
  const recorded = unique(readLines(join(appsDir, "recorded")));
  const mirrored = unique(readLines(join(appsDir, "mirror-copied")));
  const failed = unique([...readLines(join(appsDir, "push-failed")), ...readLines(join(appsDir, "record-failed"))]);
  const deferred = unique([...readLines(join(appsDir, "build-deferred")), ...readLines(join(appsDir, "push-deferred"))])
    .filter((app) => !failed.includes(app));
  const mirrorDeferred = unique(readLines(join(appsDir, "mirror-deferred")));
  const reasonPath = join(appsDir, "budget-reason");
  const reason = existsSync(reasonPath) ? readFileSync(reasonPath, "utf8").trim() : "";
  const outcome = { recorded, mirrored, failed, deferred, mirrorDeferred, reason };
  writeFileSync(join(appsDir, "outcome.json"), `${JSON.stringify(outcome, null, 2)}\n`);
  return outcome;
}

function parseFlags(args) {
  const flags = {};
  for (let i = 0; i < args.length; i++) {
    if (!args[i].startsWith("--") || i + 1 >= args.length) throw new Error(`unexpected argument '${args[i]}'`);
    flags[args[i].slice(2)] = args[++i];
  }
  return flags;
}

export function main(args, env = process.env, root = process.cwd()) {
  const [command, ...rest] = args;
  if (command === "check") {
    const flags = parseFlags(rest);
    const result = checkBudget({
      job: flags.job,
      stage: flags.stage,
      startedAt: Number(flags["started-at"]),
      now: flags.now !== undefined ? Number(flags.now) : Math.floor(Date.now() / 1000),
      jobTimeout: jobTimeoutSeconds(env, root),
      copyLimit: copyTimeoutSeconds(env),
      recordCount: flags["record-count"] !== undefined ? Number(flags["record-count"]) : 0,
      planned: flags.planned !== undefined ? Number(flags.planned) : 0,
      minBuildSeconds: flags["min-build-seconds"] !== undefined ? Number(flags["min-build-seconds"]) : 0,
      publicPublish: flags["public-publish"] === "true",
    });
    return [
      `can_start=${result.canStart}`,
      `timeout=${result.timeout}`,
      `copy_limit=${result.copyLimit}`,
      `capped=${result.capped}`,
      `remaining=${result.remaining}`,
      `elapsed=${result.elapsed}`,
      `reserved=${result.reserved}`,
      `job_timeout=${result.jobTimeout}`,
      `reason=${result.reason}`,
    ].join("\n");
  }
  if (command === "outcome" && rest.length === 1) {
    writeAppsOutcome(rest[0]);
    return "";
  }
  throw new Error("usage: budget.mjs check --job <apps|release|images> --stage <build|push> --started-at <epoch> [--record-count <n>] [--planned <n>] [--min-build-seconds <n>] [--public-publish true|false] | outcome <apps-dir>");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const out = main(process.argv.slice(2));
    if (out) console.log(out);
  } catch (error) {
    console.error(`budget: ${error.message}`);
    process.exitCode = 1;
  }
}
