/* 摄影展评分复核 —— 前端逻辑（原生 JS，调 REST API） */

async function api(path, opts = {}) {
  if (opts.body !== undefined) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(path, opts);
  let data = {};
  try { data = await resp.json(); } catch (e) { /* 忽略非 JSON */ }
  if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
  return data;
}

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let STATE = null;

async function refresh() {
  STATE = await api("/api/state");
  renderState();
  try {
    const rep = await api("/api/report");
    renderReport(rep);
  } catch (e) {
    $("report").innerHTML = `<p class="hint">${esc(e.message)}，请先录入评分并核算。</p>`;
  }
}

function renderState() {
  $("judge-list").innerHTML = STATE.judges.map(j => `<li>${esc(j.name)}</li>`).join("") || "<li class='hint'>（无）</li>";
  $("work-list").innerHTML = STATE.works.map(w => `<li>${esc(w.title)}</li>`).join("") || "<li class='hint'>（无）</li>";

  $("score-judge").innerHTML = STATE.judges.map(j => `<option value="${j.id}">${esc(j.name)}</option>`).join("");
  $("score-work").innerHTML = STATE.works.map(w => `<option value="${w.id}">${esc(w.title)}</option>`).join("");

  // 生效评分矩阵：行=评委，列=作品
  const byKey = {};
  for (const s of STATE.scores) byKey[s.judge_id + "/" + s.work_id] = s.score;
  let html = "<table><thead><tr><th>评委＼作品</th>" +
    STATE.works.map(w => `<th>${esc(w.title)}</th>`).join("") + "</tr></thead><tbody>";
  for (const j of STATE.judges) {
    html += `<tr><th>${esc(j.name)}</th>` +
      STATE.works.map(w => {
        const v = byKey[j.id + "/" + w.id];
        return `<td>${v === undefined ? "—" : esc(v)}</td>`;
      }).join("") + "</tr>";
  }
  html += "</tbody></table>";
  $("score-table").innerHTML = (STATE.judges.length && STATE.works.length) ? html : "<p class='hint'>（先添加评委和作品）</p>";

  $("pending-list").innerHTML = STATE.pending.map(p =>
    `<li>${esc(p.judge)} → 《${esc(p.work)}》：` +
    (p.score === null ? "<b class='warn-text'>撤分</b>" : `改为 <b>${esc(p.score)}</b>`) + "</li>"
  ).join("") || "<li class='hint'>（无待生效修改）</li>";
}

function orderText(order) {
  return order && order.length ? order.map(esc).join(" ＞ ") : "（空）";
}

function renderReport(rep) {
  let html = `<p class="hint">报告 #${rep.id} · 生成于 ${esc(rep.generated_at)}</p>`;

  // 两两比较
  html += "<h3>两两比较（只算都打过分的评委，高分一票，同分弃权）</h3><table><thead><tr>" +
    "<th>作品甲</th><th>作品乙</th><th>甲票</th><th>乙票</th><th>同分弃权</th><th>未同评</th><th>多数</th>" +
    "</tr></thead><tbody>";
  for (const p of rep.pairwise) {
    html += `<tr><td>${esc(p.a)}</td><td>${esc(p.b)}</td><td>${p.votes_a}</td><td>${p.votes_b}</td>` +
      `<td>${p.tie}</td><td>${p.no_score}</td><td>${p.winner ? esc(p.winner) + " 胜" : "无多数"}</td></tr>`;
  }
  html += "</tbody></table>";

  if (rep.has_cycle) {
    html += `<div class="alert bad"><b>多数关系成环！</b>冲突环：${rep.cycle.map(esc).join(" → ")}</div>`;
    if (rep.review.length) {
      html += `<h3>复核名单（去掉其全部评分后，全场由有环变无环的评委）</h3>`;
      for (const r of rep.review) {
        html += `<div class="alert warn-box"><b>${esc(r.judge)}</b>：建议优先复核。<br>` +
          `去掉后满足各对多数胜负的一种顺序：${orderText(r.order)}</div>`;
      }
    } else {
      html += `<p class="hint">去掉任何一位评委的全部评分都无法消除环，需整体复核。</p>`;
    }
  } else {
    html += `<div class="alert ok">多数关系无环。满足全部多数胜负的一种顺序：${orderText(rep.order)}</div>`;
  }
  $("report").innerHTML = html;
}

function toast(el, msg, bad) {
  el.innerHTML = msg ? `<div class="alert ${bad ? "bad" : "ok"}">${esc(msg)}</div>` : "";
}

async function guarded(fn) {
  try { await fn(); } catch (e) { alert(e.message); }
  await refresh();
}

window.addEventListener("DOMContentLoaded", () => {
  $("add-judge").onclick = () => guarded(async () => {
    const name = $("judge-name").value.trim();
    if (name) { await api("/api/judges", { method: "POST", body: { name } }); $("judge-name").value = ""; }
  });
  $("add-work").onclick = () => guarded(async () => {
    const title = $("work-title").value.trim();
    if (title) { await api("/api/works", { method: "POST", body: { title } }); $("work-title").value = ""; }
  });
  $("save-score").onclick = () => guarded(async () => {
    const judge_id = +$("score-judge").value, work_id = +$("score-work").value;
    const score = $("score-value").value;
    if (!judge_id || !work_id || score === "") throw new Error("请选择评委、作品并填写分数");
    await api("/api/scores", { method: "PUT", body: { judge_id, work_id, score: +score } });
    $("score-value").value = "";
  });
  $("withdraw-score").onclick = () => guarded(async () => {
    const judge_id = +$("score-judge").value, work_id = +$("score-work").value;
    if (!judge_id || !work_id) throw new Error("请选择评委和作品");
    await api("/api/scores", { method: "DELETE", body: { judge_id, work_id } });
  });
  $("clear-pending").onclick = () => guarded(async () => {
    await api("/api/pending", { method: "DELETE" });
  });
  $("settle").onclick = async () => {
    const delay = +$("settle-delay").value || 0;
    const fail = $("settle-fail").checked ? "&inject_failure=1" : "";
    $("settle").disabled = true;
    toast($("settle-msg"), "核算中……");
    try {
      const rep = await api(`/api/settle?delay=${delay}${fail}`, { method: "POST" });
      toast($("settle-msg"), `核算完成，报告 #${rep.id} 已生效`, false);
    } catch (e) {
      toast($("settle-msg"), e.message, true);
    } finally {
      $("settle").disabled = false;
    }
    await refresh();
  };
  refresh();
});
