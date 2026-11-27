import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { status } from "../components/common/status.js";
import { table } from "../components/common/table.js";
import { submit } from "../hooks/submit.js";
import { el } from "../utils/dom.js";
import { download, time } from "../utils/format.js";

const SEGMENT_LABELS = { organs: "琴体", visits: "维修单", readings: "测记" };

function progressOf(session) {
  if (session.result?.progress) return session.result.progress;
  const manifest = session.state?.manifest || session.manifest;
  const accepted = session.state?.accepted || {};
  const required = manifest?.order?.length || manifest?.required || 0;
  const verified = Object.keys(accepted).length;
  return { required, verified, missing: Math.max(required - verified, 0), complete: required > 0 && verified === required };
}

function gapKeys(session) {
  const manifest = session.state?.manifest || session.manifest;
  const accepted = session.state?.accepted || {};
  return (manifest?.order || []).filter(key => !accepted[key]);
}

function provenance(session) {
  if (Array.isArray(session.result?.rows) && session.result.rows.some(row => row["来源副本"])) {
    return session.result.rows;
  }
  const manifest = session.state?.manifest || session.manifest;
  const accepted = session.state?.accepted || {};
  return (manifest?.order || []).map(key => {
    const seal = manifest.fragments[key];
    const saved = accepted[key];
    const segmentLabel = SEGMENT_LABELS[seal.segment] || seal.segment;
    return saved ? {
      归档段: segmentLabel,
      片段号: seal.fragment_id,
      状态: "已验",
      来源副本: saved["来源副本"] || saved.source_copy_label || saved.source_copy,
      佐证副本: (saved.sources || []).map(item => item.copy_label).filter(Boolean).join("、") || "—",
      "SHA-256": saved.sha256?.slice(0, 16),
    } : {
      归档段: segmentLabel,
      片段号: seal.fragment_id,
      状态: "缺片",
      来源副本: "缺口",
      佐证副本: "—",
      "SHA-256": seal.sha256?.slice(0, 16),
    };
  });
}

function actionButton(label, action, kind = "button") {
  const issue = errorText();
  const button = el("button", { type: kind, class: kind === "button" ? "button" : null }, label);
  button.addEventListener("click", async () => {
    button.disabled = true;
    issue.textContent = "";
    try {
      await action();
    } catch (error) {
      issue.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  return el("div", { class: "action-row" }, button, issue);
}

function jsonDeliveryForm(session, onDelivered) {
  const textarea = el("textarea", {
    name: "delivery", rows: 8, spellcheck: "false",
    placeholder: '{"copy":"storeroom","segment":"readings","fragment_id":0,"version":"same-edition-2026-11","data_base64":"..."} 或 {"copies":{"库房":[...],"馆里":[...]}}',
  });
  const form = el("form", { class: "delivery-form" },
    field("送达片段 JSON", textarea, "支持单片段、fragments 数组、deliveries 批次或 copies 双副本映射；乱序和重复送达均可。"),
    errorText(),
    el("button", { type: "submit" }, "验封并送达"));
  submit(form, async values => {
    let body;
    try {
      body = JSON.parse(values.get("delivery"));
    } catch {
      throw new Error("送达内容不是合法 JSON");
    }
    const updated = await api.deliverFragments(session.id, body);
    await onDelivered(updated);
  });
  return form;
}

function detailPanel(session, user, reload) {
  const progress = progressOf(session);
  const gaps = gapKeys(session);
  const rows = provenance(session);
  const operator = user.role === "operator";
  const restored = session.status === "restored" || session.result?.restored;
  const summary = session.result?.summary
    || (progress.missing
      ? `尚缺 ${progress.missing} 片；已留住 ${progress.verified}/${progress.required} 个已验片段。重新进入或中断恢复后，已验片段无需重送。`
      : "全部片段已验封找齐，可以一并复原琴体、维修单和测记。");

  const gapPanel = section("缺口与恢复进度",
    el("div", { class: "progress-line", "data-testid": "recovery-progress" },
      el("progress", { max: progress.required || 1, value: progress.verified }, `${progress.verified}/${progress.required}`),
      el("strong", {}, `${progress.verified}/${progress.required} 已验片段`)),
    el("p", { "data-testid": "recovery-summary" }, summary),
    gaps.length ? el("ul", { class: "gap-list", "data-testid": "recovery-gaps" },
      gaps.map(key => el("li", {}, `缺口：${key}`))) : el("p", { "data-testid": "recovery-complete" }, "没有缺口。"));

  const provenancePanel = section("封存归属与片段来源",
    table(["归档段", "片段号", "状态", "来源副本", "佐证副本", "SHA-256", "回读对账"],
      rows.map(row => [
        row["归档段"], row["片段号"], row["状态"] || row.status,
        row["来源副本"],
        row["佐证副本"] || (Array.isArray(row.corroborating_copies) && row.corroborating_copies.length ? row.corroborating_copies.join("、") : "—"),
        (row["SHA-256"] || row.sha256 || "").slice(0, 16),
        row["回读对账"] || "—",
      ]),
      "片段来源与封存凭据对账"));

  const reconciliation = session.result?.reconciliation_rows || [];
  const resultPanel = reconciliation.length
    ? section("复原与回读对账", table(
      ["归档段", "片段数", "还原行数", "归档字节", "SHA-256", "回读SHA-256", "核验", "片段来源"],
      reconciliation.map(row => [
        row["归档段"], row["片段数"], row["还原行数"], row["归档字节"],
        (row["SHA-256"] || "").slice(0, 16), (row["回读SHA-256"] || "").slice(0, 16),
        row["核验"], row["片段来源"],
      ]),
      "段级回读对账"))
    : null;

  const links = el("div", { class: "action-row" },
    session.run_id ? el("a", { class: "button", href: `#evidence/${session.run_id}` }, "查看复原证明") : null,
    session.run_id ? el("a", { class: "quiet button", href: `#runs/${session.run_id}` }, "执行批次") : null);

  const exportButton = actionButton("导出续办/对账 JSON", async () => {
    const response = await api.recoveryExport(session.id);
    await download(response, `recovery-${session.code}.json`);
  });

  const controls = operator ? el("div", { class: "stack recovery-controls" },
    jsonDeliveryForm(session, reload),
    actionButton("恢复进度（模拟中断后重新进入）", async () => {
      const updated = await api.resumeRecovery(session.id);
      await reload(updated);
    }),
    session.demo?.withheld_fragments?.length ? actionButton("只送达找到的演示缺口片段", async () => {
      const updated = await api.demoDeliver(session.id, { all: true });
      await reload(updated);
    }) : null,
    actionButton(restored ? "已一并复原并完成回读" : "找齐后一并复原三类表", async () => {
      const updated = await api.restoreRecovery(session.id);
      await reload(updated);
    }),
    exportButton) : section("送达与复原", el("p", {}, "当前角色可查看进度、来源和证据；送达片段或执行复原需要资料操作员。"), exportButton);

  return el("div", { class: "stack recovery-detail", "data-testid": "recovery-detail" },
    section(`${session.code} · ${session.title}`,
      el("div", { class: "action-row" }, status(session.status), el("span", {}, `经办人 ${session.actor}`), el("time", {}, time(session.updated_at))),
      links,
      gapPanel),
    controls,
    provenancePanel,
    resultPanel);
}

export async function recoveryPage(config, user, route) {
  let sessions = await api.recoveries();
  const selected = route.id ? await api.recovery(route.id).catch(() => sessions[0]) : sessions[0];
  const detailHost = el("div", { class: "stack" });

  async function reload(current) {
    const id = current?.id || selected?.id;
    const fresh = await api.recovery(id);
    sessions = await api.recoveries();
    detailHost.replaceChildren(detailPanel(fresh, user, reload));
    listHost.replaceChildren(...buildListRows());
  }

  function buildListRows() {
    return [sessions.length ? table(["编号", "名称", "状态", "进度", "更新时间"], sessions.map(item => {
      const p = progressOf(item);
      return [
        el("a", { href: `#recovery/${item.id}`, "aria-current": selected?.id === item.id ? "true" : null }, item.code),
        item.title,
        status(item.status),
        `${p.verified}/${p.required}${p.missing ? `（缺 ${p.missing}）` : ""}`,
        time(item.updated_at),
      ];
    }), "双副本复原进度") : empty("还没有双副本补片进度。")];
  }

  const listHost = el("div", {}, ...buildListRows());
  if (selected) detailHost.append(detailPanel(selected, user, reload));
  else detailHost.append(empty("先生成一个双副本互损演练。"));

  const issue = errorText();
  const operator = user.role === "operator";
  const createPartial = el("button", { type: "button" }, "生成缺片/乱序送达演练");
  createPartial.addEventListener("click", async () => {
    createPartial.disabled = true;
    issue.textContent = "";
    try {
      const created = await api.createRecovery({ demo: true, partial: true, chunk_size: 48 });
      window.location.hash = `recovery/${created.id}`;
    } catch (error) {
      issue.textContent = error.message;
      createPartial.disabled = false;
    }
  });
  const createComplete = el("button", { type: "button" }, "生成已找齐双副本演练");
  createComplete.addEventListener("click", async () => {
    createComplete.disabled = true;
    issue.textContent = "";
    try {
      const created = await api.createRecovery({ demo: true, partial: false, deliver_withheld: true, chunk_size: 48 });
      window.location.hash = `recovery/${created.id}`;
    } catch (error) {
      issue.textContent = error.message;
      createComplete.disabled = false;
    }
  });

  return el("div", { class: "page recovery-page" },
    pageHeading("双副本补片", "库房和馆里各存一份同版维护卷；乱序片段按封存凭据认准归属，缺片留痕、已验留存，找齐后一并复原并逐段回读对账。"),
    operator ? section("新建续办", el("div", { class: "action-row" }, createPartial, createComplete), issue) : null,
    section("续办卷宗", listHost),
    detailHost);
}
