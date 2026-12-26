const state = {
  data: null,
  selectedAssets: new Set(),
};

const banner = document.getElementById("banner");

function showBanner(message, ok = false) {
  banner.textContent = message;
  banner.classList.toggle("hidden", !message);
  banner.classList.toggle("ok", Boolean(ok));
}

function money(value) {
  if (value === null || value === undefined || value === "") return "cost unknown";
  const amount = Number(value);
  if (Number.isNaN(amount)) return "cost unknown";
  return `$${amount.toFixed(4)}`;
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error || "Request failed");
  }
  return payload;
}

async function refresh() {
  state.data = await api("/api/state");
  render();
}

function setBusy(busy) {
  document.querySelectorAll("button").forEach((button) => {
    button.disabled = busy;
  });
}

async function run(action) {
  setBusy(true);
  showBanner("");
  try {
    await action();
    await refresh();
  } catch (error) {
    showBanner(error.message);
  } finally {
    setBusy(false);
  }
}

function render() {
  const data = state.data;
  if (!data) return;
  const key = data.api_key_present ? "API key found in the environment" : `Set ${data.api_key_env} for live calls`;
  const cost = data.costs && data.costs.known ? money(data.costs.total_usd) : "no cost logged yet";
  document.getElementById("status").innerHTML =
    `${key}<br>FFmpeg: ${data.ffmpeg_present ? "ready" : "missing"}<br>Spend: ${cost}`;

  renderAssets(data.assets || []);
  renderCharacters(data.characters || []);
  renderBrief(data.brief);
  renderPlan(data.plan, data.shots || []);
  renderExport(data);
}

function renderAssets(assets) {
  const list = document.getElementById("asset-list");
  const picks = document.getElementById("register-picks");
  list.innerHTML = "";
  picks.innerHTML = "";
  assets.forEach((asset) => {
    list.appendChild(thumb(asset, false));
    const pick = thumb(asset, true);
    picks.appendChild(pick);
  });
}

function thumb(asset, selectable) {
  const wrap = document.createElement("button");
  wrap.type = "button";
  wrap.className = "thumb" + (state.selectedAssets.has(asset.path) ? " selected" : "");
  wrap.innerHTML = `<img src="${asset.url}" alt=""><div>${asset.name}</div>`;
  if (selectable) {
    wrap.addEventListener("click", () => {
      if (state.selectedAssets.has(asset.path)) state.selectedAssets.delete(asset.path);
      else state.selectedAssets.add(asset.path);
      render();
    });
  }
  return wrap;
}

function renderCharacters(characters) {
  const root = document.getElementById("character-list");
  root.innerHTML = "";
  if (!characters.length) {
    root.innerHTML = `<p class="muted">No characters registered yet.</p>`;
    return;
  }
  characters.forEach((character) => {
    const card = document.createElement("div");
    card.className = "card";
    const images = (character.images || [])
      .map((image) => image.url ? `<img src="${image.url}" alt="${image.view}" style="width:72px;height:72px;object-fit:cover;margin-right:6px;">` : "")
      .join("");
    card.innerHTML = `
      <div class="shot-head">
        <strong>${character.name}</strong>
        <span>${character.kind} · ${character.approved ? "approved" : "needs approval"}</span>
      </div>
      <p class="hint">${character.style_notes || "No style notes"}</p>
      <div>${images}</div>
    `;
    const actions = document.createElement("div");
    actions.className = "row";
    if (!character.approved) {
      const approve = document.createElement("button");
      approve.className = "ok";
      approve.textContent = "Approve character";
      approve.addEventListener("click", () => run(async () => {
        await api("/api/characters/approve", jsonBody({ name: character.name }));
        showBanner(`Approved ${character.name}`, true);
      }));
      actions.appendChild(approve);
    }
    if (character.kind === "character") {
      const fill = document.createElement("button");
      fill.className = "secondary";
      fill.textContent = "Fill missing views";
      fill.addEventListener("click", () => run(async () => {
        const result = await api("/api/characters/fill-views", jsonBody({ name: character.name }));
        const generated = (result.result.generated || []).map((item) => `${item.view} ${money(item.cost_usd)}`).join(", ");
        showBanner(generated ? `Generated ${generated}` : (result.result.skipped || "No missing views"), true);
      }));
      actions.appendChild(fill);
    }
    card.appendChild(actions);
    root.appendChild(card);
  });
}

function renderBrief(brief) {
  const root = document.getElementById("brief-view");
  if (!brief) {
    root.textContent = "Analyze the input to write a content brief.";
    root.className = "panel muted";
    return;
  }
  root.className = "panel";
  const beats = (brief.beats || []).map((beat) => `${beat.index}. ${beat.summary}`).join("\n");
  root.textContent = [
    `Message: ${brief.main_message}`,
    `Style: ${brief.style}`,
    `Shots: ${brief.target_shot_count} · Duration: ${brief.target_duration_seconds}s`,
    `Analyze cost: ${money(brief.cost_usd)}`,
    "",
    "Beats:",
    beats,
  ].join("\n");
}

function renderPlan(plan, shots) {
  const planRoot = document.getElementById("plan-view");
  const reviewRoot = document.getElementById("review-view");
  planRoot.innerHTML = "";
  reviewRoot.innerHTML = "";
  if (!plan || !(plan.shots || []).length) {
    planRoot.innerHTML = `<p class="muted">Plan shots after the content brief is ready.</p>`;
    reviewRoot.innerHTML = `<p class="muted">Generated clips will show up here.</p>`;
    return;
  }
  const generated = Object.fromEntries(shots.map((shot) => [shot.shot_id, shot]));
  plan.shots.forEach((item) => {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div class="shot-head">
        <strong>${item.shot_id}</strong>
        <span>${item.kind} · ${item.route} · ${item.model}</span>
      </div>
      <p>${item.action || item.prompt}</p>
    `;
    planRoot.appendChild(card);

    const review = document.createElement("div");
    review.className = "card";
    const current = generated[item.shot_id];
    review.innerHTML = `
      <div class="shot-head">
        <strong>${item.shot_id}</strong>
        <span>${current ? current.approval_status : "not generated"} · ${current ? money(current.cost_usd) : ""}</span>
      </div>
      <p>${item.prompt}</p>
    `;
    if (item.kind === "image") {
      const button = document.createElement("button");
      button.textContent = "Generate missing view";
      button.addEventListener("click", () => run(async () => {
        await api("/api/shots/generate", jsonBody({ shot_id: item.shot_id }));
        showBanner(`Generated views for ${item.character || item.shot_id}`, true);
      }));
      review.appendChild(button);
    } else if (current && current.clip_url) {
      const video = document.createElement("video");
      video.src = current.clip_url;
      video.controls = true;
      review.appendChild(video);
      const actions = document.createElement("div");
      actions.className = "row";
      const approve = document.createElement("button");
      approve.className = "ok";
      approve.textContent = "Approve";
      approve.addEventListener("click", () => run(async () => {
        await api("/api/shots/approve", jsonBody({ shot_id: item.shot_id }));
        showBanner(`Approved ${item.shot_id}`, true);
      }));
      const reject = document.createElement("button");
      reject.className = "bad";
      reject.textContent = "Reject";
      reject.addEventListener("click", () => run(async () => {
        await api("/api/shots/reject", jsonBody({ shot_id: item.shot_id, regenerate: false }));
        showBanner(`Rejected ${item.shot_id}`, true);
      }));
      const regen = document.createElement("button");
      regen.className = "secondary";
      regen.textContent = "Reject and regenerate";
      regen.addEventListener("click", () => run(async () => {
        const prompt = window.prompt("Slight prompt change (blank keeps the current prompt)", current.prompt || item.prompt);
        await api("/api/shots/reject", jsonBody({
          shot_id: item.shot_id,
          regenerate: true,
          prompt: prompt || undefined,
        }));
        showBanner(`Regenerated ${item.shot_id}`, true);
      }));
      actions.append(approve, reject, regen);
      review.appendChild(actions);
    } else {
      const button = document.createElement("button");
      button.textContent = "Generate shot";
      button.addEventListener("click", () => run(async () => {
        showBanner(`Generating ${item.shot_id}… this can take a few minutes.`);
        await api("/api/shots/generate", jsonBody({ shot_id: item.shot_id }));
        showBanner(`Generated ${item.shot_id}`, true);
      }));
      review.appendChild(button);
    }
    reviewRoot.appendChild(review);
  });
}

function renderExport(data) {
  const root = document.getElementById("export-view");
  const sequence = data.sequence || [];
  const summary = data.summary;
  root.innerHTML = `<p>Approved shots: ${sequence.map((item) => item.shot_id).join(", ") || "none"}</p>`;
  if (data.reel_url) {
    const video = document.createElement("video");
    video.src = data.reel_url;
    video.controls = true;
    root.appendChild(video);
  }
  if (summary) {
    const note = document.createElement("p");
    note.textContent = `Export cost: ${money(summary.total_cost_usd)} · models: ${(summary.models_used || []).join(", ") || "none"}`;
    root.appendChild(note);
  }
}

function jsonBody(payload) {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  };
}

document.getElementById("upload-btn").addEventListener("click", () => run(async () => {
  const files = document.getElementById("image-files").files;
  if (!files.length) throw new Error("Choose at least one image");
  const body = new FormData();
  Array.from(files).forEach((file) => body.append("images", file, file.name));
  await api("/api/upload", { method: "POST", body });
  showBanner("Images uploaded", true);
}));

document.getElementById("analyze-btn").addEventListener("click", () => run(async () => {
  const text = document.getElementById("brief-text").value;
  await api("/api/analyze", jsonBody({ text }));
  showBanner("Content brief written", true);
}));

document.getElementById("register-btn").addEventListener("click", () => run(async () => {
  const images = Array.from(state.selectedAssets);
  await api("/api/characters/register", jsonBody({
    name: document.getElementById("char-name").value,
    kind: document.getElementById("char-kind").value,
    style_notes: document.getElementById("char-notes").value,
    images,
  }));
  state.selectedAssets.clear();
  showBanner("Character registered. Approve it when the references look right.", true);
}));

document.getElementById("plan-btn").addEventListener("click", () => run(async () => {
  const style = document.getElementById("style-select").value;
  await api("/api/plan", jsonBody({ style: style || null }));
  showBanner("Shot plan written", true);
}));

document.getElementById("export-btn").addEventListener("click", () => run(async () => {
  await api("/api/export", jsonBody({
    crossfade: document.getElementById("opt-crossfade").checked,
    no_chain: !document.getElementById("opt-chain").checked,
    voiceover: document.getElementById("opt-voiceover").checked,
    long_version: document.getElementById("opt-long").checked,
  }));
  showBanner("Reel exported", true);
}));

refresh().catch((error) => showBanner(error.message));
