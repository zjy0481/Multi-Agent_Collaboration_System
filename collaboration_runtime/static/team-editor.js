"use strict";

let editor = null, memberRequest = 0;

function closeEditors() {
  memberRequest++;
  editor = null;
  for (const id of ["editor", "members"]) if ($(id).open) $(id).close();
  $("editor-form").reset();
  $("role-list").replaceChildren();
  $("member-list").replaceChildren();
  $("lead-info").textContent = "";
  $("editor-error").textContent = "";
  $("setup-status").textContent = "";
}

function generatedId(name, otherIds) {
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 58);
  const valid = /^[a-z]/.test(base) ? base : "agent";
  let candidate = valid, suffix = 2;
  while (otherIds.has(candidate)) candidate = valid + "_" + suffix++;
  return candidate;
}
function newRole() {
  const used = new Set([...editor.existing, ...editor.roles.map(r => r.role_id)]);
  return {name: "", role_id: generatedId("", used), prompt: "", automatic: true};
}
function editorStatus(message, busy = false) {
  editor.busy = busy;
  $("editor-fields").disabled = busy;
  for (const id of ["save-team", "cancel-editor", "close-editor"]) $(id).disabled = busy;
  $("setup-status").textContent = message || (editor.adding ? "新成员将拥有独立会话和工作区。" : "创建时自动识别或补充 Lead。");
  $("editor-error").textContent = "";
}
function openEditor(team = null) {
  setMenu(false);
  closeEditors();
  editor = {
    adding: !!team, teamId: team?.team_id, version: team?.contract.version,
    existing: new Set(team?.members.map(m => m.role_id)), roles: [], index: 0, request: null,
  };
  editor.roles.push(newRole());
  $("editor").classList.toggle("adding", editor.adding);
  $("team-fields").hidden = $("role-picker").hidden = $("observe-option").hidden = editor.adding;
  $("editor-title").textContent = team ? "添加 Agent · " + team.name : "新建团队";
  $("save-team").textContent = team ? "确认添加" : "创建团队";
  editorStatus("");
  selectRole(0);
  $("editor").showModal();
  $(team ? "role-name" : "team-name").focus();
}
function renderRoles() {
  $("role-count").textContent = `团队成员 · ${editor.roles.length}`;
  $("role-list").replaceChildren();
  editor.roles.forEach((role, index) => {
    const row = simpleButton(null, "contact", () => selectRole(index));
    row.setAttribute("aria-pressed", String(index === editor.index));
    const name = role.name.trim() || `角色 ${index + 1}`;
    row.append(avatar(null, name, index), element("span", name, "contact-name"));
    $("role-list").append(row);
  });
  $("remove-role").hidden = editor.roles.length < 2;
}
function countPrompt() {
  $("prompt-count").textContent = `${Array.from(editor.roles[editor.index].prompt).length} / 12000`;
}
function selectRole(index) {
  editor.index = index;
  const role = editor.roles[index];
  $("role-name").value = role.name;
  $("role-id").value = role.role_id;
  $("role-prompt").value = role.prompt;
  $("editor-error").textContent = "";
  countPrompt();
  renderRoles();
  $("role-list").children[index].scrollIntoView({block: "nearest", inline: "nearest"});
}
async function importRoster(file) {
  if (!file || !editor || editor.adding || editor.busy) return;
  const current = editor;
  if (editor.roles.some(r => r.name || r.prompt || !r.automatic) && !confirm("用导入的角色替换当前角色列表？")) return;
  editorStatus("正在校验角色清单…", true);
  try {
    const roster = await readFileText(file, [".md"], 250000);
    if (current !== editor) return;
    const parsed = await post("/v1/teams/preview", {roster});
    if (current !== editor) return;
    editor.roles = parsed.roles;
    if (!$("team-name").value.trim()) $("team-name").value = parsed.name;
    selectRole(0);
    editorStatus(`已导入 ${parsed.roles.length} 个角色，请核对提示词。`);
  } catch (err) {
    if (current !== editor) return;
    editorStatus("");
    $("editor-error").textContent = err.message;
  }
}
function validRoles() {
  const ids = new Set(editor.existing);
  for (const [index, role] of editor.roles.entries()) {
    const invalid = (field, message) => {
      selectRole(index);
      $("editor-error").textContent = `第 ${index + 1} 个角色 · ${message}`;
      $(field).focus();
      return false;
    };
    if (!role.name.trim() || Array.from(role.name.trim()).length > 120)
      return invalid("role-name", "请填写 1 到 120 字的角色名称。");
    if (!/^[a-z][a-z0-9_-]{0,63}$/.test(role.role_id))
      return invalid("role-id", "请检查角色 ID 的格式。");
    if (ids.has(role.role_id)) return invalid("role-id", "角色 ID 重复，请更换。");
    ids.add(role.role_id);
    if (!role.prompt.trim() || Array.from(role.prompt).length > 12000)
      return invalid("role-prompt", "请填写 1 到 12000 字的角色提示词。");
  }
  return true;
}
async function saveTeam(event) {
  event.preventDefault();
  if (!editor || editor.busy) return;
  const name = $("team-name").value.trim();
  if (!editor.adding && !name) {
    $("editor-error").textContent = "请填写团队名称。";
    $("team-name").focus();
    return;
  }
  if (!validRoles()) return;
  const roles = editor.roles.map(({name, role_id, prompt}) => ({name: name.trim(), role_id, prompt}));
  const body = editor.adding ? {...roles[0], expected_version: editor.version}
    : {name, roles, observe_collaboration: $("observe-new").checked};
  const signature = JSON.stringify(body);
  if (editor.request?.signature !== signature) editor.request = {signature, request_id: key()};
  const current = editor;
  editorStatus(editor.adding ? "正在初始化成员工作区…" : "正在识别 Lead 并初始化工作区…", true);
  let team;
  try {
    const url = editor.adding ? `/v1/teams/${encodeURIComponent(editor.teamId)}/members` : "/v1/teams";
    team = await post(url, {...body, request_id: editor.request.request_id});
  } catch (err) {
    if (current !== editor) return;
    if (err.status === 409 && editor.adding) {
      // Keep the draft, but require another explicit submit against the fresh contract.
      try {
        const fresh = await api(`/v1/teams/${encodeURIComponent(editor.teamId)}`);
        if (current !== editor) return;
        editor.version = fresh.contract.version;
        editor.existing = new Set(fresh.members.map(m => m.role_id));
        refreshActivity();
      } catch (refreshError) {
        if (current !== editor) return;
        err = refreshError;
      }
    }
    editorStatus("");
    $("editor-error").textContent = err.message;
    return;
  }
  if (current !== editor) return;
  closeEditors();
  try {
    if (current.adding) await refreshActivity();
    else await loadTeams(team.team_id);
    notice(current.adding ? `${roles[0].name} 已加入团队。` : `${team.name} 已创建。`);
  } catch (err) { notice(`团队已保存，请刷新工作台。${err.message}`); }
}

async function viewMembers(add = false) {
  if (!state.team || !operator()) return;
  const request = ++memberRequest;
  try {
    const team = await api(teamPath());
    if (request !== memberRequest || team.team_id !== state.team || !operator()) return;
    if (add) return openEditor(team);
    setMenu(false);
    $("lead-info").textContent = `${nameOf(team.lead_member_id)} · ${team.generated_lead ? "系统补充的" : "自动识别的"} Lead。${team.lead_reason}`;
    const list = $("member-list");
    list.replaceChildren();
    for (const m of team.members) {
      const row = element("details");
      const head = element("summary");
      head.append(avatar(m.member_id), element("strong", m.name), element("small", m.role_id));
      if (m.member_id === team.lead_member_id) head.append(element("span", "Lead", "lead"));
      head.append(icon("down"));
      row.append(head, element("p", m.prompt, "prompt"));
      list.append(row);
    }
    $("add-member").onclick = () => openEditor(team);
    $("members").showModal();
  } catch (err) { if (request === memberRequest) notice(err.message); }
}
function bindTeamEditor() {
  $("new-team").onclick = $("start-team").onclick = () => openEditor();
  $("start-import").onclick = () => { openEditor(); $("roster-file").click(); };
  $("manage-members").onclick = () => viewMembers();
  $("add-agent").onclick = () => viewMembers(true);
  $("close-members").onclick = $("cancel-editor").onclick = $("close-editor").onclick = closeEditors;
  $("editor").oncancel = event => { event.preventDefault(); if (!editor.busy) closeEditors(); };
  $("editor-form").onsubmit = saveTeam;
  $("append-role").onclick = () => {
    editor.roles.push(newRole());
    selectRole(editor.roles.length - 1);
    $("role-name").focus();
  };
  $("remove-role").onclick = () => {
    if (editor.roles.length <= 1) return;
    editor.roles.splice(editor.index, 1);
    selectRole(Math.min(editor.index, editor.roles.length - 1));
  };
  $("role-name").oninput = e => {
    const role = editor.roles[editor.index];
    role.name = e.target.value;
    if (role.automatic) {
      const used = new Set([...editor.existing, ...editor.roles.filter(r => r !== role).map(r => r.role_id)]);
      role.role_id = $("role-id").value = generatedId(role.name, used);
    }
    renderRoles();
  };
  $("role-id").oninput = e => {
    const role = editor.roles[editor.index];
    role.role_id = e.target.value;
    role.automatic = false;
  };
  $("role-prompt").oninput = e => { editor.roles[editor.index].prompt = e.target.value; countPrompt(); };
  $("import-roles").onclick = () => $("roster-file").click();
  $("roster-file").onchange = e => {
    const file = e.target.files[0];
    e.target.value = "";
    importRoster(file);
  };
  $("editor").ondragover = e => {
    if (e.dataTransfer.types.includes("Files")) {
      e.preventDefault();
      if (!editor.adding) $("team-fields").classList.add("drag-over");
    }
  };
  $("editor").ondragleave = () => $("team-fields").classList.remove("drag-over");
  $("editor").ondrop = e => {
    e.preventDefault();
    $("team-fields").classList.remove("drag-over");
    if (e.dataTransfer.files.length === 1) importRoster(e.dataTransfer.files[0]);
    else $("editor-error").textContent = "每次请导入一份角色清单。";
  };
}
