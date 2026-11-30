// AuroQuant Telegram bot — Cloudflare Workers (free plan), single file, no dependencies.
//
// Settings (Cloudflare dashboard → Worker → Settings → Variables):
//   BOT_TOKEN       (secret)  token from @BotFather
//   WEBHOOK_SECRET  (secret)  any random string; also passed to setWebhook as secret_token
//   ADMIN_CHAT_ID   (text)    Leo's own Telegram user ID (numbers only)
//   SITE_URL        (text)    e.g. https://auroquant.github.io
//   XS_LINK         (text)    XS partner (IB) link
//   HFM_LINK        (text)    HFM partner link — leave empty until HFM is confirmed
//
// How it works (no database needed):
//   • Users tap FAQ buttons → instant answers.
//   • Users type anything else → forwarded to Leo with a "uid:" tag.
//   • Leo REPLIES to that forwarded message (text, file, photo…) → the bot copies it to the user.
//   • "I opened an account" → broker → Japan-residency check → account number (ForceReply)
//     → sent to Leo with buttons. Leo checks the IB portal, then replies with the EA file.

const API = (env, method) => `https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`;

async function tg(env, method, body) {
  const res = await fetch(API(env, method), {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!data.ok) console.log("Telegram error", method, JSON.stringify(data));
  return data;
}

// ---------- texts ----------

const WELCOME =
  "Welcome to *AuroQuant* — Japanese-engineered Gold EAs for MT5.\n\n" +
  "Our EAs are *free* when you trade through our partner broker. " +
  "Tap a question below, or just type your message and we'll get back to you.";

const FAQ = {
  free: {
    q: "Is the EA free?",
    a: (env) =>
      "Yes. There is no fee for the EA.\n\n" +
      "You open a trading account through our partner link, and the broker pays us a referral commission based on your trading activity. That's how we keep the EAs free.",
  },
  open: {
    q: "How do I open an account?",
    a: (env) => {
      let t = "1. Open an *MT5 hedging account* with our partner link:\n";
      t += env.XS_LINK ? `• XS: ${env.XS_LINK}\n` : "• XS: link coming soon\n";
      t += env.HFM_LINK ? `• HFM: ${env.HFM_LINK}\n` : "• HFM: coming soon (XS for now)\n";
      t += "\n2. Verify your account and make a deposit.\n";
      t += "3. Come back here and tap *✅ I opened an account*.\n\n";
      t += "Already have an XS account? It usually can't be moved under our link. XS allows multiple accounts — register a new one with a different email address.";
      return t;
    },
  },
  capital: {
    q: "How much money do I need?",
    a: (env) =>
      "TickScalper guide (examples only):\n" +
      "• About $100 → 0.01–0.02 lot on a *cent* account\n" +
      "• $700+ → 0.1 lot on a *cent* account\n" +
      "• $3,500+ → *Pro* account, lot sized to balance\n\n" +
      "A smaller lot relative to your balance means smaller swings. Only trade money you can afford to lose.",
  },
  which: {
    q: "Which EA suits me?",
    a: (env) =>
      "*TickScalper* (XS only): many trades, switches between trend and range logic, stop loss in every mode. Uses averaging in range mode.\n\n" +
      "*AI Scalper Hedge* (XS, HFM soon): manages exposure with hedged positions.\n\n" +
      "Not sure? Type your balance and experience level and we'll suggest one.",
  },
  vps: {
    q: "Do I need a VPS?",
    a: (env) =>
      "Strongly recommended. The EA needs MT5 running 24/5 with a stable connection. A home PC that sleeps or restarts can miss trades or leave positions unmanaged.",
  },
  risk: {
    q: "Is it risky?",
    a: (env) =>
      "Yes. Trading gold with leverage is high risk and you can lose your whole deposit. " +
      "Backtests and past results don't guarantee the future. " +
      "We recommend pausing around major news (NFP, CPI, FOMC) and checking your margin regularly.",
  },
  country: {
    q: "Is my country supported?",
    a: (env) =>
      "Anyone the broker accepts, *except residents of Japan*. " +
      "Brokers don't accept clients from some countries (for example the United States) — check the broker's sign-up page.",
  },
};

const MAIN_MENU = {
  inline_keyboard: [
    [{ text: "💰 Is the EA free?", callback_data: "faq:free" }],
    [{ text: "🏦 How to open an account", callback_data: "faq:open" }],
    [{ text: "💵 How much money?", callback_data: "faq:capital" }, { text: "🤖 Which EA?", callback_data: "faq:which" }],
    [{ text: "🖥 VPS?", callback_data: "faq:vps" }, { text: "⚠️ Risk", callback_data: "faq:risk" }, { text: "🌍 Countries", callback_data: "faq:country" }],
    [{ text: "✅ I opened an account", callback_data: "acct:start" }],
    [{ text: "💬 Ask a question", callback_data: "ask" }],
  ],
};

const BACK = { inline_keyboard: [[{ text: "← Back to menu", callback_data: "menu" }]] };

// Marker text used in ForceReply prompts so we can recognise the answer without a database.
const ACCT_PROMPT = (broker) => `Please reply with your ${broker} MT5 account number (numbers only).`;
const ACCT_RE = /Please reply with your (XS|HFM) MT5 account number/;

// ---------- helpers ----------

// Texts above use *bold*. Convert to Telegram HTML so links with "_" etc. never break parsing.
function html(t) {
  return t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\*([^*\n]+)\*/g, "<b>$1</b>");
}

function who(from) {
  const name = [from.first_name, from.last_name].filter(Boolean).join(" ");
  const user = from.username ? ` @${from.username}` : "";
  return `${name}${user}`;
}

// Tag that lets Leo's replies find their way back to the user.
const tag = (uid) => `uid:${uid}`;
function uidFrom(msg) {
  const text = (msg && (msg.text || msg.caption)) || "";
  const m = text.match(/uid:(\d+)/);
  return m ? Number(m[1]) : null;
}

async function sendMenu(env, chatId, text = WELCOME) {
  return tg(env, "sendMessage", { chat_id: chatId, text: html(text), parse_mode: "HTML", reply_markup: MAIN_MENU, disable_web_page_preview: true });
}

async function notifyAdmin(env, text, extra = {}) {
  return tg(env, "sendMessage", { chat_id: env.ADMIN_CHAT_ID, text, disable_web_page_preview: true, ...extra });
}

// ---------- handlers ----------

async function onCallback(env, cq) {
  const chatId = cq.message.chat.id;
  const msgId = cq.message.message_id;
  const data = cq.data || "";
  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });

  if (data === "menu") {
    return tg(env, "editMessageText", { chat_id: chatId, message_id: msgId, text: html(WELCOME), parse_mode: "HTML", reply_markup: MAIN_MENU });
  }

  if (data.startsWith("faq:")) {
    const item = FAQ[data.slice(4)];
    if (!item) return;
    return tg(env, "editMessageText", {
      chat_id: chatId, message_id: msgId, text: html(`*${item.q}*\n\n${item.a(env)}`),
      parse_mode: "HTML", reply_markup: BACK, disable_web_page_preview: true,
    });
  }

  if (data === "ask") {
    return tg(env, "sendMessage", { chat_id: chatId, text: "Sure — type your question in English and send it. We usually reply within 24 hours." });
  }

  if (data === "acct:start") {
    return tg(env, "sendMessage", {
      chat_id: chatId, text: "Great! Which broker did you open the account with?",
      reply_markup: { inline_keyboard: [[{ text: "XS", callback_data: "acct:XS" }, { text: "HFM", callback_data: "acct:HFM" }]] },
    });
  }

  if (data === "acct:XS" || data === "acct:HFM") {
    const broker = data.slice(5);
    return tg(env, "editMessageText", {
      chat_id: chatId, message_id: msgId,
      text: "One quick check: our EAs are not available to residents of Japan. Do you live outside Japan?",
      reply_markup: { inline_keyboard: [[
        { text: "Yes, I live outside Japan", callback_data: `res:ok:${broker}` },
        { text: "I live in Japan", callback_data: "res:jp" },
      ]] },
    });
  }

  if (data === "res:jp") {
    return tg(env, "editMessageText", {
      chat_id: chatId, message_id: msgId,
      text: "Sorry — the AuroQuant EAs are not offered to residents of Japan.",
    });
  }

  if (data.startsWith("res:ok:")) {
    const broker = data.slice(7);
    await tg(env, "editMessageText", { chat_id: chatId, message_id: msgId, text: `Broker: ${broker} ✓  Residence: outside Japan ✓` });
    return tg(env, "sendMessage", {
      chat_id: chatId, text: ACCT_PROMPT(broker),
      reply_markup: { force_reply: true, input_field_placeholder: "e.g. 12345678" },
    });
  }

  // Admin quick actions on account submissions
  if (data.startsWith("adm:") && String(cq.from.id) === String(env.ADMIN_CHAT_ID)) {
    const [, action, uid] = data.split(":");
    if (action === "notfound") {
      await tg(env, "sendMessage", {
        chat_id: Number(uid),
        text: "We couldn't find this account under our partner link yet. Please check that you registered through our link (an existing account can't be moved). If you just signed up, verification can take a little time — we'll check again. Reply here with any questions.",
      });
      return tg(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: { inline_keyboard: [[{ text: "→ Sent: not found", callback_data: "noop" }]] } });
    }
    if (action === "ok") {
      await tg(env, "sendMessage", { chat_id: Number(uid), text: "✅ Your account is confirmed. We'll send you the EA file and setup guide here shortly." });
      return tg(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: { inline_keyboard: [[{ text: "→ Confirmed. Reply to this message with the EA file.", callback_data: "noop" }]] } });
    }
  }
}

async function onAdminMessage(env, msg) {
  const target = uidFrom(msg.reply_to_message);
  if (!target) {
    if (msg.text === "/start" || msg.text === "/help") {
      return notifyAdmin(env,
        "Admin mode.\n\n• Reply to any forwarded message (tagged uid:…) with text, a file or a photo — it goes to that user.\n" +
        "• Account submissions come with ✅ / ❌ buttons.\n• /menu shows the user menu, so you can test the user side yourself.");
    }
    // Anything else from the admin is handled like a normal user, so Leo can test every flow himself.
    return onUserMessage(env, msg);
  }
  const res = await tg(env, "copyMessage", { chat_id: target, from_chat_id: msg.chat.id, message_id: msg.message_id });
  return tg(env, "sendMessage", {
    chat_id: msg.chat.id, reply_to_message_id: msg.message_id,
    text: res.ok ? "✓ Sent" : `✗ Not sent: ${res.description || "unknown error"}`,
  });
}

async function onUserMessage(env, msg) {
  const chatId = msg.chat.id;
  const text = msg.text || "";

  if (text === "/start" || text === "/menu") return sendMenu(env, chatId);

  // Answer to the account-number prompt
  const replied = msg.reply_to_message && msg.reply_to_message.from && msg.reply_to_message.from.is_bot ? msg.reply_to_message.text || "" : "";
  const m = replied.match(ACCT_RE);
  if (m) {
    const broker = m[1];
    const acct = text.replace(/\s/g, "");
    if (!/^\d{5,12}$/.test(acct)) {
      return tg(env, "sendMessage", { chat_id: chatId, text: "That doesn't look like an account number. " + ACCT_PROMPT(broker), reply_markup: { force_reply: true } });
    }
    await notifyAdmin(env,
      `🆕 ACCOUNT\nBroker: ${broker}\nAccount: ${acct}\nFrom: ${who(msg.from)}\nResidence: outside Japan (self-declared)\n${tag(chatId)}\n\n` +
      "Check the IB portal, then tap a button. To send the EA, reply to this message with the file.",
      { reply_markup: { inline_keyboard: [[
        { text: "✅ Linked", callback_data: `adm:ok:${chatId}` },
        { text: "❌ Not found", callback_data: `adm:notfound:${chatId}` },
      ]] } });
    return tg(env, "sendMessage", { chat_id: chatId, text: `Thanks! We received your ${broker} account number (${acct}). We'll check it against our partner link and send you the EA here — usually within 24 hours.` });
  }

  // Anything else → forward to Leo
  if (msg.text) {
    await notifyAdmin(env, `💬 QUESTION\nFrom: ${who(msg.from)}\n${tag(chatId)}\n\n${msg.text}`);
  } else {
    await notifyAdmin(env, `📎 ATTACHMENT\nFrom: ${who(msg.from)}\n${tag(chatId)}`);
    await tg(env, "copyMessage", { chat_id: env.ADMIN_CHAT_ID, from_chat_id: chatId, message_id: msg.message_id });
  }
  return tg(env, "sendMessage", {
    chat_id: chatId,
    text: "Thanks — your message has been passed to our team. We usually reply within 24 hours.\nMeanwhile, the menu may already have your answer:",
    reply_markup: MAIN_MENU,
  });
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("AuroQuant bot is running.");
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }
    const update = await request.json().catch(() => null);
    if (!update) return new Response("ok");
    try {
      if (update.callback_query) {
        await onCallback(env, update.callback_query);
      } else if (update.message && update.message.chat.type === "private") {
        const msg = update.message;
        if (String(msg.from.id) === String(env.ADMIN_CHAT_ID)) await onAdminMessage(env, msg);
        else await onUserMessage(env, msg);
      }
    } catch (e) {
      console.log("handler error", e && e.stack);
    }
    // Always 200 so Telegram doesn't retry the same update forever.
    return new Response("ok");
  },
};
