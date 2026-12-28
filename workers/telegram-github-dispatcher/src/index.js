const JSON_HEADERS = {
  "content-type": "application/json; charset=utf-8",
};

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS });
}

function textFromUpdate(update) {
  const message = update.message || update.edited_message || update.channel_post || update.edited_channel_post;
  if (!message) return "";
  return String(message.text || message.caption || "").trim();
}

function messageFromUpdate(update) {
  return update.message || update.edited_message || update.channel_post || update.edited_channel_post || null;
}

function actorIdFromUpdate(update) {
  if (update.callback_query && update.callback_query.from) {
    return String(update.callback_query.from.id || "");
  }
  const message = messageFromUpdate(update);
  if (message && message.from) {
    return String(message.from.id || "");
  }
  return "";
}

function chatIdFromUpdate(update) {
  if (update.callback_query && update.callback_query.message && update.callback_query.message.chat) {
    return String(update.callback_query.message.chat.id || "");
  }
  const message = messageFromUpdate(update);
  if (message && message.chat) {
    return String(message.chat.id || "");
  }
  return "";
}

function chatTypeFromUpdate(update) {
  if (update.callback_query && update.callback_query.message && update.callback_query.message.chat) {
    return String(update.callback_query.message.chat.type || "");
  }
  const message = messageFromUpdate(update);
  if (message && message.chat) {
    return String(message.chat.type || "");
  }
  return "";
}

function csvSet(value) {
  return new Set(
    String(value || "")
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean),
  );
}

function hasBotMention(text, botUsername) {
  const username = String(botUsername || "").trim().replace(/^@/, "").toLowerCase();
  if (!username) return false;
  return text.toLowerCase().includes(`@${username}`);
}

function looksRelevantDirectText(text) {
  const lower = text.toLowerCase();
  return (
    text.startsWith("/") ||
    lower.includes("facebook.com") ||
    lower.includes("fb.watch") ||
    lower.includes("drive.google.com") ||
    lower.includes("lên") ||
    lower.includes("len ") ||
    lower.includes("báo cáo") ||
    lower.includes("bao cao") ||
    lower.includes("đối soát") ||
    lower.includes("doi soat") ||
    lower.includes("lên đơn") ||
    lower.includes("len don") ||
    lower.includes("token")
  );
}

function shouldDispatch(update, env, botName = "main") {
  const normalizedBot = String(botName || "").trim().toLowerCase();
  const isBot3 = normalizedBot === "bot3";
  const isAds2 = normalizedBot === "ads2";
  const isMedia = normalizedBot === "media";
  const actorId = actorIdFromUpdate(update);
  const allowedUserId = String(
    isBot3
      ? env.BOT3_ALLOWED_USER_ID || env.TELEGRAM_ALLOWED_USER_ID || ""
      : isAds2
        ? env.ADS2_TELEGRAM_ALLOWED_USER_ID || env.TELEGRAM_ALLOWED_USER_ID || ""
        : isMedia
          ? env.MEDIA_BOT_ALLOWED_USER_ID || env.TELEGRAM_ALLOWED_USER_ID || ""
          : env.TELEGRAM_ALLOWED_USER_ID || "",
  ).trim();
  if (allowedUserId && actorId && actorId !== allowedUserId) {
    return false;
  }

  if (update.callback_query) {
    return Boolean(actorId);
  }

  const message = messageFromUpdate(update);
  if (!message) {
    return false;
  }
  if (Array.isArray(message.new_chat_members) && message.new_chat_members.length > 0) {
    return true;
  }

  const chatType = chatTypeFromUpdate(update);
  const chatId = chatIdFromUpdate(update);
  const text = textFromUpdate(update);
  if (!text) {
    return false;
  }

  if (chatType === "private") {
    if (isBot3 || isMedia) {
      return true;
    }
    // Pending caption/headline/budget steps may contain no command keyword.
    // The allowed private user is already authenticated above, so let the
    // Python bot route the message according to its persisted conversation state.
    if (allowedUserId && actorId === allowedUserId) {
      return true;
    }
    return looksRelevantDirectText(text);
  }

  const allowedGroupChatIds = csvSet(
    isBot3
      ? env.BOT3_ALLOWED_GROUP_CHAT_IDS || env.BOT3_TASK_GROUP_CHAT_ID || ""
      : isAds2
        ? env.ADS2_ALLOWED_GROUP_CHAT_IDS || env.ALLOWED_GROUP_CHAT_IDS
        : isMedia
          ? env.MEDIA_BOT_ALLOWED_GROUP_CHAT_IDS || env.WORK_PROGRESS_TELEGRAM_ALLOWLIST_CHANNEL_IDS || ""
          : env.ALLOWED_GROUP_CHAT_IDS,
  );
  if (!allowedGroupChatIds.has(chatId)) {
    return false;
  }
  if (isMedia) {
    return true;
  }
  const username = isBot3 ? env.BOT3_USERNAME : isAds2 ? env.ADS2_BOT_USERNAME : env.BOT_USERNAME;
  return text.startsWith("/") || hasBotMention(text, username);
}

function base64Utf8(value) {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (let index = 0; index < bytes.length; index += 1) {
    binary += String.fromCharCode(bytes[index]);
  }
  return btoa(binary);
}

function githubDispatchConfig(env, workflowFileOverride = "") {
  const repo = String(env.GITHUB_REPO || "").trim();
  const workflowFile = String(
    workflowFileOverride || env.GITHUB_WORKFLOW_FILE || "free-scheduled-tasks.yml",
  ).trim();
  const ref = String(env.GITHUB_REF || "main").trim();
  const token = String(env.GITHUB_TOKEN || "").trim();
  if (!repo || !workflowFile || !ref || !token) {
    throw new Error("Missing GitHub dispatcher configuration.");
  }
  return { repo, workflowFile, ref, token };
}

function githubHeaders(token) {
  return {
    authorization: `Bearer ${token}`,
    accept: "application/vnd.github+json",
    "content-type": "application/json",
    "user-agent": "telegram-github-dispatcher-worker",
    "x-github-api-version": "2022-11-28",
  };
}

async function dispatchGitHubInputs(inputs, env, workflowFileOverride = "") {
  const { repo, workflowFile, ref, token } = githubDispatchConfig(env, workflowFileOverride);
  const response = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${workflowFile}/dispatches`,
    {
      method: "POST",
      headers: githubHeaders(token),
      body: JSON.stringify({
        ref,
        inputs,
      }),
    },
  );
  if (response.status !== 204) {
    const body = await response.text();
    throw new Error(`GitHub dispatch failed: ${response.status} ${body.slice(0, 500)}`);
  }
}

async function dispatchTelegramUpdate(update, env, botName = "main") {
  const updateB64 = base64Utf8(JSON.stringify(update));
  const normalizedBot = String(botName || "main").trim().toLowerCase();
  await dispatchGitHubInputs(
    {
      task: "telegram-update",
      bot: ["main", "ads2", "bot3", "media"].includes(normalizedBot) ? normalizedBot : "main",
      update_b64: updateB64,
      source: `cloudflare-worker-${String(update.update_id || Date.now())}`,
    },
    env,
  );
}

function scheduleGuardEnabled(env) {
  return String(env.SCHEDULE_GUARD_ENABLED || "1").trim() !== "0";
}

function scheduleGuardSecret(env) {
  return String(env.SCHEDULE_GUARD_SECRET || env.TELEGRAM_WEBHOOK_SECRET || "").trim();
}

function scheduleGuardVariableName(env) {
  return String(env.SCHEDULE_GUARD_VARIABLE_NAME || "LOCAL_SCHEDULE_MARKS").trim();
}

function normalizeScheduleProfile(profile, fallback = "default") {
  const normalized = String(profile || fallback).trim().toLowerCase();
  if (!normalized || normalized === "main") return "default";
  return normalized;
}

function pad2(value) {
  return String(value).padStart(2, "0");
}

function timestampMillis(timestamp) {
  if (typeof timestamp === "number" && Number.isFinite(timestamp)) {
    return timestamp;
  }
  const numeric = Number(timestamp);
  if (Number.isFinite(numeric)) {
    return numeric;
  }
  const parsed = Date.parse(String(timestamp || ""));
  return Number.isFinite(parsed) ? parsed : Date.now();
}

function localDateParts(timestamp) {
  // Cloudflare normally supplies epoch milliseconds, but accepting ISO strings
  // keeps the HCM 5-minute gate correct in replay/tests and future runtimes.
  const local = new Date(timestampMillis(timestamp) + 7 * 60 * 60 * 1000);
  return {
    year: local.getUTCFullYear(),
    month: local.getUTCMonth() + 1,
    day: local.getUTCDate(),
    hour: local.getUTCHours(),
    minute: local.getUTCMinutes(),
  };
}

function localRunDate(timestamp) {
  const parts = localDateParts(timestamp);
  return `${parts.year}-${pad2(parts.month)}-${pad2(parts.day)}`;
}

function localHalfHourBucket(timestamp) {
  const parts = localDateParts(timestamp);
  const minute = parts.minute >= 30 ? 30 : 0;
  return `${parts.year}-${pad2(parts.month)}-${pad2(parts.day)}T${pad2(parts.hour)}:${pad2(minute)}`;
}

function localTenMinuteBucket(timestamp) {
  const parts = localDateParts(timestamp);
  const minute = Math.floor(parts.minute / 10) * 10;
  return `${parts.year}-${pad2(parts.month)}-${pad2(parts.day)}T${pad2(parts.hour)}:${pad2(minute)}`;
}

function localFiveMinuteBucket(timestamp) {
  const parts = localDateParts(timestamp);
  const minute = Math.floor(parts.minute / 5) * 5;
  return `${parts.year}-${pad2(parts.month)}-${pad2(parts.day)}T${pad2(parts.hour)}:${pad2(minute)}`;
}

function scheduleMarkKey(parts) {
  const task = String(parts.task || "").trim();
  if (!task) return "";
  if (task === "daily-report" || task === "bot3-daily-checkin") {
    const fallbackProfile = task === "bot3-daily-checkin" ? "bot3" : "main";
    const profile = normalizeScheduleProfile(parts.profile, fallbackProfile);
    const slot = String(parts.slot || "").trim();
    const runDate = String(parts.run_date || "").trim();
    return profile && slot && runDate ? `${task}:${profile}:${slot}:${runDate}` : "";
  }
  if (
    task === "pancake-td-sync"
    || task === "bot3-event-reminders"
  ) {
    const bucket = String(parts.bucket || "").trim();
    return bucket ? `${task}:${bucket}` : "";
  }
  if (task === "jennie-pancake-bridge" || task === "jennie-pancake-auto-confirm") {
    const bucket = String(parts.bucket || "").trim();
    return bucket ? `${task}:${bucket}` : "";
  }
  const runDate = String(parts.run_date || "").trim();
  return runDate ? `${task}:${runDate}` : "";
}

function scheduleMarkPartsFromCloud(inputs, scheduledTime) {
  const task = String(inputs.task || "").trim();
  if (task === "daily-report" || task === "bot3-daily-checkin") {
    const fallbackProfile = task === "bot3-daily-checkin" ? "bot3" : "main";
    return {
      task,
      profile: String(inputs.profile || fallbackProfile).trim(),
      slot: String(inputs.slot || "").trim(),
      run_date: localRunDate(scheduledTime),
    };
  }
  if (task === "pancake-td-sync" || task === "bot3-event-reminders") {
    return {
      task,
      bucket: localHalfHourBucket(scheduledTime),
    };
  }
  if (task === "jennie-pancake-bridge" || task === "jennie-pancake-auto-confirm") {
    return {
      task,
      bucket: localFiveMinuteBucket(scheduledTime),
    };
  }
  return {
    task,
    run_date: localRunDate(scheduledTime),
  };
}

function normalizeScheduleMarks(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return { version: 1, marks: {} };
  }
  const marks = payload.marks && typeof payload.marks === "object" && !Array.isArray(payload.marks) ? payload.marks : {};
  return { version: 1, marks };
}

async function loadScheduleMarks(env) {
  const { repo, token } = githubDispatchConfig(env);
  const variableName = scheduleGuardVariableName(env);
  const response = await fetch(
    `https://api.github.com/repos/${repo}/actions/variables/${encodeURIComponent(variableName)}`,
    {
      method: "GET",
      headers: githubHeaders(token),
    },
  );
  if (response.status === 404) {
    return { exists: false, payload: { version: 1, marks: {} } };
  }
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`GitHub variable read failed: ${response.status} ${body.slice(0, 300)}`);
  }
  const data = await response.json();
  let payload = { version: 1, marks: {} };
  try {
    payload = normalizeScheduleMarks(JSON.parse(String(data.value || "{}")));
  } catch (_error) {
    payload = { version: 1, marks: {} };
  }
  return { exists: true, payload };
}

function pruneScheduleMarks(payload, maxMarks = 200) {
  const entries = Object.entries(payload.marks || {});
  if (entries.length <= maxMarks) return payload;
  entries.sort((left, right) => String(left[1]?.marked_at || "").localeCompare(String(right[1]?.marked_at || "")));
  return {
    version: 1,
    marks: Object.fromEntries(entries.slice(-maxMarks)),
  };
}

async function saveScheduleMarks(env, payload, exists) {
  const { repo, token } = githubDispatchConfig(env);
  const variableName = scheduleGuardVariableName(env);
  const value = JSON.stringify(pruneScheduleMarks(payload));
  const url = exists
    ? `https://api.github.com/repos/${repo}/actions/variables/${encodeURIComponent(variableName)}`
    : `https://api.github.com/repos/${repo}/actions/variables`;
  const body = exists ? { name: variableName, value } : { name: variableName, value };
  const response = await fetch(url, {
    method: exists ? "PATCH" : "POST",
    headers: githubHeaders(token),
    body: JSON.stringify(body),
  });
  if (!response.ok && !(exists && response.status === 204)) {
    const text = await response.text();
    throw new Error(`GitHub variable write failed: ${response.status} ${text.slice(0, 300)}`);
  }
}

async function hasLocalCompletionMark(inputs, scheduledTime, env) {
  if (!scheduleGuardEnabled(env)) return false;
  const parts = scheduleMarkPartsFromCloud(inputs, scheduledTime);
  const key = scheduleMarkKey(parts);
  if (!key) return false;
  try {
    const { payload } = await loadScheduleMarks(env);
    return Boolean(payload.marks && payload.marks[key]);
  } catch (error) {
    console.error(`Schedule guard read failed for ${key}:`, error);
    return false;
  }
}

async function handleScheduleMark(request, env) {
  if (!scheduleGuardEnabled(env)) {
    return jsonResponse({ ok: false, error: "disabled" }, 403);
  }
  const expectedSecret = scheduleGuardSecret(env);
  const providedSecret = request.headers.get("X-Schedule-Guard-Secret") || "";
  if (!expectedSecret || providedSecret !== expectedSecret) {
    return jsonResponse({ ok: false, error: "forbidden" }, 403);
  }
  let body;
  try {
    body = await request.json();
  } catch (_error) {
    return jsonResponse({ ok: false, error: "invalid_json" }, 400);
  }
  const parts = {
    task: String(body.task || "").trim(),
    profile: String(body.profile || "").trim(),
    slot: String(body.slot || "").trim(),
    run_date: String(body.run_date || "").trim(),
    bucket: String(body.bucket || "").trim(),
  };
  const key = scheduleMarkKey(parts);
  if (!key) {
    return jsonResponse({ ok: false, error: "invalid_marker" }, 400);
  }
  try {
    const { exists, payload } = await loadScheduleMarks(env);
    payload.marks[key] = {
      ...parts,
      source: String(body.source || "local").trim() || "local",
      marked_at: new Date().toISOString(),
    };
    await saveScheduleMarks(env, payload, exists);
    return jsonResponse({ ok: true, key });
  } catch (error) {
    console.error(`Schedule guard mark failed for ${key}:`, error);
    return jsonResponse({ ok: false, error: "mark_failed" }, 500);
  }
}

function scheduledInputsFromCron(cron, scheduledTime) {
  const parts = localDateParts(scheduledTime);
  switch (String(cron || "").trim()) {
    case "*/5 * * * *": {
      const inputs = [];
      // The Cloudflare trigger fires every 5 minutes. Dispatch the Sheet →
      // Pancake bridge on every trigger so new web orders are picked up within
      // the requested five-minute window, while GitHub concurrency prevents
      // overlapping runs from creating duplicates.
      if (parts.minute % 5 === 0) {
        inputs.push({
          task: "jennie-pancake-bridge",
          workflow_file: "dropo-jennie-pancake-bridge.yml",
          dispatch_inputs: { live: "true" },
        });
        inputs.push({
          task: "jennie-pancake-auto-confirm",
          workflow_file: "pancake-jennie-choo-auto-confirm.yml",
        });
      }
      if (parts.minute !== 5 && parts.minute !== 35) {
        return inputs;
      }
      const backupInputs = [{
        task: "pancake-td-sync",
        pancake_notify: "auto",
        source: "cloudflare-cron",
      }];
      if (parts.hour === 17 && parts.minute === 5) {
        backupInputs.push({
          task: "bot3-daily-checkin",
          slot: "evening",
          source: "cloudflare-cron",
        });
      }
      if (parts.hour === 16 && parts.minute === 5) {
        const dayOfWeek = new Date(scheduledTime || Date.now()).getUTCDay();
        if (dayOfWeek === 6) {
          backupInputs.push({
            task: "media-performance",
            profile: "ads2",
            source: "cloudflare-cron",
          });
        }
      }
      // Cloudflare can collapse overlapping cron expressions into one event.
      // Keep the 15:05 HCM reconciliation in this branch so Pancake sync
      // cannot consume the only dispatch for the reconciliation slot.
      if (parts.hour === 15 && parts.minute === 5) {
        const dayOfWeek = new Date(scheduledTime || Date.now()).getUTCDay();
        if (dayOfWeek === 6) {
          backupInputs.push({
            task: "reconcile-weekly",
            source: "cloudflare-cron",
          });
          backupInputs.push({
            task: "bot3-task-weekly-summary",
            source: "cloudflare-cron",
          });
          backupInputs.push({
            task: "work-progress-weekly",
            source: "cloudflare-cron",
          });
        } else if (dayOfWeek === 1 || dayOfWeek === 5) {
          backupInputs.push({
            task: "reconcile-cash-in",
            date: localRunDate(scheduledTime),
            source: "cloudflare-cron",
          });
        }
      }
      return inputs.concat(backupInputs);
    }
    case "5 1 * * *":
      return [
        {
          task: "daily-report",
          profile: "main",
          slot: "morning",
          source: "cloudflare-cron",
        },
        {
          task: "daily-report",
          profile: "ads2",
          slot: "morning",
          source: "cloudflare-cron",
        },
      ];
    case "5 2 * * *": {
      const inputs = [
        {
          task: "token-health",
          source: "cloudflare-cron",
        },
        {
          task: "bot3-daily-checkin",
          slot: "morning",
          source: "cloudflare-cron",
        },
      ];
      if (parts.day === 1) {
        inputs.push({
          task: "work-progress-monthly",
          source: "cloudflare-cron",
        });
      }
      return inputs;
    }
    case "5 14 * * *":
      return [
        {
          task: "daily-report",
          profile: "main",
          slot: "evening",
          source: "cloudflare-cron",
        },
        {
          task: "daily-report",
          profile: "ads2",
          slot: "evening",
          source: "cloudflare-cron",
        },
        {
          task: "work-progress-daily",
          source: "cloudflare-cron",
        },
      ];
    default:
      return [];
  }
}

async function sendAck(update, env, botName = "main") {
  if (String(env.CLOUD_DISPATCH_ACK_ENABLED || "0").trim() !== "1") {
    return;
  }
  const normalizedBot = String(botName || "").trim().toLowerCase();
  const isBot3 = normalizedBot === "bot3";
  const isAds2 = normalizedBot === "ads2";
  const isMedia = normalizedBot === "media";
  const token = String(
    isBot3
      ? env.BOT3_TELEGRAM_TOKEN || ""
      : isAds2
        ? env.ADS2_TELEGRAM_BOT_TOKEN || ""
        : isMedia
          ? env.MEDIA_BOT_TELEGRAM_TOKEN || ""
          : env.TELEGRAM_BOT_TOKEN || "",
  ).trim();
  if (!token) {
    return;
  }
  const callbackId = String((update.callback_query && update.callback_query.id) || "").trim();
  if (callbackId) {
    await fetch(`https://api.telegram.org/bot${token}/answerCallbackQuery`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        callback_query_id: callbackId,
        text: "Cloud đang xử lý, anh chờ em một chút.",
        show_alert: false,
      }),
    });
  }
  const chatId = chatIdFromUpdate(update);
  if (!chatId || chatTypeFromUpdate(update) !== "private") {
    return;
  }
  await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text: "Em nhận lệnh rồi. Cloud đang xử lý, anh chờ em một chút.",
    }),
  });
}

async function answerCallbackQuery(update, env, botName = "main") {
  const callbackQuery = update && update.callback_query;
  const callbackQueryId = String(callbackQuery && callbackQuery.id || "").trim();
  if (!callbackQueryId) {
    return;
  }

  const normalizedBot = String(botName || "main").trim().toLowerCase();
  const isBot3 = normalizedBot === "bot3";
  const isAds2 = normalizedBot === "ads2";
  const token = String(
    isBot3
      ? env.BOT3_TELEGRAM_TOKEN || ""
      : isAds2
        ? env.ADS2_TELEGRAM_BOT_TOKEN || ""
        : env.TELEGRAM_BOT_TOKEN || "",
  ).trim();
  if (!token) {
    return;
  }

  try {
    const response = await fetch(`https://api.telegram.org/bot${token}/answerCallbackQuery`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        callback_query_id: callbackQueryId,
        text: "Đã nhận lựa chọn, đang xử lý...",
        show_alert: false,
      }),
    });
    if (!response.ok) {
      const body = await response.text();
      console.warn(`Telegram callback acknowledgement failed: ${response.status} ${body.slice(0, 300)}`);
    }
  } catch (error) {
    // A callback acknowledgement must never prevent the actual update dispatch.
    console.warn("Telegram callback acknowledgement request failed:", error);
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/healthz") {
      return jsonResponse({ ok: true, service: "telegram-github-dispatcher" });
    }
    if (request.method === "POST" && url.pathname === "/schedule/mark") {
      return handleScheduleMark(request, env);
    }
    const botName =
      url.pathname === "/telegram/webhook/bot3"
        ? "bot3"
        : url.pathname === "/telegram/webhook/ads2"
          ? "ads2"
          : url.pathname === "/telegram/webhook/media"
            ? "media"
            : "main";
    if (
      request.method !== "POST"
      || !["/telegram/webhook", "/telegram/webhook/ads2", "/telegram/webhook/bot3", "/telegram/webhook/media"].includes(url.pathname)
    ) {
      return jsonResponse({ ok: false, error: "not_found" }, 404);
    }

    const expectedSecret = String(
      botName === "bot3"
        ? env.BOT3_TELEGRAM_WEBHOOK_SECRET || env.TELEGRAM_WEBHOOK_SECRET || ""
        : botName === "ads2"
          ? env.ADS2_TELEGRAM_WEBHOOK_SECRET || env.TELEGRAM_WEBHOOK_SECRET || ""
          : botName === "media"
            ? env.MEDIA_BOT_TELEGRAM_WEBHOOK_SECRET || env.TELEGRAM_WEBHOOK_SECRET || ""
        : env.TELEGRAM_WEBHOOK_SECRET || "",
    ).trim();
    const providedSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!expectedSecret || providedSecret !== expectedSecret) {
      return jsonResponse({ ok: false, error: "forbidden" }, 403);
    }

    let update;
    try {
      update = await request.json();
    } catch (_error) {
      return jsonResponse({ ok: false, error: "invalid_json" }, 400);
    }

    if (!shouldDispatch(update, env, botName)) {
      return jsonResponse({ ok: true, dispatched: false });
    }

    try {
      // A GitHub Actions cold start can exceed Telegram's callback-query
      // acknowledgement window. Acknowledge before dispatching the slow job.
      if (update.callback_query) {
        await answerCallbackQuery(update, env, botName);
      }
      await dispatchTelegramUpdate(update, env, botName);
      ctx.waitUntil(sendAck(update, env, botName));
      return jsonResponse({ ok: true, dispatched: true });
    } catch (error) {
      console.error(error);
      return jsonResponse({ ok: false, error: "dispatch_failed" }, 500);
    }
  },

  async scheduled(event, env) {
    const inputList = scheduledInputsFromCron(event.cron, event.scheduledTime);
    if (!inputList.length) {
      console.log(`No GitHub task mapped for cron: ${event.cron}`);
      return;
    }
    const failures = [];
    for (const inputs of inputList) {
      const label = [
        inputs.task,
        inputs.profile,
        inputs.slot,
      ].filter(Boolean).join(":");
      try {
        if (await hasLocalCompletionMark(inputs, event.scheduledTime, env)) {
          console.log(`Skipped GitHub task ${label} from cron ${event.cron}; local completion mark exists.`);
          continue;
        }
        const workflowFile = String(inputs.workflow_file || "").trim();
        const dispatchInputs = inputs.dispatch_inputs && typeof inputs.dispatch_inputs === "object"
          ? inputs.dispatch_inputs
          : Object.fromEntries(
            // Keep `task`: without it, free-scheduled-tasks.yml falls back to
            // its default task and can turn every cron dispatch into health checks.
            Object.entries(inputs).filter(([key]) => !["workflow_file", "dispatch_inputs"].includes(key)),
          );
        await dispatchGitHubInputs(dispatchInputs, env, workflowFile);
        console.log(`Dispatched GitHub task ${label} from cron ${event.cron}`);
      } catch (error) {
        failures.push(label);
        console.error(`Failed GitHub task dispatch ${label} from cron ${event.cron}:`, error);
      }
    }
    if (failures.length === inputList.length) {
      throw new Error(`All GitHub task dispatches failed for cron ${event.cron}: ${failures.join(", ")}`);
    }
  },
};
