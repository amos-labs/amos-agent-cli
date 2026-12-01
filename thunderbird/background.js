"use strict";

const port = messenger.runtime.connectNative("com.amoslabs.local_agent_mail");
const drafts = new Set();

function header(message) {
  return {
    id: message.id,
    subject: message.subject || "",
    from: message.author,
    date: message.date?.toISOString(),
    read: message.read,
    folder: message.folder?.name || "",
  };
}

function integerId(value) {
  if (!Number.isSafeInteger(value) || value < 0) throw new Error("Expected a Thunderbird message or draft ID.");
  return value;
}

async function preview(tabId) {
  if (!drafts.has(tabId)) throw new Error("Draft is not an open draft created by this bridge.");
  const details = await messenger.compose.getComposeDetails(tabId);
  const attachments = await messenger.compose.listAttachments(tabId);
  return {
    from: details.from,
    to: details.to || [],
    cc: details.cc || [],
    bcc: details.bcc || [],
    subject: details.subject || "",
    body: details.plainTextBody || "",
    attachments: attachments.map(({ id, name, size }) => ({ id, name, size })),
  };
}

async function draft(method, args) {
  if (typeof args.body !== "string" || !args.body.trim() || args.body.length > 12000) {
    throw new Error("Draft body must have 1–12000 characters.");
  }
  const details = { isPlainText: true, plainTextBody: args.body };
  let tab;
  if (method === "draft_reply") {
    tab = await messenger.compose.beginReply(integerId(args.message_id), "replyToSender", details);
  } else {
    if (typeof args.to !== "string" || typeof args.subject !== "string" || !args.to.trim() || !args.subject.trim()) {
      throw new Error("Provide a recipient and subject.");
    }
    tab = await messenger.compose.beginNew({ ...details, to: [args.to], subject: args.subject });
  }
  drafts.add(tab.id);
  await messenger.compose.saveMessage(tab.id, { mode: "draft" });
  const saved = await preview(tab.id);
  return { draft_id: tab.id, to: saved.to, subject: saved.subject, status: "saved" };
}

async function act(method, args) {
  if (method === "status") return { connected: true };
  if (method === "search") {
    if (typeof args.query !== "string" || !args.query.trim() || args.query.length > 300) {
      throw new Error("Use a search query of 1–300 characters.");
    }
    const criteria = { fullText: args.query.trim() };
    const result = await messenger.messages.query(criteria);
    return { messages: result.messages.slice(0, 15).map(header), more: !!result.id || result.messages.length > 15 };
  }
  if (method === "read") {
    const id = integerId(args.message_id);
    const message = await messenger.messages.get(id);
    const parts = await messenger.messages.listInlineTextParts(id);
    let text = parts.filter(part => part.contentType === "text/plain").map(part => part.content).join("\n");
    if (!text) {
      const html = parts.find(part => part.contentType === "text/html");
      if (html) text = await messenger.messengerUtilities.convertToPlainText(html.content);
    }
    return { ...header(message), body: text.slice(0, 4200), truncated: text.length > 4200 };
  }
  if (method === "mark_read" || method === "archive") {
    const id = integerId(args.message_id);
    if (method === "mark_read") await messenger.messages.update(id, { read: true });
    else await messenger.messages.archive([id]);
    return { message_id: id, status: method === "archive" ? "archived" : "read" };
  }
  if (method === "draft_reply" || method === "draft_new") return draft(method, args);
  if (method === "preview_draft") return preview(integerId(args.draft_id));
  if (method === "send_draft") {
    const id = integerId(args.draft_id);
    const latest = await preview(id);
    if (JSON.stringify(latest) !== JSON.stringify(args.confirmed)) {
      throw new Error("Draft changed after confirmation. Review it again before sending.");
    }
    const receipt = await messenger.compose.sendMessage(id, { mode: "sendNow" });
    drafts.delete(id);
    return { status: "sent", header_message_id: receipt.headerMessageId || null };
  }
  throw new Error("Unknown bridge operation.");
}

messenger.tabs.onRemoved.addListener(id => drafts.delete(id));
port.onMessage.addListener(async ({ id, method, args }) => {
  try {
    port.postMessage({ id, result: await act(method, args) });
  } catch (error) {
    port.postMessage({ id, error: String(error.message || error).slice(0, 500) });
  }
});
