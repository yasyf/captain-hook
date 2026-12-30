// capt-hook-widget src-sha256: 58d17ab05a2e93d652ae15597bd70a5863579f446455a9f8aba1a8c3521c466a

// autocomplete.ts
var counter = 0;
function createCombobox(opts) {
  const listId = `ch-widget-listbox-${counter++}`;
  const root = el("div", "ch-widget-combobox");
  const input = el("input", "ch-widget-input");
  input.type = "text";
  input.spellcheck = false;
  input.readOnly = opts.readOnly ?? false;
  input.placeholder = opts.placeholder;
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-label", opts.ariaLabel);
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("aria-controls", listId);
  const toggle = el("button", "ch-widget-combobox-toggle", "\u25BE");
  toggle.type = "button";
  toggle.tabIndex = -1;
  toggle.setAttribute("aria-label", "show scenarios");
  const listbox = el("ul", "ch-widget-listbox");
  listbox.id = listId;
  listbox.setAttribute("role", "listbox");
  listbox.hidden = true;
  let filtered = [];
  let active = -1;
  let open = false;
  const optionId = (i) => `${listId}-opt-${i}`;
  const setOpen = (next) => {
    open = next;
    listbox.hidden = !next;
    input.setAttribute("aria-expanded", String(next));
    if (!next) {
      active = -1;
      input.removeAttribute("aria-activedescendant");
    }
  };
  const highlight = () => {
    for (const [i, li] of Array.from(listbox.children).entries()) {
      const on = i === active;
      li.classList.toggle("ch-widget-option--active", on);
      li.setAttribute("aria-selected", String(on));
    }
    input.setAttribute("aria-activedescendant", active >= 0 ? optionId(active) : "");
    if (active >= 0) listbox.children[active]?.scrollIntoView({ block: "nearest" });
  };
  const paint = (query) => {
    const needle = input.readOnly ? "" : query.trim().toLowerCase();
    filtered = needle ? opts.items.filter((it) => it.label.toLowerCase().includes(needle)) : opts.items.slice();
    listbox.textContent = "";
    filtered.forEach((it, i) => {
      const li = el("li", "ch-widget-option", it.label);
      li.id = optionId(i);
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", "false");
      li.addEventListener("mousedown", (e) => e.preventDefault());
      li.addEventListener("click", () => choose(i));
      listbox.append(li);
    });
    active = -1;
    setOpen(filtered.length > 0);
    highlight();
  };
  const choose = (i) => {
    const item = filtered[i];
    if (!item) return;
    setOpen(false);
    opts.onSelect(item.index);
  };
  const move = (delta) => {
    if (!open) {
      paint(input.value);
      return;
    }
    if (filtered.length === 0) return;
    active = (active + delta + filtered.length) % filtered.length;
    highlight();
  };
  input.addEventListener("input", () => {
    paint(input.value);
    opts.onType?.(input.value);
  });
  input.addEventListener("focus", () => paint(input.value));
  input.addEventListener("keydown", (e) => {
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        move(1);
        break;
      case "ArrowUp":
        e.preventDefault();
        move(-1);
        break;
      case "Enter":
        if (open && active >= 0) {
          e.preventDefault();
          choose(active);
        }
        break;
      case "Escape":
        if (open) {
          e.preventDefault();
          setOpen(false);
        }
        break;
    }
  });
  input.addEventListener("blur", () => setOpen(false));
  toggle.addEventListener("mousedown", (e) => e.preventDefault());
  toggle.addEventListener("click", () => {
    const wasOpen = open;
    input.focus();
    wasOpen ? setOpen(false) : paint("");
  });
  root.append(input, toggle, listbox);
  return { root, input, setValue: (text) => input.value = text };
}

// specs.ts
function relativePath(path, repoRoot) {
  const prefix = repoRoot ? `${repoRoot}/` : "";
  return prefix && path.startsWith(prefix) ? path.slice(prefix.length) : path;
}
function absolutePath(path, repoRoot) {
  return path.startsWith("/") || !repoRoot ? path : `${repoRoot}/${path}`;
}
var HONESTY_MESSAGE = "outside the demo subset \u2014 run `capt-hook test` for the real engine";
var ADVISORY_SEPARATOR = "Additional advisories (not the reason for the deny):";
var LIVE_NOTE = "Simulated in the browser. Each preset is checked against the real engine in CI.";
var CANNED_NOTE = "Recorded from the real engine, not evaluated in your browser.";
var EVENT_FRAMING = {
  Stop: {
    pill: "Stop hook",
    title: "A Stop hook runs when Claude tries to end its turn.",
    caption: "Runs when Claude says it is done, and decides whether it may stop.",
    blockedLead: "Claude can't stop yet.",
    allowedLead: "Claude may stop."
  }
};
var CODE_EDITABLE_NAME = "hooks.py \xB7 editable";
var CODE_EDITABLE_HINT = "try changing the glob or the message";
var SESSION_HEADING = "This session so far:";
var FILE_CHIP_PLACEHOLDER = "add a path, e.g. src/routes/home.tsx";
var COMMAND_CHIP_PLACEHOLDER = "add a command, e.g. uv run pytest";
function unmodelledNote(kind) {
  return `${kind} isn't modelled here; run capt-hook test`;
}
var WORLD_NOTE = "This walks a declared virtual filesystem with a faithful port of the real hook \u2014 run `capt-hook test` for the real engine.";
var WORLD_HONESTY_MESSAGE = "outside the filesystem this demo declares \u2014 run `capt-hook test` for the real engine.";
var GATE_SCHEMA = {
  type: "object",
  properties: { block: { type: "boolean" }, reasoning: { type: "string" } },
  required: ["block", "reasoning"]
};
var LLM_NOTE = "A recorded model verdict \u2014 run it live on-device, nothing leaves your browser.";
var LLM_RECORDED_BADGE = "recording";
var LLM_RUN_LIVE_LABEL = "Run it live on-device";
var LLM_DETECTING = "Checking what this browser can run\u2026";
var LLM_BUILTIN_READY = "This browser has a built-in model ready \u2014 no download needed.";
var LLM_RUN_LABEL = "Run the gate";
var LLM_DOWNLOAD_OFFER = "Running on-device needs a one-time download of {model} ({size}).";
var LLM_DOWNLOAD_LABEL = "Download & run";
var LLM_LOADING = "Starting the model\u2026";
var LLM_DOWNLOADING = "Downloading the model\u2026 {percent}";
var LLM_GENERATING = "Asking the model\u2026";
var LLM_VERDICT_BADGE = "model verdict \u2014 nondeterministic, not part of the parity suite";
var LLM_UNAVAILABLE = "No on-device model lane is available in this browser \u2014 the recorded verdict above is what a real run produced.";
var LLM_SIZE_UNKNOWN = "unknown size";
var LLM_USER_PROMPT = "Evaluate this pending action:\n\nTool: {tool}\nCommand: {command}";

// tokenizer.ts
var ASSIGNMENT = /^[A-Za-z_][A-Za-z0-9_]*=/;
function detectHonesty(raw) {
  let singleQuoted = false;
  let doubleQuoted = false;
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i];
    const n = raw[i + 1];
    const p = raw[i - 1];
    if (singleQuoted) {
      if (c === "'") singleQuoted = false;
      continue;
    }
    if (doubleQuoted) {
      if (c === "\\") {
        i++;
        continue;
      }
      if (c === "`") return true;
      if (c === "$" && (n === "(" || n === "{")) return true;
      if (c === '"') doubleQuoted = false;
      continue;
    }
    if (c === "'") {
      singleQuoted = true;
      continue;
    }
    if (c === '"') {
      doubleQuoted = true;
      continue;
    }
    if (c === "\\") return true;
    if (c === "`") return true;
    if (c === "$" && (n === "(" || n === "{")) return true;
    if (c === "<" && (n === "(" || n === "<")) return true;
    if (c === ">" && n === "(") return true;
    if (c === "(") return true;
    if (c === "{" && (n === " " || n === "	")) return true;
    if (c === "#" && (i === 0 || p === " " || p === "	")) return true;
  }
  return false;
}
function splitSegments(raw) {
  const segments = [];
  let cur = "";
  let quote = null;
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i];
    const n = raw[i + 1];
    if (quote) {
      cur += c;
      if (c === quote) quote = null;
      continue;
    }
    if (c === "'" || c === '"') {
      quote = c;
      cur += c;
      continue;
    }
    if (c === ";" || c === "\n") {
      segments.push(cur);
      cur = "";
      continue;
    }
    if (c === "|" && n === "|") {
      segments.push(cur);
      cur = "";
      i++;
      continue;
    }
    if (c === "|") {
      segments.push(cur);
      cur = "";
      continue;
    }
    if (c === "&" && n === "&") {
      segments.push(cur);
      cur = "";
      i++;
      continue;
    }
    if (c === "&") {
      if (cur.trimEnd().endsWith(">") || n === ">") {
        cur += c;
        continue;
      }
      segments.push(cur);
      cur = "";
      continue;
    }
    cur += c;
  }
  segments.push(cur);
  return segments.map((s) => s.trim()).filter((s) => s.length > 0);
}
function splitWords(segment) {
  const words = [];
  let cur = "";
  let started = false;
  for (let i = 0; i < segment.length; i++) {
    const c = segment[i];
    if (c === "'") {
      started = true;
      i++;
      while (i < segment.length && segment[i] !== "'") cur += segment[i++];
      continue;
    }
    if (c === '"') {
      started = true;
      i++;
      while (i < segment.length && segment[i] !== '"') {
        if (segment[i] === "\\" && i + 1 < segment.length) {
          cur += segment[i + 1];
          i += 2;
        } else {
          cur += segment[i++];
        }
      }
      continue;
    }
    if (c === " " || c === "	") {
      if (started) {
        words.push(cur);
        cur = "";
        started = false;
      }
      continue;
    }
    started = true;
    cur += c;
  }
  if (started) words.push(cur);
  return words;
}
function redirectKind(word) {
  if (/^&?\d*(>>|>|<)$/.test(word)) return "operator";
  if (/^&?\d*(>>|>|<)./.test(word)) return "attached";
  return null;
}
function parseCommand(segment) {
  const words = splitWords(segment);
  const kept = [];
  for (let i = 0; i < words.length; i++) {
    const kind = redirectKind(words[i]);
    if (kind === "operator") {
      i++;
      continue;
    }
    if (kind === "attached") continue;
    kept.push(words[i]);
  }
  let start = 0;
  while (start < kept.length && ASSIGNMENT.test(kept[start])) start++;
  const argv = kept.slice(start);
  if (argv.length === 0) return null;
  return { argv, text: argv.join(" ") };
}
function tokenize(raw) {
  const commands = [];
  for (const segment of splitSegments(raw)) {
    const command = parseCommand(segment);
    if (command) commands.push(command);
  }
  return { raw, commands };
}
function parseRanCommand(raw) {
  if (detectHonesty(raw)) return null;
  const { commands } = tokenize(raw);
  return commands.length === 1 ? commands[0].argv : null;
}

// controls.ts
var COMPOSITE_KINDS = /* @__PURE__ */ new Set(["Not", "Or", "And"]);
function walk(cond, visit) {
  visit(cond);
  switch (cond.kind) {
    case "Not":
      walk(cond.condition, visit);
      return;
    case "Or":
    case "And":
      cond.conditions.forEach((sub) => walk(sub, visit));
      return;
    default:
      return;
  }
}
function deriveControls(hooks, options) {
  let touched = false;
  let ran = false;
  let waiting = false;
  const skills = [];
  const unmodelled = [];
  for (const hook of hooks) {
    for (const cond of [...hook.only_if, ...hook.skip_if]) {
      walk(cond, (c) => {
        if (c.kind === "TouchedFile") touched = true;
        else if (c.kind === "RanCommand") ran = true;
        else if (c.kind === "Waiting") waiting = waiting || !c.implicit;
        else if (c.kind === "UsedSkill") c.names.forEach((n) => skills.includes(n) || skills.push(n));
        else if (!COMPOSITE_KINDS.has(c.kind) && !unmodelled.includes(c.kind)) unmodelled.push(c.kind);
      });
    }
  }
  if (options.lite) {
    return [
      ...touched ? [{ kind: "touchedFiles", addable: false }] : [],
      ...skills.map((name) => ({ kind: "usedSkill", name }))
    ];
  }
  return [
    ...touched ? [{ kind: "touchedFiles", addable: true }] : [],
    ...ran ? [{ kind: "ranCommands" }] : [],
    ...skills.map((name) => ({ kind: "usedSkill", name })),
    ...waiting ? [{ kind: "waiting" }] : [],
    ...options.commandMode ? [] : unmodelled.map((name) => ({ kind: "unmodelled", name }))
  ];
}
function chipControl(options, onChange) {
  const row = el("div", "ch-widget-control ch-widget-control--files");
  row.append(el("span", "ch-widget-control-label", options.label));
  const chips = el("div", "ch-widget-filechips");
  const add = el("input", "ch-widget-filechip-add");
  const honesty2 = el("span", "ch-widget-chip-honesty", HONESTY_MESSAGE);
  honesty2.hidden = true;
  const render = () => {
    chips.textContent = "";
    options.read().forEach((value, index) => {
      const chip = el("span", "ch-widget-filechip");
      chip.title = options.title(value);
      chip.append(el("span", "ch-widget-filechip-name", options.display(value)));
      const remove = el("button", "ch-widget-filechip-remove", "\xD7");
      remove.type = "button";
      remove.setAttribute("aria-label", `remove ${options.display(value)}`);
      remove.addEventListener("click", () => {
        options.write(options.read().filter((_, i) => i !== index));
        render();
        onChange();
      });
      chip.append(remove);
      chips.append(chip);
    });
    if (options.addable) chips.append(add);
    chips.append(honesty2);
  };
  add.type = "text";
  add.placeholder = options.placeholder;
  add.spellcheck = false;
  add.setAttribute("aria-label", options.placeholder);
  add.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const text = add.value.trim();
    if (!text) return;
    const value = options.parse(text);
    honesty2.hidden = value !== null;
    if (value === null) return;
    options.write([...options.read(), value]);
    add.value = "";
    render();
    onChange();
    add.focus();
  });
  render();
  row.append(chips);
  return row;
}
function fileChips(session, addable, onChange) {
  return chipControl(
    {
      label: "touched files",
      placeholder: FILE_CHIP_PLACEHOLDER,
      addable,
      read: () => session.touchedFiles ?? [],
      write: (values) => session.touchedFiles = values,
      display: (path) => relativePath(path, session.repoRoot),
      title: (path) => path,
      parse: (text) => absolutePath(text, session.repoRoot)
    },
    onChange
  );
}
function commandChips(session, onChange) {
  return chipControl(
    {
      label: "ran commands",
      placeholder: COMMAND_CHIP_PLACEHOLDER,
      addable: true,
      read: () => session.ranCommands ?? [],
      write: (values) => session.ranCommands = values,
      display: (argv) => argv.join(" "),
      title: (argv) => argv.join(" "),
      parse: parseRanCommand
    },
    onChange
  );
}
function skillCheckbox(name, session, onChange) {
  const label = el("label", "ch-widget-control ch-widget-control--check");
  const box = el("input");
  box.type = "checkbox";
  box.checked = (session.usedSkills ?? []).includes(name);
  box.addEventListener("change", () => {
    const skills = new Set(session.usedSkills ?? []);
    box.checked ? skills.add(name) : skills.delete(name);
    session.usedSkills = [...skills];
    onChange();
  });
  label.append(box, el("span", void 0, "used the "), el("code", void 0, name), el("span", void 0, " skill"));
  return label;
}
function waitingToggle(session, onChange) {
  const label = el("label", "ch-widget-control ch-widget-control--check");
  const box = el("input");
  box.type = "checkbox";
  box.checked = session.waiting ?? false;
  box.addEventListener("change", () => {
    session.waiting = box.checked;
    onChange();
  });
  label.append(box, el("span", void 0, "waiting on the user"));
  return label;
}
function renderControls(controls, session, onChange) {
  if (controls.length === 0) return null;
  const panel = el("div", "ch-widget-controls");
  panel.append(el("p", "ch-widget-controls-heading", SESSION_HEADING));
  for (const control of controls) {
    switch (control.kind) {
      case "touchedFiles":
        panel.append(fileChips(session, control.addable, onChange));
        break;
      case "ranCommands":
        panel.append(commandChips(session, onChange));
        break;
      case "usedSkill":
        panel.append(skillCheckbox(control.name, session, onChange));
        break;
      case "waiting":
        panel.append(waitingToggle(session, onChange));
        break;
      case "unmodelled":
        panel.append(el("p", "ch-widget-unmodelled", unmodelledNote(control.name)));
        break;
    }
  }
  return panel;
}

// rm_world.ts
var GLOB_LIMIT = 10;
var LEADING_WRAPPERS = /* @__PURE__ */ new Set(["command", "doas", "env", "exec", "nice", "nohup", "sudo", "timeout", "xargs"]);
var SHELLS = /* @__PURE__ */ new Set(["sh", "bash", "dash", "zsh", "ksh", "ash", "fish", "csh", "tcsh"]);
var ASSIGNMENT2 = /^[A-Za-z_][A-Za-z0-9_]*=/;
var SAFE_WORD = /^[^\s'"\\$`;&|<>(){}#]+$/;
var TEMP_ROOTS = ["/tmp", "/private/tmp", "/var/folders", "/dev/shm"];
var SCRATCH_DIR_NAMES = /* @__PURE__ */ new Set(["tmp", "temp", "scratch", "scratchpad", "scratchpads"]);
var COMMAND_SUB_BLOCK = "A command substitution supplies the `rm` targets, so no git/jj repository check can verify them. Expand it to explicit paths first.";
var globOverLimitBlock = (token) => `The glob '${token}' matches more than ${GLOB_LIMIT} files. Run \`ls ${token}\`, then narrow the pattern or run \`rm -r <dir>\` on a named directory.`;
var repoRootBlock = (token) => `'${token}' is a git/jj repository root, and deleting it destroys the repo and its history. Delete a path inside it, or ask the user to run the \`rm\` themselves.`;
var fsRootBlock = (token) => `'${token}' is the filesystem root, and deleting it destroys the system. Ask the user to run the \`rm\` themselves.`;
var containsRepoBlock = (token) => `'${token}' contains git/jj repositories, and deleting it destroys them with their history. Delete a narrower path instead.`;
var THROWAWAY_TIP = "put new throwaway files under `/tmp`, where `rm` is allowed.";
var SHLEX_SAFE = /^[A-Za-z0-9_@%+=:,./-]+$/;
function shlexQuote(value) {
  return value && SHLEX_SAFE.test(value) ? value : `'${value.replace(/'/g, `'"'"'`)}'`;
}
function shellQuote(value) {
  return `'${value.replace(/'/g, `'"'"'`)}'`;
}
function adviceOperand(target, vfs) {
  if (target.isGlob || !target.value) return null;
  if (resolveTarget(target.value, vfs.cwd) === "/") return null;
  const path = target.value.startsWith("/") || target.value.startsWith("./") ? target.value : `./${target.value}`;
  return shellQuote(path);
}
function unrecoverableBlock(world, targets, vfs) {
  const tool = world.trash !== null ? shlexQuote(world.trash) : world.gio !== null ? `${shlexQuote(world.gio)} trash` : null;
  if (tool === null) {
    return `\`rm\` cannot be undone outside a git/jj repository, and no trash utility is available on this host. Leave it in place or ask the user to run the \`rm\` themselves; ${THROWAWAY_TIP}`;
  }
  const operands = targets.map((t) => adviceOperand(t, vfs));
  if (operands.length > 0 && operands.every((op) => op !== null)) {
    return `\`rm\` cannot be undone outside a git/jj repository. Run \`${tool} ${operands.join(" ")}\` instead, and ${THROWAWAY_TIP}`;
  }
  return `\`rm\` cannot be undone outside a git/jj repository. Run \`${tool} '<path>'\` with a quoted absolute or \`./\`-prefixed path instead, and ${THROWAWAY_TIP}`;
}
var RECOVERABLE_NOTE = "Rewrote `rm` to `trash` because the target is outside any git/jj repository. Restore it from the Trash in Finder.";
function norm(p) {
  const abs = p.startsWith("/");
  const out = [];
  for (const part of p.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (out.length > 0 && out[out.length - 1] !== "..") out.pop();
      else if (!abs) out.push("..");
    } else out.push(part);
  }
  const joined = (abs ? "/" : "") + out.join("/");
  return joined === "" ? abs ? "/" : "." : joined;
}
function join(cwd, p) {
  return norm(p.startsWith("/") ? p : `${cwd}/${p}`);
}
function dirname(p) {
  const i = p.lastIndexOf("/");
  return i <= 0 ? "/" : p.slice(0, i);
}
function hasMagic(s) {
  return /[*?[]/.test(s);
}
function isScratch(resolved) {
  if (TEMP_ROOTS.some((root) => resolved === root || resolved.startsWith(`${root}/`))) return true;
  return resolved.split("/").filter((s) => s.length > 0).slice(0, -1).some((seg) => SCRATCH_DIR_NAMES.has(seg));
}
var Vfs = class {
  files = /* @__PURE__ */ new Set();
  dirs = /* @__PURE__ */ new Set();
  repos = /* @__PURE__ */ new Set();
  cwd;
  constructor(world) {
    this.cwd = norm(world.cwd);
    this.dirs.add(this.cwd);
    this.addAncestors(this.cwd);
    for (const f of world.files) {
      if (f.endsWith("/")) this.addDir(join(this.cwd, f));
      else this.addFile(join(this.cwd, f));
    }
    for (const r of world.repos) {
      const p = join(this.cwd, r);
      this.repos.add(p);
      this.addDir(p);
    }
  }
  addAncestors(p) {
    let d = dirname(p);
    while (!this.dirs.has(d)) {
      this.dirs.add(d);
      if (d === "/") break;
      d = dirname(d);
    }
  }
  addDir(p) {
    this.dirs.add(p);
    this.addAncestors(p);
  }
  addFile(p) {
    this.files.add(p);
    this.addAncestors(p);
  }
  isDir(p) {
    return this.dirs.has(p);
  }
  isRepoRoot(p) {
    return this.repos.has(p);
  }
  inRepo(p) {
    return [...this.repos].some((r) => p === r || p.startsWith(`${r}/`));
  }
  containsRepo(p) {
    return [...this.repos].some((r) => r.startsWith(`${p}/`));
  }
  childNames(dir) {
    const prefix = dir === "/" ? "/" : `${dir}/`;
    const names = /* @__PURE__ */ new Set();
    for (const p of [...this.files, ...this.dirs]) {
      if (p !== dir && p.startsWith(prefix)) {
        const name = p.slice(prefix.length).split("/")[0];
        if (name) names.add(name);
      }
    }
    return [...names];
  }
};
function inNamespace(cwd, p) {
  return p === cwd || p.startsWith(`${cwd}/`);
}
function segToRegex(seg) {
  let out = "";
  for (let i = 0; i < seg.length; i++) {
    const c = seg[i];
    if (c === "*") out += "[^/]*";
    else if (c === "?") out += "[^/]";
    else if (c === "[") {
      let j = i + 1;
      if (seg[j] === "!") j++;
      if (seg[j] === "]") j++;
      while (j < seg.length && seg[j] !== "]") j++;
      if (j >= seg.length) out += "\\[";
      else {
        let inner = seg.slice(i + 1, j);
        if (inner[0] === "!") inner = `^${inner.slice(1)}`;
        out += `[${inner}]`;
        i = j;
      }
    } else out += c.replace(/[.\\+^$(){}|]/g, "\\$&");
  }
  return new RegExp(`^${out}$`);
}
function globExpand(vfs, token, cwd) {
  let frontier = [{ abs: cwd, rel: "" }];
  for (const seg of token.split("/")) {
    const next = [];
    for (const node of frontier) {
      if (!hasMagic(seg)) {
        const child = join(node.abs, seg);
        if (vfs.isDir(child) || vfs.childNames(node.abs).includes(seg)) {
          next.push({ abs: child, rel: node.rel ? `${node.rel}/${seg}` : seg });
        }
      } else {
        const re = segToRegex(seg);
        for (const name of vfs.childNames(node.abs)) {
          if (!name.startsWith(".") && re.test(name)) {
            next.push({ abs: join(node.abs, name), rel: node.rel ? `${node.rel}/${name}` : name });
          }
        }
      }
    }
    frontier = next;
  }
  return frontier.map((n) => n.rel).slice(0, GLOB_LIMIT + 1);
}
function dequote(raw) {
  let out = "";
  let quote = null;
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i];
    if (quote === "'") {
      if (c === "'") quote = null;
      else out += c;
      continue;
    }
    if (quote === '"') {
      if (c === '"') quote = null;
      else if (c === "\\" && i + 1 < raw.length && '"\\$`'.includes(raw[i + 1])) out += raw[++i];
      else out += c;
      continue;
    }
    if (c === "'" || c === '"') quote = c;
    else if (c === "\\" && i + 1 < raw.length) out += raw[++i];
    else out += c;
  }
  return out;
}
function emitToken(token, plainWords) {
  if (!SAFE_WORD.test(token)) return null;
  if ((hasMagic(token) || token.startsWith("~")) && !plainWords) return null;
  return token.startsWith("-") ? `./${token}` : token;
}
function classifyTarget(raw, afterTerminator) {
  if (raw.includes("$(") || raw.includes("`")) return { kind: "substitution" };
  if (raw.includes("${") || raw.includes("\\")) return { kind: "honesty" };
  const value = dequote(raw);
  const plain = !raw.includes("'") && !raw.includes('"');
  if (!afterTerminator && value.startsWith("-")) return { kind: "flag" };
  if (value.startsWith("~") || value.includes("**") || value.includes("{")) return { kind: "honesty" };
  const isGlob = hasMagic(value);
  if (isGlob && !plain) return { kind: "honesty" };
  return { kind: "target", target: { raw, value, isGlob, emittable: emitToken(value, plain) !== null } };
}
function resolveTarget(value, cwd) {
  return join(cwd, value);
}
function checkResolved(vfs, resolved, token, rewritable) {
  if (isScratch(resolved)) return { kind: "allow" };
  if (resolved !== "/" && !inNamespace(vfs.cwd, resolved)) return { kind: "honesty" };
  if (vfs.isRepoRoot(resolved)) return { kind: "block", message: repoRootBlock(token) };
  if (vfs.inRepo(resolved)) return { kind: "allow" };
  if (rewritable) {
    if (resolved === "/") return { kind: "block", message: fsRootBlock(token) };
    if (vfs.isDir(resolved) && vfs.containsRepo(resolved)) return { kind: "block", message: containsRepoBlock(token) };
  }
  return { kind: "recoverable", token };
}
function checkTarget(vfs, target, rewritable) {
  if (!target.isGlob) return checkResolved(vfs, resolveTarget(target.value, vfs.cwd), target.value, rewritable);
  const matches = globExpand(vfs, target.value, vfs.cwd);
  if (matches.length > GLOB_LIMIT) return { kind: "block", message: globOverLimitBlock(target.value) };
  let recovery = null;
  for (const match of matches) {
    const result = checkResolved(vfs, resolveTarget(match, vfs.cwd), match, rewritable);
    if (result.kind === "block" || result.kind === "honesty") return result;
    if (result.kind === "recoverable") {
      if (recovery !== null) return { kind: "honesty" };
      recovery = result;
    }
  }
  return recovery ?? { kind: "allow" };
}
function splitSegments2(raw) {
  const out = [];
  let startIdx = 0;
  let quote = null;
  const push = (from, to) => {
    let s = from;
    let e = to;
    while (s < e && /\s/.test(raw[s])) s++;
    while (e > s && /\s/.test(raw[e - 1])) e--;
    if (e > s) out.push({ text: raw.slice(s, e), start: s, end: e });
  };
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i];
    const n = raw[i + 1];
    if (quote) {
      if (c === quote) quote = null;
      continue;
    }
    if (c === "'" || c === '"') quote = c;
    else if (c === ";" || c === "\n") {
      push(startIdx, i);
      startIdx = i + 1;
    } else if (c === "|" && n === "|" || c === "&" && n === "&") {
      push(startIdx, i);
      startIdx = ++i + 1;
    } else if (c === "|") {
      push(startIdx, i);
      startIdx = i + 1;
    } else if (c === "&" && !raw.slice(startIdx, i).trimEnd().endsWith(">") && n !== ">") {
      push(startIdx, i);
      startIdx = i + 1;
    }
  }
  push(startIdx, raw.length);
  return out;
}
function splitWords2(segment) {
  const words = [];
  let cur = "";
  let started = false;
  let quote = null;
  for (let i = 0; i < segment.length; i++) {
    const c = segment[i];
    if (quote) {
      cur += c;
      if (c === quote) quote = null;
      continue;
    }
    if (c === "'" || c === '"') {
      quote = c;
      cur += c;
      started = true;
    } else if (c === " " || c === "	") {
      if (started) {
        words.push(cur);
        cur = "";
        started = false;
      }
    } else if (c === "\\" && i + 1 < segment.length) {
      cur += c + segment[++i];
      started = true;
    } else {
      cur += c;
      started = true;
    }
  }
  if (started) words.push(cur);
  return words;
}
function headBasename(raw) {
  const stripped = raw.length >= 2 && raw[0] === raw[raw.length - 1] && (raw[0] === "'" || raw[0] === '"') ? raw.slice(1, -1) : raw;
  const unescaped = stripped.replace(/\\(.)/g, "$1");
  return (unescaped.split("/").pop() ?? unescaped).toLowerCase();
}
function classifyRm(words) {
  let i = 0;
  let wrapped = false;
  while (i < words.length && (ASSIGNMENT2.test(words[i]) || LEADING_WRAPPERS.has(headBasename(words[i])))) {
    if (!ASSIGNMENT2.test(words[i])) wrapped = true;
    i++;
  }
  if (i >= words.length) return { kind: "none" };
  const head = headBasename(words[i]);
  const rest = words.slice(i + 1);
  if (head === "time") return classifyRm(rest).kind === "none" ? { kind: "none" } : { kind: "honesty" };
  if (head === "eval" || SHELLS.has(head) && rest.includes("-c")) return { kind: "honesty" };
  if (head === "rm") return { kind: "rm", args: rest };
  if (wrapped && rest.some((w) => headBasename(w) === "rm")) return { kind: "honesty" };
  return { kind: "none" };
}
function skipSubst(s, open) {
  const opener = s[open];
  const closer = opener === "(" ? ")" : "}";
  let depth = 0;
  let quote = null;
  for (let i = open; i < s.length; i++) {
    const c = s[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === "'" || c === '"') quote = c;
    else if (c === "\\") i++;
    else if (c === opener) depth++;
    else if (c === closer && --depth === 0) return i;
  }
  return s.length;
}
function hasGrouping(command) {
  let quote = null;
  for (let i = 0; i < command.length; i++) {
    const c = command[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === "'" || c === '"') quote = c;
    else if (c === "\\") i++;
    else if (c === "`") i = (i = command.indexOf("`", i + 1)) < 0 ? command.length : i;
    else if (c === "$" && (command[i + 1] === "(" || command[i + 1] === "{")) i = skipSubst(command, i + 1);
    else if (c === "(" || c === ")" || c === "{" || c === "}") return true;
  }
  return false;
}
function hasRedirectOperator(word) {
  let quote = null;
  for (let i = 0; i < word.length; i++) {
    const c = word[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === "'" || c === '"') quote = c;
    else if (c === "\\") i++;
    else if (c === "<" || c === ">") return true;
  }
  return false;
}
function honesty() {
  return { action: "subset-exceeded", message: WORLD_HONESTY_MESSAGE, rewritten: null };
}
function block(message) {
  return { action: "block", message, rewritten: null };
}
function applyReplacements(command, edits) {
  let out = command;
  for (const edit of [...edits].sort((a, b) => b.start - a.start)) {
    out = out.slice(0, edit.start) + edit.text + out.slice(edit.end);
  }
  return out;
}
function evaluateRmWorld(world, command) {
  const vfs = new Vfs(world);
  if (hasGrouping(command)) return honesty();
  const rmCalls = [];
  for (const segment of splitSegments2(command)) {
    const parsed = classifyRm(splitWords2(segment.text));
    if (parsed.kind === "honesty") return honesty();
    if (parsed.kind === "rm") rmCalls.push({ segment, args: parsed.args });
  }
  if (rmCalls.length === 0) return { action: "pass", message: null, rewritten: null };
  const rewritable = world.trash !== null;
  const edits = [];
  const notes = [];
  let result = null;
  for (const call of rmCalls) {
    if (call.args.some(hasRedirectOperator)) return honesty();
    const targets = [];
    let substitution = false;
    let honest = false;
    let terminated = false;
    for (const raw of call.args) {
      if (!terminated && dequote(raw) === "--") {
        terminated = true;
        continue;
      }
      const cls = classifyTarget(raw, terminated);
      if (cls.kind === "substitution") substitution = true;
      else if (cls.kind === "honesty") honest = true;
      else if (cls.kind === "target") targets.push(cls.target);
    }
    if (substitution) return block(COMMAND_SUB_BLOCK);
    if (honest) return honesty();
    let recovery = null;
    for (const target of targets) {
      const check = checkTarget(vfs, target, rewritable);
      if (check.kind === "honesty") return honesty();
      if (check.kind === "block") return block(check.message);
      if (check.kind === "recoverable" && recovery === null) recovery = check.token;
    }
    if (recovery === null) continue;
    if (rewritable && targets.every((t) => t.emittable)) {
      const args = targets.map((t) => t.raw.startsWith("-") ? `./${t.raw}` : t.raw);
      edits.push({ ...call.segment, text: [world.trash, ...args].join(" ") });
      notes.push(RECOVERABLE_NOTE);
      result = {
        action: "rewrite",
        message: [...new Set(notes)].join("\n") || null,
        rewritten: applyReplacements(command, edits)
      };
      continue;
    }
    return block(unrecoverableBlock(world, targets, vfs));
  }
  return result ?? { action: "pass", message: null, rewritten: null };
}

// dom.ts
var RECOMPILE_DEBOUNCE_MS = 300;
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}
function sessionSummary(session) {
  const files = (session?.touchedFiles ?? []).map((f) => f.split("/").pop() || f);
  const skills = session?.usedSkills ?? [];
  return `${files.length ? `edited ${files.join(", ")}` : "no edits"} \xB7 ${skills.length ? skills.join(", ") : "no skills"}`;
}
function caseLabel(input) {
  if (input.label != null) return input.label;
  if (input.command != null) return input.command;
  if (input.file != null) return `${input.tool ?? "Edit"} ${input.file}`;
  return sessionSummary(input.session);
}
function selectChips(cases) {
  const featured = cases.filter((c) => c.featured);
  return featured.length > 0 ? featured : cases.slice(0, 4);
}
function header(event, note) {
  const bar = el("header", "ch-widget-header");
  const framing = EVENT_FRAMING[event];
  const pill = el("span", "ch-widget-event", framing ? framing.pill : event);
  if (framing) pill.title = framing.title;
  bar.append(pill);
  if (framing) bar.append(el("span", "ch-widget-caption", framing.caption));
  if (note) bar.append(el("span", "ch-widget-mode-note", note));
  return bar;
}
function reasonClause(reason) {
  if (reason.skipIfMatched !== null) return `skip_if matched: ${reason.skipIfMatched}.`;
  if (reason.onlyIfUnmatched !== null) return `only_if did not match: ${reason.onlyIfUnmatched}.`;
  return [
    ...reason.onlyIfMatched.length > 0 ? [`only_if matched: ${reason.onlyIfMatched.join(", ")}.`] : [],
    ...reason.skipIfDeclared ? ["Nothing in skip_if applied."] : []
  ].join(" ");
}
function reasonLines(verdict, framing) {
  const reasons = verdict.reasons ?? [];
  const lead = verdict.action === "block" ? framing.blockedLead : framing.allowedLead;
  if (reasons.length === 0) return [];
  if (reasons.length === 1) return [[lead, reasonClause(reasons[0])].filter(Boolean).join(" ")];
  return [lead, ...reasons.map((r) => [r.outcome, reasonClause(r)].filter(Boolean).join(": "))];
}
function renderVerdict(panel, verdict, framing) {
  panel.textContent = "";
  panel.className = `ch-widget-verdict ch-widget-verdict--${verdict.action}`;
  panel.appendChild(el("span", "ch-widget-badge", verdict.action));
  if (framing) for (const line of reasonLines(verdict, framing)) panel.appendChild(el("p", "ch-widget-reason", line));
  if (verdict.message) panel.appendChild(el("p", "ch-widget-message", verdict.message));
  if (verdict.rewritten) panel.appendChild(el("code", "ch-widget-rewrite", verdict.rewritten));
}
function renderCompileError(panel, message) {
  panel.textContent = "";
  panel.className = "ch-widget-verdict ch-widget-verdict--compile-error";
  panel.append(el("span", "ch-widget-badge", "compile error"), el("p", "ch-widget-message", message));
}
function chipRow(cases, onPick) {
  const row = el("div", "ch-widget-chips");
  for (const c of selectChips(cases.map((cc, index) => ({ ...cc, index })))) {
    const chip = el("button", "ch-widget-chip", caseLabel(c));
    chip.type = "button";
    chip.addEventListener("click", () => onPick(c.index));
    row.append(chip);
  }
  return row;
}
function importModule(relative) {
  return import(new URL(relative, document.baseURI).href);
}
var LiveWidget = class {
  constructor(stage, data, event, evaluate2, editorJs, compilerJs, lite) {
    this.stage = stage;
    this.data = data;
    this.event = event;
    this.evaluate = evaluate2;
    this.editorJs = editorJs;
    this.compilerJs = compilerJs;
    this.lite = lite;
    this.hooks = data.hooks;
    this.commandMode = data.cases.some((c) => c.command != null);
  }
  hooks;
  session = {};
  current = {};
  compileError = null;
  editor = null;
  editorLoad = null;
  compiler = null;
  recompileTimer;
  combobox = null;
  panel = el("div", "ch-widget-verdict");
  controlsHost = el("div", "ch-widget-controls-host");
  commandMode;
  mount() {
    this.stage.append(header(this.event));
    if (this.data.source != null) {
      this.stage.append(this.lite ? readOnlyCode(this.data.source, "hooks.py") : this.codePanel(this.data.source));
    }
    if (!this.lite) {
      this.combobox = createCombobox({
        items: this.data.cases.map((c, index) => ({ label: caseLabel(c), index })),
        placeholder: this.commandMode ? "type a command\u2026" : "pick a scenario\u2026",
        ariaLabel: this.commandMode ? "command to evaluate" : "scenario to evaluate",
        readOnly: !this.commandMode,
        onSelect: (index) => this.applyCase(index),
        onType: this.commandMode ? (text) => this.applyCommand(text) : void 0
      });
      this.stage.append(this.combobox.root);
    }
    this.stage.append(
      chipRow(this.data.cases, (index) => this.applyCase(index)),
      this.controlsHost,
      this.panel,
      el("p", "ch-widget-note", LIVE_NOTE)
    );
    this.renderControlsPanel();
    if (this.data.cases.length > 0) this.applyCase(0);
  }
  codePanel(source) {
    const wrap = el("div", "ch-widget-code");
    const reset = el("button", "ch-widget-reset", "Reset");
    reset.type = "button";
    reset.disabled = true;
    reset.addEventListener("click", () => {
      this.editor?.setDoc(source);
      void this.recompile(source);
      reset.disabled = true;
    });
    const bar = el("div", "ch-widget-code-bar");
    bar.append(
      el("span", "ch-widget-code-name", CODE_EDITABLE_NAME),
      el("span", "ch-widget-code-hint", CODE_EDITABLE_HINT),
      reset
    );
    const body = el("div", "ch-widget-code-body");
    const pre = el("pre", "ch-widget-code-pre", source);
    body.append(pre);
    wrap.append(bar, body);
    const upgrade = () => void this.upgradeEditor(body, pre, source, reset);
    body.addEventListener("pointerenter", upgrade, { once: true });
    body.addEventListener("focusin", upgrade, { once: true });
    new IntersectionObserver((entries, obs) => {
      if (entries.some((e) => e.isIntersecting)) {
        this.editorLoad ??= importModule(this.editorJs);
        obs.disconnect();
      }
    }).observe(wrap);
    return wrap;
  }
  async upgradeEditor(body, pre, source, reset) {
    if (this.editor) return;
    body.style.minHeight = `${pre.offsetHeight}px`;
    this.editorLoad ??= importModule(this.editorJs);
    const mod = await this.editorLoad;
    if (this.editor) return;
    pre.remove();
    this.editor = mod.createEditor({
      parent: body,
      doc: source,
      onChange: (doc) => {
        reset.disabled = doc === source;
        this.scheduleRecompile(doc);
      }
    });
  }
  scheduleRecompile(source) {
    clearTimeout(this.recompileTimer);
    this.recompileTimer = setTimeout(() => void this.recompile(source), RECOMPILE_DEBOUNCE_MS);
  }
  async recompile(source) {
    this.compiler ??= importModule(this.compilerJs);
    const result = (await this.compiler).compileSource(source);
    if ("error" in result) {
      this.compileError = result.error;
      this.editor?.setDiagnostics(
        result.from != null && result.to != null ? [{ from: result.from, to: result.to, message: result.error }] : []
      );
      renderCompileError(this.panel, result.error);
      return;
    }
    this.compileError = null;
    this.hooks = result.hooks;
    this.editor?.setDiagnostics([]);
    this.renderControlsPanel();
    this.evaluateNow();
  }
  applyCase(index) {
    const c = this.data.cases[index];
    if (!c) return;
    const { label: _label, featured: _featured, session, ...input } = c;
    this.current = input;
    this.session = structuredClone(session ?? {});
    this.combobox?.setValue(this.commandMode ? c.command ?? "" : caseLabel(c));
    this.renderControlsPanel();
    this.evaluateNow();
  }
  applyCommand(text) {
    this.current = { tool: "Bash", command: text };
    this.evaluateNow();
  }
  renderControlsPanel() {
    this.controlsHost.textContent = "";
    const controls = deriveControls(this.hooks, { commandMode: this.commandMode, lite: this.lite });
    const panel = renderControls(controls, this.session, () => this.evaluateNow());
    if (panel) this.controlsHost.append(panel);
  }
  evaluateNow() {
    if (this.compileError != null) {
      renderCompileError(this.panel, this.compileError);
      return;
    }
    const input = { ...this.current, event: this.event, session: this.session };
    renderVerdict(this.panel, this.evaluate(this.hooks, input), EVENT_FRAMING[this.event]);
  }
};
function renderCanned(stage, data, event) {
  const recordings = data.recordings;
  const cases = recordings.map((r) => r.input);
  const panel = el("div", "ch-widget-verdict");
  const show = (index) => {
    combobox.setValue(caseLabel(cases[index]));
    renderVerdict(panel, recordings[index].verdict);
  };
  const combobox = createCombobox({
    items: cases.map((c, index) => ({ label: caseLabel(c), index })),
    placeholder: "pick a recorded run\u2026",
    ariaLabel: "recorded run to show",
    onSelect: show
  });
  stage.append(header(event, CANNED_NOTE), combobox.root, chipRow(cases, show), panel);
  if (recordings.length > 0) show(0);
}
function readOnlyCode(source, name) {
  const wrap = el("div", "ch-widget-code ch-widget-code--readonly");
  const bar = el("div", "ch-widget-code-bar");
  bar.append(el("span", "ch-widget-code-name", name));
  const body = el("div", "ch-widget-code-body");
  body.append(el("pre", "ch-widget-code-pre", source));
  wrap.append(bar, body);
  return wrap;
}
var WorldWidget = class {
  constructor(stage, data, event, world) {
    this.stage = stage;
    this.data = data;
    this.event = event;
    this.world = structuredClone(world);
    this.declaredTrash = world.trash ?? "/usr/bin/trash";
  }
  world;
  declaredTrash;
  current = "";
  panel = el("div", "ch-widget-verdict");
  mount() {
    this.stage.append(header(this.event, WORLD_NOTE));
    if (this.data.source != null) this.stage.append(readOnlyCode(this.data.source, "deletions.py"));
    const combobox = createCombobox({
      items: this.data.cases.map((c, index) => ({ label: caseLabel(c), index })),
      placeholder: "type an rm command\u2026",
      ariaLabel: "command to evaluate",
      onSelect: (index) => this.applyCase(index, combobox.setValue),
      onType: (text) => this.applyCommand(text)
    });
    this.stage.append(
      combobox.root,
      chipRow(this.data.cases, (index) => this.applyCase(index, combobox.setValue)),
      this.trashToggle(),
      this.panel
    );
    if (this.data.cases.length > 0) this.applyCase(0, combobox.setValue);
  }
  applyCase(index, setValue) {
    const c = this.data.cases[index];
    if (!c) return;
    this.current = c.command ?? "";
    setValue(this.current);
    this.evaluateNow();
  }
  applyCommand(text) {
    this.current = text;
    this.evaluateNow();
  }
  trashToggle() {
    const panel = el("div", "ch-widget-controls");
    const label = el("label", "ch-widget-control ch-widget-control--check");
    const box = el("input");
    box.type = "checkbox";
    box.checked = this.world.trash !== null;
    box.addEventListener("change", () => {
      this.world.trash = box.checked ? this.declaredTrash : null;
      this.evaluateNow();
    });
    label.append(box, el("span", void 0, "trash available "), el("code", void 0, this.declaredTrash));
    panel.append(label);
    return panel;
  }
  evaluateNow() {
    renderVerdict(this.panel, evaluateRmWorld(this.world, this.current));
  }
};
function fill(template, values) {
  return template.replace(/\{(\w+)\}/g, (_, key) => values[key] ?? `{${key}}`);
}
function formatSize(bytes) {
  return bytes ? `${Math.round(bytes / 1e6)} MB` : LLM_SIZE_UNKNOWN;
}
var LlmWidget = class {
  constructor(stage, data, event, llmJs, wllamaWasm) {
    this.stage = stage;
    this.data = data;
    this.event = event;
    this.llmJs = llmJs;
    this.wllamaWasm = wllamaWasm;
  }
  adapter = null;
  session = null;
  load = null;
  panel = el("div", "ch-widget-verdict");
  action = el("div", "ch-widget-llm-action");
  mount() {
    this.stage.append(header(this.event, LLM_NOTE));
    if (this.data.source != null) this.stage.append(readOnlyCode(this.data.source, "hooks.py"));
    this.stage.append(this.panel, this.action);
    this.renderRecorded();
    this.button(LLM_RUN_LIVE_LABEL, () => void this.detect());
    window.addEventListener("pagehide", () => void this.session?.destroy(), { once: true });
  }
  button(label, onClick) {
    this.action.textContent = "";
    const btn = el("button", "ch-widget-chip", label);
    btn.type = "button";
    btn.addEventListener("click", onClick, { once: true });
    this.action.append(btn);
  }
  status(text) {
    this.action.textContent = "";
    this.panel.className = "ch-widget-verdict";
    this.panel.textContent = "";
    this.panel.append(el("p", "ch-widget-message", text));
  }
  renderRecorded() {
    const verdict = this.data.recordings[0]?.verdict;
    if (!verdict) return;
    renderVerdict(this.panel, verdict);
    this.panel.prepend(el("p", "ch-widget-badge-recorded", LLM_RECORDED_BADGE));
  }
  caption(text, verdict) {
    renderVerdict(this.panel, verdict);
    this.panel.prepend(el("p", "ch-widget-badge-recorded", text));
  }
  module() {
    return this.load ??= importModule(this.llmJs);
  }
  ensureAdapter(mod) {
    return this.adapter ??= mod.initLlm({
      system: this.data.rubric ?? "",
      schema: GATE_SCHEMA,
      assets: { wllama: { default: new URL(this.wllamaWasm, document.baseURI).href } },
      onProgress: (p) => this.onProgress(p)
    });
  }
  onProgress(p) {
    const frac = p.total ? p.loaded / p.total : p.loaded;
    const percent = `${Math.min(100, Math.max(0, Math.round(frac * 100)))}%`;
    this.status(fill(LLM_DOWNLOADING, { percent }));
  }
  async detect() {
    this.status(LLM_DETECTING);
    try {
      const detection = await this.ensureAdapter(await this.module()).detect();
      if (detection.availability === "ready") {
        this.status(LLM_BUILTIN_READY);
        this.button(LLM_RUN_LABEL, () => void this.run());
      } else {
        this.status(fill(LLM_DOWNLOAD_OFFER, { model: detection.model, size: formatSize(detection.downloadBytes) }));
        this.button(LLM_DOWNLOAD_LABEL, () => void this.run());
      }
    } catch {
      this.status(LLM_UNAVAILABLE);
    }
  }
  async run() {
    this.status(LLM_LOADING);
    try {
      this.session = await this.ensureAdapter(await this.module()).start();
      this.status(LLM_GENERATING);
      const input = this.data.recordings[0]?.input ?? {};
      const result = await this.session.prompt(
        fill(LLM_USER_PROMPT, { tool: input.tool ?? "", command: input.command ?? "" })
      );
      this.caption(LLM_VERDICT_BADGE, {
        action: result.block ? "block" : "pass",
        message: result.reasoning ?? null,
        rewritten: null
      });
    } catch {
      this.status(LLM_UNAVAILABLE);
    }
  }
};
function mountAll(evaluate2) {
  for (const root of Array.from(document.querySelectorAll(".ch-widget"))) {
    if (root.dataset.mounted) continue;
    const script = root.querySelector("script.ch-widget-data");
    if (!script?.textContent) continue;
    root.dataset.mounted = "1";
    const data = JSON.parse(script.textContent);
    const stage = el("div", "ch-widget-stage");
    root.appendChild(stage);
    if (data.mode === "canned") {
      renderCanned(stage, data, data.recordings[0]?.input.event ?? "PreToolUse");
    } else if (data.mode === "llm") {
      new LlmWidget(
        stage,
        data,
        data.recordings[0]?.input.event ?? "PreToolUse",
        root.dataset.llmJs ?? "llm.js",
        root.dataset.wllamaWasm ?? "wllama/wllama.wasm"
      ).mount();
    } else if (data.mode === "world" && data.world) {
      new WorldWidget(stage, data, data.cases[0]?.event ?? "PreToolUse", data.world).mount();
    } else {
      new LiveWidget(
        stage,
        data,
        data.cases[0]?.event ?? "PreToolUse",
        evaluate2,
        root.dataset.editorJs ?? "editor.js",
        root.dataset.compilerJs ?? "compiler.js",
        root.dataset.variant === "lite"
      ).mount();
    }
  }
}

// emulator.ts
var SubsetExceeded = class extends Error {
};
function compileRegex(pattern, flags = "") {
  try {
    return new RegExp(pattern, flags);
  } catch {
    throw new SubsetExceeded(pattern);
  }
}
function pyReplacementToJs(replace) {
  return replace.replace(/\$/g, "$$$$").replace(/\\g<([^>]+)>/g, "$<$1>").replace(/\\(\d+)/g, "$$$1");
}
function mcpSuffix(name) {
  return name.startsWith("mcp__") ? name.split("__").pop() ?? name : name;
}
function toolMatches(tool, names) {
  if (!tool) return false;
  return names.includes(tool) || names.includes(mcpSuffix(tool));
}
function fnmatchToRegex(glob) {
  let out = "";
  for (let i = 0; i < glob.length; i++) {
    const c = glob[i];
    if (c === "*") out += ".*";
    else if (c === "?") out += ".";
    else if (c === "[") {
      let j = i + 1;
      if (glob[j] === "!") j++;
      if (glob[j] === "]") j++;
      while (j < glob.length && glob[j] !== "]") j++;
      if (j >= glob.length) {
        out += "\\[";
      } else {
        let inner = glob.slice(i + 1, j).replace(/\\/g, "\\\\");
        if (inner[0] === "!") inner = "^" + inner.slice(1);
        out += "[" + inner + "]";
        i = j;
      }
    } else out += c.replace(/[.\\+^$(){}|]/g, "\\$&");
  }
  return new RegExp("(?:" + out + ")$", "s");
}
function fnmatch(path, glob) {
  const re = fnmatchToRegex(glob);
  const base = path.split("/").pop() ?? path;
  return re.test(path) || re.test(base);
}
function isProjectPath(path, repoRoot) {
  if (!path.startsWith("/")) return true;
  if (!repoRoot) return true;
  return path === repoRoot || path.startsWith(repoRoot.endsWith("/") ? repoRoot : `${repoRoot}/`);
}
var LEADING_WRAPPERS2 = /* @__PURE__ */ new Set(["sudo", "env", "timeout", "nohup", "command", "time", "xargs"]);
var SHELLS2 = /* @__PURE__ */ new Set(["sh", "bash", "dash", "zsh", "ksh"]);
function commandExecutable(argv) {
  let i = 0;
  while (i < argv.length && LEADING_WRAPPERS2.has(argv[i])) i++;
  return argv[i] ?? "";
}
function hasWrapper(cl) {
  return cl.commands.some((c) => {
    const exe = commandExecutable(c.argv);
    return exe === "eval" || SHELLS2.has(exe) && c.argv.includes("-c");
  });
}
function prefixEquals(argv, prefix) {
  return prefix.length <= argv.length && prefix.every((tok, i) => argv[i] === tok);
}
function skillMatches(skill, names) {
  return names.includes(skill) || names.includes(skill.split(":").pop() ?? skill);
}
function checkCondition(cond, ev, cl) {
  switch (cond.kind) {
    case "Tool":
      return toolMatches(ev.tool, cond.names);
    case "Command":
      return cl !== null && [cl.raw, ...cl.commands.map((c) => c.text)].some((s) => compileRegex(cond.pattern).test(s));
    case "Runs":
      return cl !== null && cond.argv.length > 0 && cl.commands.some((c) => prefixEquals(c.argv, cond.argv));
    case "FilePath":
      return ev.file != null && (!cond.project_only || isProjectPath(ev.file, ev.session?.repoRoot)) && cond.patterns.some((p) => fnmatch(ev.file, p));
    case "Content":
      return ev.content != null && (!cond.project_only || ev.file != null && isProjectPath(ev.file, ev.session?.repoRoot)) && compileRegex(cond.pattern, "m").test(ev.content);
    case "TouchedFile":
      return (ev.session?.touchedFiles ?? []).some((f) => cond.patterns.some((p) => fnmatch(f, p)));
    case "UsedSkill":
      return (ev.session?.usedSkills ?? []).some((s) => skillMatches(s, cond.names));
    case "RanCommand":
      return (ev.session?.ranCommands ?? []).some((argv) => prefixEquals(argv, cond.argv));
    case "Waiting":
      return ev.session?.waiting ?? false;
    case "Not":
      return !checkCondition(cond.condition, ev, cl);
    case "Or":
      return cond.conditions.some((sub) => checkCondition(sub, ev, cl));
    case "And":
      return cond.conditions.every((sub) => checkCondition(sub, ev, cl));
  }
}
function describeMatch(cond, ev) {
  switch (cond.kind) {
    case "TouchedFile": {
      const hits = (ev.session?.touchedFiles ?? []).filter((f) => cond.patterns.some((p) => fnmatch(f, p)));
      return `TouchedFile on ${hits.map((f) => relativePath(f, ev.session?.repoRoot)).join(", ")}`;
    }
    case "UsedSkill":
      return `UsedSkill ${cond.names.join(", ")}`;
    case "RanCommand":
      return `RanCommand ${cond.argv.join(" ")}`;
    case "Runs":
      return `Runs ${cond.argv.join(" ")}`;
    case "Tool":
      return `Tool ${ev.tool}`;
    case "Command":
      return `Command ${cond.pattern}`;
    case "Content":
      return `Content ${cond.pattern}`;
    case "FilePath":
      return `FilePath ${ev.file}`;
    default:
      return cond.kind;
  }
}
function describeUnmatched(cond) {
  switch (cond.kind) {
    case "TouchedFile":
      return `no touched file under ${cond.patterns.join(" or ")}`;
    case "UsedSkill":
      return `no ${cond.names.join(" or ")} skill used`;
    case "RanCommand":
      return `no ${cond.argv.join(" ")} command run`;
    case "Waiting":
      return "not waiting on the user";
    default:
      return `no ${cond.kind} match`;
  }
}
function hookReason(hook, ev, cl) {
  const skipIfDeclared = hook.skip_if.length > 0;
  const onlyIfMatched = [];
  for (const c of hook.only_if) {
    if (!checkCondition(c, ev, cl)) {
      return {
        outcome: "did not apply",
        onlyIfMatched,
        onlyIfUnmatched: describeUnmatched(c),
        skipIfMatched: null,
        skipIfDeclared
      };
    }
    onlyIfMatched.push(describeMatch(c, ev));
  }
  const skipped = hook.skip_if.find((c) => checkCondition(c, ev, cl));
  return {
    outcome: skipped ? "stood down" : hook.block ? "blocked" : "warned",
    onlyIfMatched,
    onlyIfUnmatched: null,
    skipIfMatched: skipped ? describeMatch(skipped, ev) : null,
    skipIfDeclared
  };
}
function fire(hook, command) {
  if (hook.rewrite) {
    if (command === null) return null;
    const re = compileRegex(hook.rewrite.pattern, "g");
    return {
      action: "rewrite",
      message: hook.rewrite.note,
      rewritten: command.replace(re, pyReplacementToJs(hook.rewrite.replace)),
      advisoryOnDeny: false
    };
  }
  if (hook.message == null && !hook.block) return null;
  return {
    action: hook.block ? "block" : "warn",
    message: hook.message,
    rewritten: null,
    advisoryOnDeny: hook.advisory_on_deny
  };
}
function combine(fired) {
  const blocks = fired.filter((f) => f.action === "block").map((f) => f.message).filter((m) => Boolean(m));
  const warnResults = fired.filter((f) => f.action === "warn");
  const warns = warnResults.map((f) => f.message).filter((m) => Boolean(m));
  if (fired.some((f) => f.action === "block")) {
    const denyAdvisories = warnResults.filter((f) => f.advisoryOnDeny).map((f) => f.message).filter((m) => Boolean(m));
    const parts = [...blocks];
    if (denyAdvisories.length > 0) {
      parts.push(ADVISORY_SEPARATOR);
      parts.push(...denyAdvisories);
    }
    return { action: "block", message: parts.join("\n\n") || null, rewritten: null };
  }
  const rewrite = fired.find((f) => f.action === "rewrite");
  if (rewrite) {
    const notes = [...rewrite.message ? [rewrite.message] : [], ...warns];
    return { action: "rewrite", message: notes.join("\n\n") || null, rewritten: rewrite.rewritten };
  }
  if (warns.length > 0) return { action: "warn", message: warns.join("\n\n"), rewritten: null };
  return { action: "pass", message: null, rewritten: null };
}
function evaluate(hooks, input) {
  const event = input.event ?? "PreToolUse";
  const command = input.command ?? null;
  if (command !== null && detectHonesty(command)) {
    return { action: "subset-exceeded", message: HONESTY_MESSAGE, rewritten: null };
  }
  const ev = { ...input, event, tool: input.tool ?? null };
  try {
    const cl = command !== null ? tokenize(command) : null;
    if (cl !== null && hasWrapper(cl)) {
      return { action: "subset-exceeded", message: HONESTY_MESSAGE, rewritten: null };
    }
    const fired = [];
    const reasons = [];
    for (const hook of hooks) {
      if (!hook.events.includes(event)) continue;
      const reason = hookReason(hook, ev, cl);
      reasons.push(reason);
      if (reason.onlyIfUnmatched !== null || reason.skipIfMatched !== null) continue;
      const result = fire(hook, command);
      if (result) fired.push(result);
    }
    return { ...combine(fired), reasons };
  } catch (e) {
    if (e instanceof SubsetExceeded) return { action: "subset-exceeded", message: HONESTY_MESSAGE, rewritten: null };
    throw e;
  }
}
if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => mountAll(evaluate));
  } else {
    mountAll(evaluate);
  }
}
export {
  caseLabel,
  evaluate,
  evaluateRmWorld,
  parseRanCommand,
  selectChips
};
