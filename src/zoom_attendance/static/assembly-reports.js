(() => {
  const root = document.querySelector("[data-assembly-reports]");
  if (!root) return;
  const find = name => root.querySelector("[data-" + name + "]");
  const list = find("list");
  const search = find("search");
  const body = find("meetings-body");
  const size = find("page-size");
  const previous = find("previous");
  const next = find("next");
  const dialog = find("extraction");
  const extractionForm = find("extraction-form");
  const review = find("review");
  let linkedCompany;
  const catalogNames = {systemar: "Systemar", almah: "Almah"};
  const dateFormat = new Intl.DateTimeFormat("pt-BR", {
    timeZone: "America/Sao_Paulo", dateStyle: "short", timeStyle: "short",
  });
  let page = 1;
  let revision = "";
  let listRequest;
  let debounce;
  let selection;
  let jobId;
  let extracting = false;
  let exporting = false;
  async function request(url, {payload, csvFile, signal} = {}) {
    const options = {cache: "no-store", signal};
    if (payload) {
      options.method = "POST";
      options.headers = {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"};
      options.body = JSON.stringify(payload);
    }
    if (csvFile) {
      options.method = "POST";
      const formData = new FormData();
      formData.append("file", csvFile, csvFile.name);
      options.headers = {"X-Requested-With": "XMLHttpRequest"};
      options.body = formData;
    }
    const response = await fetch(url, options);
    if (response.redirected) throw new Error("A sessão expirou. Entre novamente no Portal Hub.");
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw Object.assign(new Error(error.message || "Não foi possível concluir a operação."), {
        status: response.status, code: error.code,
      });
    }
    return response;
  }

  function wait(signal) {
    return new Promise(resolve => {
      const done = () => {
        clearTimeout(timer);
        signal?.removeEventListener("abort", done);
        resolve();
      };
      const timer = setTimeout(done, 1500);
      signal?.addEventListener("abort", done, {once: true});
    });
  }

  function setListState(message, retry = false) {
    find("list-state").hidden = !message;
    find("list-message").textContent = message;
    find("list-retry").hidden = !retry;
  }

  function renderSkeleton() {
    const rows = Array.from({length: 8}, () => {
      const row = document.createElement("tr");
      row.className = "assembly-skeleton";
      row.setAttribute("aria-hidden", "true");
      for (let column = 0; column < 6; column++) {
        row.insertCell().append(document.createElement("span"));
      }
      return row;
    });
    body.replaceChildren(...rows);
  }

  function renderRow(meeting) {
    const row = document.createElement("tr");
    row.className = "assembly-meeting";
    const values = [meeting.topic, dateFormat.format(new Date(meeting.start_time)),
      meeting.meeting_id, meeting.host, meeting.company_name || meeting.topic,
      meeting.issued_by ? "Já emitido por " + meeting.issued_by + " em " + occurrenceDate(meeting.issued_at * 1000) : ""];
    values.forEach((value, index) => {
      const cell = row.insertCell();
      const text = document.createElement("span");
      text.className = "assembly-cell-text";
      text.textContent = value || "—";
      if (value && (index === 0 || index === 3)) {
        text.addEventListener("pointerenter", () => {
          text.title = text.scrollWidth > text.clientWidth ? value : "";
        });
      }
      cell.append(text);
    });
    const open = button("Abrir", () => selectMeeting(meeting, row));
    open.classList.add("assembly-open-meeting");
    open.setAttribute("aria-label", "Abrir reunião " + meeting.topic);
    const emission = row.cells[5];
    const actions = document.createElement("div");
    actions.className = "assembly-emission";
    actions.append(emission.firstChild, open);
    emission.append(actions);
    row.tabIndex = 0;
    row.setAttribute("aria-description", "Pressione Enter para extrair a lista de presença.");
    row.addEventListener("dblclick", () => selectMeeting(meeting, row));
    row.addEventListener("keydown", event => {
      if (event.target === row && event.key === "Enter" && !event.repeat) {
        event.preventDefault();
        selectMeeting(meeting, row);
      }
    });
    return row;
  }

  async function loadMeetings(target = 1) {
    clearTimeout(debounce);
    listRequest?.abort();
    const controller = new AbortController();
    listRequest = controller;
    const {signal} = controller;
    const timeout = setTimeout(() => controller.abort("timeout"), 180000);
    const filters = Object.fromEntries(new FormData(search));
    const query = new URLSearchParams({...filters, page: target, page_size: size.value});
    if (target !== 1 && revision) query.set("revision", revision);

    previous.disabled = next.disabled = true;
    find("meeting-scroll").setAttribute("aria-busy", "true");
    find("page-loading").hidden = false;
    setListState("");
    if (!body.rows.length) renderSkeleton();
    try {
      let response;
      do {
        response = await request(root.dataset.meetings + "?" + query, {signal});
        if (response.status === 202) {
          const partial = await response.json();
          if (!signal.aborted && partial.meetings?.length && body.querySelector(".assembly-skeleton")) {
            body.replaceChildren(...partial.meetings.map(renderRow));
          }
          await wait(signal);
        }
      } while (response.status === 202 && !signal.aborted);
      if (signal.aborted) return;
      const result = await response.json();
      if (signal.aborted) return;
      page = result.page;
      revision = result.revision;
      const email = search.elements.email;
      const selected = filters.email;
      const options = new Set(result.emails || []);
      if (selected) options.add(selected);
      email.replaceChildren(new Option("Todos os e-mails", "", true),
        ...Array.from(options, value => new Option(value, value)));
      email.value = selected;
      email.title = selected;
      body.replaceChildren(...result.meetings.map(renderRow));
      find("meeting-scroll").scrollTop = 0;
      previous.disabled = !result.has_previous;
      next.disabled = !result.has_next;
      find("page-info").textContent = result.total
        ? `Página ${page} de ${result.pages} · ${result.total} reuniões` : "";
      if (!result.total) setListState(Object.values(filters).some(value => value.trim())
        ? "Nenhuma reunião corresponde aos filtros." : "Nenhuma reunião disponível.");
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 409 && target !== 1) {
        loadMeetings();
        return;
      }
      body.replaceChildren();
      find("page-info").textContent = "";
      setListState(error.message, true);
    } finally {
      clearTimeout(timeout);
      if (listRequest === controller) {
        find("meeting-scroll").setAttribute("aria-busy", "false");
        find("page-loading").hidden = true;
        if (signal.reason === "timeout") {
          body.replaceChildren();
          find("page-info").textContent = "";
          setListState("A atualização está demorando. Tente novamente em instantes.", true);
        }
      }
    }
  }

  search.addEventListener("submit", event => { event.preventDefault(); loadMeetings(); });
  search.addEventListener("input", event => {
    listRequest?.abort();
    clearTimeout(debounce);
    previous.disabled = next.disabled = true;
    if (event.target.type === "date" || event.target === search.elements.email) loadMeetings();
    else debounce = setTimeout(loadMeetings, 350);
  });
  search.addEventListener("reset", () => setTimeout(loadMeetings, 0));
  size.addEventListener("change", () => loadMeetings());
  previous.addEventListener("click", () => loadMeetings(page - 1));
  next.addEventListener("click", () => loadMeetings(page + 1));
  find("list-retry").addEventListener("click", () => loadMeetings());


  const participantBody = find("participants");
  const companyOptions = find("company-options");
  const companyInput = review.elements.company_search;
  const companyFeedback = find("company-feedback");
  const originalConfirmation = find("confirm-original");
  let companyResults = [];
  let activeCompanyIndex = -1;
  const warning = find("correlation-warning");
  const status = find("review-status");
  let model;
  let groups = [];
  let viewRequest;
  let companyRequest;
  let signatures = [];
  let nextManualId = -1;
  let optionId = 0;
  let companyTimer;

  function includesParticipant(group) {
    return (group.manual && !group.sessions.length) || group.sessions.some(session => session.included);
  }

  function setControls() {
    const blocked = !model || exporting || extracting;
    for (const button of review.querySelectorAll("[data-export]")) {
      button.disabled = blocked || (button.value !== "csv" && (model.company_status === "unmatched"
        || !groups.some(includesParticipant)));
    }
    find("import-participants").disabled = blocked;
    find("refresh-data").disabled = exporting || extracting;
    originalConfirmation.disabled = exporting || extracting;
    companyInput.disabled = exporting || extracting;
    find("lookup-address").disabled = !linkedCompany || exporting || extracting;
    find("export-hint").textContent = !model ? "" : model.company_status === "unmatched"
      ? "Identifique o condomínio para liberar a emissão."
      : "";
  }

  function updateReviewControls() {
    const selected = groups.filter(includesParticipant).length;
    find("selected-count").textContent = "Participantes selecionados: " + selected;
    setControls();
  }

  function occurrenceDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "—" : dateFormat.format(date);
  }

  function participantDate(value) {
    return occurrenceDate(value).replace(/,\s*/, " ");
  }

  const sessionDayFormat = new Intl.DateTimeFormat("pt-BR", {
    timeZone: "America/Sao_Paulo", day: "2-digit", month: "2-digit", year: "numeric",
  });
  const sessionTimeFormat = new Intl.DateTimeFormat("pt-BR", {
    timeZone: "America/Sao_Paulo", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });

  function commonSessionDay(sessions) {
    const endpoints = sessions.flatMap(session => [session.start, session.end]);
    if (endpoints.some(value => !value || !Number.isFinite(Date.parse(value)))) return "";
    const days = new Set(endpoints.map(value => sessionDayFormat.format(new Date(value))));
    return days.size === 1 ? days.values().next().value : "";
  }

  const manualSessionDialog = find("manual-session");
  const manualSessionForm = manualSessionDialog.querySelector("form");
  const sourceSelect = manualSessionForm.elements.source;
  const linkSessionButton = find("link-session");
  const removeIconPath = "M3 6h18 M8 6V4h8v2 M5 6l1 14h12l1-14 M10 10v6 M14 10v6";
  const sessionOffsetFormat = new Intl.DateTimeFormat("pt-BR", {
    timeZone: "America/Sao_Paulo", timeZoneName: "longOffset",
  });
  let manualSessionGroup;
  let returnToSessionToggle;
  let nextManualSessionId = 0;

  function participantDetails(group) {
    return {name: group.name, unit: group.unit, manual: group.manual, comparison: group.comparison,
      appliedCatalog: group.appliedCatalog, verified: group.verified};
  }

  function sessionInputTimestamp(value) {
    const offset = sessionOffsetFormat.formatToParts(new Date(value + "Z"))
      .find(part => part.type === "timeZoneName").value;
    return value + (offset === "GMT" ? "Z" : offset.slice(3));
  }

  const meetingHeaderFields = ["meeting_id", "host_email", "start_time", "end_time"];
  let meetingHeaderEdited = false;

  function editedMeetingHeader() {
    return Object.fromEntries(meetingHeaderFields.map(key => {
      const input = review.elements[key];
      const value = input.value.trim();
      return [key, input.type === "datetime-local" && value ? sessionInputTimestamp(value) : value];
    }));
  }

  function updateMeetingDuration() {
    const {start_time, end_time} = editedMeetingHeader();
    const elapsed = (Date.parse(end_time) - Date.parse(start_time)) / 1000;
    const message = elapsed <= 0 ? "O fim deve ser posterior ao início da reunião." : "";
    review.elements.end_time.setCustomValidity(message);
    review.elements.meeting_duration.value = durationText(elapsed > 0 ? Math.floor(elapsed) : null);
    find("meeting-time-status").textContent = message || "Horário de Brasília.";
  }

  for (const key of meetingHeaderFields) {
    review.elements[key].addEventListener("input", () => {
      meetingHeaderEdited = true;
      updateMeetingDuration();
    });
  }

  function focusSessionAction(group) {
    const action = participantBody.querySelector(`#assembly-sessions-${group.id} [data-add-session]`);
    (action || find("participant-search")).focus();
  }

  function openManualSession(group) {
    manualSessionGroup = group;
    returnToSessionToggle = false;
    manualSessionForm.reset();
    find("session-participant").textContent = group.name || "Participante manual";
    find("session-error").textContent = "";
    manualSessionForm.elements.end.removeAttribute("aria-invalid");
    const sources = groups.filter(source => source !== group && source.sessions.length);
    sourceSelect.replaceChildren(new Option("Selecione um participante", ""),
      ...sources.map(source => {
        const originalName = source.sessions.findLast(session => !session.manual)?.name;
        const summary = source.sessions.length === 1 ? "1 sessão" : source.sessions.length + " sessões";
        return new Option([source.name || "Sem nome", source.unit, originalName, summary,
          participantDate(source.sessions[0].start)].filter(Boolean).join(" · "), String(source.id));
      }));
    sourceSelect.disabled = !sources.length;
    linkSessionButton.disabled = true;
    find("session-source-hint").textContent = sources.length
      ? "As sessões serão movidas e a linha de origem sairá da tabela."
      : "Nenhum outro participante com sessões disponível.";
    manualSessionDialog.showModal();
    manualSessionForm.elements.start.focus();
  }

  find("cancel-session").addEventListener("click", () => manualSessionDialog.close());
  manualSessionDialog.addEventListener("close", () => {
    const toggle = participantBody.querySelector(`[aria-controls="assembly-sessions-${manualSessionGroup.id}"]`);
    if (returnToSessionToggle && toggle) toggle.focus();
    else focusSessionAction(manualSessionGroup);
  });
  sourceSelect.addEventListener("change", () => { linkSessionButton.disabled = !sourceSelect.value; });
  linkSessionButton.addEventListener("click", () => {
    const target = manualSessionGroup;
    const source = groups.find(group => String(group.id) === sourceSelect.value);
    if (!source || source === target || !source.sessions.length) return;
    const sessions = [...target.sessions, ...source.sessions];
    if (sessions.filter(session => session.manual).length > 100) {
      find("session-error").textContent = "O vínculo ultrapassa o limite de 100 sessões manuais.";
      return;
    }
    const selected = sessions.filter(session => session.included && session.interval);
    if (selected.some(session => session.manual && selected.some(other => other !== session
        && other.interval[0] === session.interval[0] && other.interval[1] === session.interval[1]))) {
      find("session-error").textContent = "Há sessões selecionadas com a mesma entrada e saída. Desmarque uma antes de vincular.";
      return;
    }
    const sourceDetails = participantDetails(source);
    for (const session of source.sessions) session.detachedDetails ??= sourceDetails;
    target.sessions = sessions.sort((left, right) => (Date.parse(left.start) || 0) - (Date.parse(right.start) || 0));
    groups = groups.filter(group => group !== source);
    find("participant-search").value = "";
    returnToSessionToggle = true;
    manualSessionDialog.close();
    updateReviewControls();
    renderParticipants("Sessões vinculadas ao participante.");
  });
  manualSessionForm.addEventListener("submit", event => {
    event.preventDefault();
    const start = sessionInputTimestamp(manualSessionForm.elements.start.value);
    const end = sessionInputTimestamp(manualSessionForm.elements.end.value);
    const interval = [Date.parse(start), Date.parse(end)];
    const duration = Math.floor((interval[1] - interval[0]) / 1000);
    const error = find("session-error");
    if (!(duration > 0)) {
      error.textContent = "Informe uma saída posterior à entrada.";
      manualSessionForm.elements.end.setAttribute("aria-invalid", "true");
      manualSessionForm.elements.end.focus();
      return;
    }
    const sessions = manualSessionGroup.sessions;
    if (sessions.some(session => session.interval?.every((value, index) => value === interval[index]))) {
      error.textContent = "Já existe uma sessão com essa entrada e saída.";
      return;
    }
    if (sessions.filter(session => session.manual).length >= 100) {
      error.textContent = "O participante já tem 100 sessões manuais.";
      return;
    }
    sessions.push({id: `manual-${nextManualSessionId++}`, manual: true, status: "manual",
      name: manualSessionForm.elements.session_name.value.trim(), start, end, interval, duration, included: true});
    sessions.sort((left, right) => (Date.parse(left.start) || 0) - (Date.parse(right.start) || 0));
    manualSessionDialog.close();
    updateReviewControls();
    renderParticipants("Sessão manual adicionada.");
    focusSessionAction(manualSessionGroup);
  });

  function rowIcon(pathData) {
    const namespace = "http://www.w3.org/2000/svg";
    const icon = document.createElementNS(namespace, "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("fill", "none");
    icon.setAttribute("stroke", "currentColor");
    icon.setAttribute("stroke-width", "2");
    icon.setAttribute("stroke-linecap", "round");
    icon.setAttribute("stroke-linejoin", "round");
    const path = document.createElementNS(namespace, "path");
    path.setAttribute("d", pathData);
    icon.append(path);
    return icon;
  }

  function styledCheckbox(checkbox) {
    const label = document.createElement("label");
    const indicator = document.createElement("span");
    label.className = "assembly-checkbox";
    indicator.setAttribute("aria-hidden", "true");
    label.append(checkbox, indicator);
    return label;
  }

  function durationText(seconds) {
    if (typeof seconds === "string" && /^[0-9]+$/.test(seconds)) seconds = Number(seconds);
    if (!Number.isInteger(seconds) || seconds < 0) return "—";
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(value => String(value).padStart(2, "0")).join(":");
  }

  function button(label, handler) {
    const control = document.createElement("button");
    control.type = "button";
    control.className = "mini-button light";
    control.textContent = label;
    control.addEventListener("click", handler);
    return control;
  }

  function field(value, label, limit, change) {
    const input = document.createElement("input");
    input.value = value;
    input.maxLength = limit;
    input.setAttribute("aria-label", label);
    input.addEventListener("input", () => { change(input.value); updateReviewControls(); });
    return input;
  }

  function attachSuggestions(input, fieldName) {
    const options = document.createElement("datalist");
    options.id = "assembly-review-option-" + (++optionId);
    input.setAttribute("list", options.id);
    let timer;
    let controller;
    input.addEventListener("input", () => {
      clearTimeout(timer);
      controller?.abort();
      options.replaceChildren();
      const query = input.value.trim();
      if (query.length < 2) return;
      controller = new AbortController();
      const signal = AbortSignal.any([controller.signal, viewRequest.signal]);
      const url = new URL(root.dataset.preview + "/" + jobId + "/suggestions", location.href);
      url.searchParams.set("field", fieldName);
      url.searchParams.set("q", query);
      timer = setTimeout(async () => {
        if (!input.isConnected || signal.aborted) return;
        try {
          const {suggestions} = await (await request(url, {signal})).json();
          if (input.isConnected && !signal.aborted) {
            options.replaceChildren(...suggestions.map(value => new Option(value)));
          }
        } catch {
          // A edição manual continua disponível quando o cadastro não responde.
        }
      }, 250);
    });
    return options;
  }

  const catalogDialog = find("catalog-dialog");
  const catalogQuery = find("catalog-query");
  const catalogStatus = find("catalog-status");
  const catalogResults = find("catalog-results");
  let catalogRequest;
  let catalogTimer;
  let applyCatalogResult;

  function resetCatalogResults() {
    clearTimeout(catalogTimer);
    catalogRequest?.abort();
    catalogResults.replaceChildren();
    catalogResults.scrollTop = 0;
    catalogStatus.textContent = "";
  }

  find("close-catalog").addEventListener("click", () => catalogDialog.close());
  catalogDialog.addEventListener("close", resetCatalogResults);
  catalogQuery.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      catalogDialog.close();
    } else if (event.key === "ArrowDown" && catalogResults.firstElementChild) {
      event.preventDefault();
      catalogResults.firstElementChild.focus();
    }
  });

  function scheduleCatalogSearch(event) {
    resetCatalogResults();
    if (event.isComposing) return;
    const query = catalogQuery.value.trim();
    if (query.length < 2) {
      catalogStatus.textContent = "Informe pelo menos dois caracteres.";
      return;
    }
    catalogTimer = setTimeout(() => searchCatalog(query), 250);
  }

  async function searchCatalog(query) {
    if (!catalogDialog.open) return;
    catalogRequest = new AbortController();
    const signal = AbortSignal.any([catalogRequest.signal, viewRequest.signal]);
    const url = new URL(root.dataset.preview + "/" + jobId + "/suggestions", location.href);
    url.search = new URLSearchParams({field: "catalog", q: query});
    catalogStatus.textContent = "Buscando cadastros…";
    try {
      const {suggestions, unavailable = [], catalog_status} = await (await request(url, {signal})).json();
      if (signal.aborted || !catalogDialog.open) return;
      if (catalog_status === "not_selected") {
        catalogStatus.textContent = "Selecione um condomínio para buscar moradores.";
        return;
      }
      for (const candidate of suggestions) {
        const option = button(candidate.name, () => {
          applyCatalogResult(candidate);
          catalogDialog.close();
        });
        const details = document.createElement("span");
        details.textContent = [candidate.unit && "Unidade " + candidate.unit, candidate.condominium,
          catalogNames[candidate.source]].filter(Boolean).join(" · ");
        option.append(details);
        catalogResults.append(option);
      }
      const notices = unavailable.map(source => catalogNames[source] + " indisponível.");
      if (suggestions.length) notices.unshift(suggestions.length + (suggestions.length === 1 ? " cadastro encontrado." : " cadastros encontrados."));
      else if (unavailable.length < 2) notices.unshift("Nenhum cadastro encontrado nas fontes disponíveis.");
      catalogStatus.textContent = notices.join(" ");
    } catch (error) {
      if (!signal.aborted && catalogDialog.open) catalogStatus.textContent = error.message;
    }
  }
  catalogQuery.addEventListener("input", scheduleCatalogSearch);
  catalogQuery.addEventListener("compositionend", scheduleCatalogSearch);
  catalogResults.addEventListener("keydown", event => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const nextOption = event.key === "ArrowDown"
      ? event.target.nextElementSibling : event.target.previousElementSibling || catalogQuery;
    if (nextOption) {
      event.preventDefault();
      nextOption.focus();
    }
  });

  const comparisonLabels = {
    empty: "Informe um nome", exact: "Correspondência exata", multiple: "Mais de um cadastro",
    suggested: "Possível correspondência", none: "Sem correspondência",
    not_selected: "Selecione um condomínio", unavailable: "Cadastro indisponível",
    loading: "Comparando…", failed: "Falha ao comparar. Edite para tentar novamente.",
  };

  function attachComparison(cell, group, name, unit) {
    const select = document.createElement("select");
    const label = "Cadastro para " + (group.sessions.findLast(session => !session.manual)?.name || group.name || "participante manual");
    cell.className = "assembly-align-start";
    const control = document.createElement("div");
    control.className = "assembly-catalog-control";
    control.append(select, rowIcon("m6 9 6 6 6-6"));
    cell.append(control);
    const optionLabel = candidate => [candidate.name, candidate.unit && "Unidade " + candidate.unit,
      candidate.condominium, catalogNames[candidate.source]].filter(Boolean).join(" · ");
    let comparison;
    let candidates;
    let timer;
    let controller;

    function render(result) {
      comparison = result;
      const applied = group.appliedCatalog;
      const status = comparisonLabels[result.status];
      candidates = applied ? [applied, ...result.candidates.filter(candidate => candidate !== applied)] : result.candidates;
      const placeholder = new Option(result.candidates.length ? "Selecionar cadastro" : status, "");
      placeholder.disabled = true;
      select.replaceChildren(placeholder, ...candidates.map(
        (candidate, index) => new Option(optionLabel(candidate), String(index)),
      ), new Option("Buscar no Systemar e Almah…", "search"));
      select.value = applied ? "0" : "";
      const description = applied ? "Cadastro aplicado ao PDF. " + optionLabel(applied) : status;
      select.title = description;
      select.setAttribute("aria-label", label + ". " + description);
    }

    function scheduleComparison() {
      clearTimeout(timer);
      controller?.abort();
      group.appliedCatalog = null;
      group.comparisonPending = true;
      render({status: "loading", candidates: []});
      const requestController = new AbortController();
      controller = requestController;
      const signal = AbortSignal.any([requestController.signal, viewRequest.signal]);
      const url = new URL(root.dataset.preview + "/" + jobId + "/comparison", location.href);
      url.search = new URLSearchParams({name: name.value, unit: unit.value});
      timer = setTimeout(async () => {
        if (!cell.isConnected || signal.aborted) return;
        try {
          const {comparison: result} = await (await request(url, {signal})).json();
          if (cell.isConnected && !signal.aborted) {
            group.comparison = result;
            group.comparisonPending = false;
            render(result);
          }
        } catch {
          if (cell.isConnected && !signal.aborted) render({status: "failed", candidates: []});
        }
      }, 250);
    }

    function applyCandidate(candidate) {
      clearTimeout(timer);
      controller?.abort();
      group.comparisonPending = false;
      group.name = name.value = candidate.name;
      group.unit = unit.value = candidate.unit;
      group.appliedCatalog = candidate;
      render(comparison);
      updateReviewControls();
    }
    select.addEventListener("change", () => {
      if (select.value === "search") {
        render(comparison);
        resetCatalogResults();
        catalogQuery.value = "";
        catalogStatus.textContent = "Informe pelo menos dois caracteres.";
        applyCatalogResult = applyCandidate;
        select.focus();
        catalogDialog.showModal();
      } else if (select.value !== "") {
        applyCandidate(candidates[Number(select.value)]);
      }
    });
    name.addEventListener("input", scheduleComparison);
    unit.addEventListener("input", scheduleComparison);
    render(group.comparison || {status: model.comparison_catalog_state || "empty", candidates: []});
    if (group.comparisonPending) scheduleComparison();
  }

  let participantRows = [];

  function renderParticipants(announcement = "") {
    const rows = document.createDocumentFragment();
    const groupsById = new Map(groups.map(group => [group.id, group]));
    const previousGroupsByName = new Map();
    participantRows = [];
    for (const group of groups) {
      const originalSessions = group.sessions.filter(session => !session.manual);
      const originalName = originalSessions.at(-1)?.name;
      const zoomNameKey = originalName?.trim().toLocaleLowerCase("pt-BR");
      let previousGroups;
      let previousGroupCount = 0;
      if (zoomNameKey) {
        if (!previousGroupsByName.has(zoomNameKey)) previousGroupsByName.set(zoomNameKey, []);
        previousGroups = previousGroupsByName.get(zoomNameKey);
        previousGroupCount = previousGroups.length;
        previousGroups.push(group);
      }
      const row = document.createElement("tr");
      rows.append(row);
      row.className = "assembly-participant-row";
      const selectionCell = row.insertCell();
      const name = field(group.name, "Nome para o PDF", 150, value => { group.name = value; });
      const unit = field(group.unit, "Unidade", 24, value => { group.unit = value; });
      const remove = button("", () => {
        groups = groups.filter(other => other !== group);
        updateReviewControls();
        renderParticipants();
        find("add-participant").focus();
      });
      remove.classList.add("assembly-row-control");
      remove.dataset.rowAction = "remove";
      remove.setAttribute("aria-label", "Remover participante");
      remove.title = "Remover participante";
      remove.append(rowIcon(removeIconPath));
      const nameCell = row.insertCell();
      nameCell.className = "assembly-align-start";
      nameCell.append(name, attachSuggestions(name, "name"));
      row.insertCell().append(unit, attachSuggestions(unit, "unit"));
      const detail = row.insertCell();
      detail.className = "assembly-align-start";
      attachComparison(row.insertCell(), group, name, unit);
      const sessionCell = row.insertCell();
      const start = row.insertCell();
      const end = row.insertCell();
      const duration = row.insertCell();
      for (const cell of [start, end, duration]) cell.classList.add("assembly-participant-time");
      const statusCell = row.insertCell();
      const actions = row.insertCell();
      actions.className = "assembly-participant-actions";
      actions.append(remove);

      const zoomName = document.createElement("div");
      zoomName.className = "assembly-zoom-name";
      zoomName.textContent = originalName || "Sem nome no Zoom";
      zoomName.title = zoomName.textContent;
      detail.append(zoomName);
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.setAttribute("aria-label", "Incluir participante " + group.name);
      checkbox.dataset.selectParticipant = "";
      checkbox.disabled = !group.sessions.length;
      selectionCell.append(styledCheckbox(checkbox));
      const sessionChecks = [];
      let sessionCount;
      const expanded = document.createElement("tr");
      rows.append(expanded);
      participantRows.push({group, row, expanded, originalSessionCount: originalSessions.length});
      expanded.className = "assembly-session-detail";
      expanded.id = "assembly-sessions-" + group.id;
      expanded.hidden = !group.sessionsExpanded;
      const panel = expanded.insertCell();
      panel.colSpan = row.cells.length;
      let detailsRendered = false;
      const sessionLabel = group.sessions.length === 1 ? "1 sessão" : group.sessions.length + " sessões";
      const toggle = button(String(group.sessions.length), () => {
        if (expanded.hidden && !detailsRendered) {
          renderSessionDetails();
          updateSelection();
        }
        expanded.hidden = !expanded.hidden;
        group.sessionsExpanded = !expanded.hidden;
        toggle.setAttribute("aria-expanded", String(!expanded.hidden));
      });
      toggle.classList.add("assembly-session-toggle");
      toggle.prepend(rowIcon("M8 6h12 M8 12h12 M8 18h12 M4 6h.01 M4 12h.01 M4 18h.01"));
      toggle.append(rowIcon("m9 18 6-6-6-6"));
      toggle.setAttribute("aria-label", sessionLabel + " de " + group.name);
      toggle.setAttribute("aria-controls", expanded.id);
      toggle.setAttribute("aria-expanded", String(!expanded.hidden));
      sessionCell.append(toggle);

      function renderSessionDetails() {
        detailsRendered = true;
        const table = document.createElement("table");
        table.className = "assembly-session-table";
        const commonDay = commonSessionDay(group.sessions);
        const heading = document.createElement("div");
        heading.className = "assembly-session-caption";
        const title = document.createElement("span");
        title.textContent = commonDay ? "Sessões · " + commonDay : "Sessões";
        sessionCount = document.createElement("span");
        sessionCount.setAttribute("role", "status");
        heading.append(title, sessionCount);
        table.createCaption().append(heading);
        const header = table.createTHead().insertRow();
        for (const label of ["Incluir", "Sessão", "Nome original da sessão", "Entrada", "Saída", "Duração"]) {
          const cell = document.createElement("th");
          cell.scope = "col";
          cell.textContent = label;
          header.append(cell);
        }
        const sessionActionHeader = document.createElement("th");
        sessionActionHeader.scope = "col";
        sessionActionHeader.className = "assembly-session-actions";
        sessionActionHeader.setAttribute("aria-label", "Desvincular sessão");
        header.append(sessionActionHeader);
        const sessionBody = table.createTBody();
        const addSession = button("Adicionar sessão", () => openManualSession(group));
        addSession.dataset.addSession = "";
        if (group.sessions.length) {
          panel.append(table);
        } else {
          const empty = document.createElement("p");
          empty.textContent = "Nenhuma sessão no rascunho.";
          panel.append(empty);
        }
        panel.append(addSession);
        const sameNameCandidates = previousGroups?.slice(0, previousGroupCount)
          .filter(other => !group.unit || !other.unit || group.unit === other.unit) ?? [];
        const suggestedCandidate = groupsById.get(group.suggestion);
        const mergeCandidates = new Set(sameNameCandidates);
        if (suggestedCandidate) mergeCandidates.add(suggestedCandidate);
        for (const candidate of mergeCandidates) {
          const firstStart = participantDate(candidate.sessions[0]?.start);
          panel.append(button("Agrupar com " + candidate.name + " · " + firstStart, () => {
            if (!window.confirm("Agrupar estas sessões? Confirme que os dois registros são da mesma pessoa.")) return;
            candidate.sessions = [...candidate.sessions, ...group.sessions]
              .sort((left, right) => (left.start || "").localeCompare(right.start || ""));
            candidate.sessionsExpanded = true;
            if (candidate === suggestedCandidate) candidate.verified = true;
            groups = groups.filter(other => other !== group);
            updateReviewControls();
            renderParticipants();
            participantBody.querySelector(`[aria-controls="assembly-sessions-${candidate.id}"]`)?.focus();
          }));
        }
        for (const [index, session] of group.sessions.entries()) {
          const sessionRow = sessionBody.insertRow();
          const sessionCheck = document.createElement("input");
          sessionCheck.type = "checkbox";
          sessionCheck.setAttribute("aria-label", "Incluir sessão " + (index + 1) + " de " + group.name);
          sessionRow.insertCell().append(styledCheckbox(sessionCheck));
          sessionRow.insertCell().textContent = String(index + 1);
          sessionRow.insertCell().textContent = session.name || (session.manual ? "Sessão manual" : "—");
          for (const value of [session.start, session.end]) {
            sessionRow.insertCell().textContent = commonDay
              ? sessionTimeFormat.format(new Date(value)) : participantDate(value);
          }
          sessionRow.insertCell().textContent = durationText(session.duration);
          const removeSession = button("", () => {
            const {detachedDetails, ...detachedSession} = session;
            const detached = {id: nextManualId--, ...detachedDetails ?? participantDetails(group),
              sessions: [detachedSession]};
            group.sessions = group.sessions.filter(other => other !== session);
            groups.splice(groups.indexOf(group) + 1, 0, detached);
            if (!group.sessions.length) groups = groups.filter(other => other !== group);
            find("participant-search").value = "";
            updateReviewControls();
            renderParticipants("Sessão devolvida à tabela de participantes.");
            participantBody.querySelector(`[aria-controls="assembly-sessions-${detached.id}"]`)?.focus();
          });
          removeSession.dataset.removeSession = "";
          removeSession.classList.add("assembly-row-control");
          removeSession.append(rowIcon(removeIconPath));
          removeSession.title = "Desvincular sessão e devolver à tabela de participantes";
          removeSession.setAttribute("aria-label", `${removeSession.title}: sessão ${index + 1} de ${group.name || "participante manual"}`);
          const sessionActions = sessionRow.insertCell();
          sessionActions.className = "assembly-session-actions";
          sessionActions.append(removeSession);
          sessionChecks.push([sessionCheck, session]);
          sessionCheck.addEventListener("change", () => {
            session.included = sessionCheck.checked;
            updateSelection();
            updateReviewControls();
          });
        }
      }

      function updateSelection() {
        const selected = group.sessions.filter(session => session.included);
        if (sessionCount) {
          sessionCount.textContent = selected.length + " de " + group.sessions.length + " selecionadas";
        }
        checkbox.checked = group.sessions.length > 0 ? selected.length === group.sessions.length : Boolean(group.manual);
        checkbox.indeterminate = selected.length > 0 && !checkbox.checked;
        for (const [control, session] of sessionChecks) control.checked = session.included;
        const starts = selected.map(session => Date.parse(session.start)).filter(Number.isFinite);
        const ends = selected.map(session => Date.parse(session.end)).filter(Number.isFinite);
        const earliestStart = starts.length ? Math.min(...starts) : null;
        const latestEnd = ends.length ? Math.max(...ends) : null;
        const elapsedSeconds = earliestStart !== null && latestEnd !== null && latestEnd >= earliestStart
          ? Math.floor((latestEnd - earliestStart) / 1000)
          : selected.length === 1 ? selected[0].duration : null;
        start.textContent = participantDate(earliestStart);
        end.textContent = participantDate(latestEnd);
        duration.textContent = durationText(elapsedSeconds);
        statusCell.textContent = group.manual ? "Inclusão manual" : originalSessions.some(session => session.status !== "in_meeting")
          ? "Revisar situação" : group.verified ? "Identificado" : "Na reunião";
      }

      checkbox.addEventListener("change", () => {
        for (const session of group.sessions) session.included = checkbox.checked;
        updateSelection();
        updateReviewControls();
      });
      if (!expanded.hidden) renderSessionDetails();
      updateSelection();
    }
    filterParticipants(announcement);
    participantBody.replaceChildren(rows);
  }

  function filterParticipants(announcement = "") {
    const query = find("participant-search").value.trim().toLocaleLowerCase("pt-BR");
    let visibleGroups = 0;
    let visibleSessions = 0;
    let visibleManualSessions = 0;
    for (const {group, row, expanded, originalSessionCount} of participantRows) {
      const matches = !query || [group.name, group.unit, ...group.sessions.map(session => session.name)]
        .some(value => (value ?? "").toLocaleLowerCase("pt-BR").includes(query));
      row.hidden = !matches;
      expanded.hidden = !matches || !group.sessionsExpanded;
      if (!matches) continue;
      visibleGroups++;
      visibleSessions += originalSessionCount;
      visibleManualSessions += group.sessions.length - originalSessionCount;
    }
    const message = find("participant-status");
    if (visibleGroups) {
      const people = visibleGroups === 1 ? "1 participante" : visibleGroups + " participantes";
      const sessions = visibleSessions === 1 ? "1 sessão do Zoom" : visibleSessions + " sessões do Zoom";
      const manual = visibleManualSessions ? ` · ${visibleManualSessions} ${visibleManualSessions === 1 ? "sessão manual" : "sessões manuais"}` : "";
      message.textContent = (announcement ? announcement + " " : "") + (query ? "Resultado da busca: " : "") + people + " · " + sessions + manual;
    } else {
      message.textContent = query ? "Nenhum participante corresponde à busca."
        : "O Zoom não retornou sessões para conferência. Atualize os dados ou adicione um participante.";
    }
    find("participant-table-region").hidden = !visibleGroups;
  }

  function signatureField(label, input) {
    const wrapper = document.createElement("label");
    wrapper.append(label, input);
    return wrapper;
  }

  function renderSignatures() {
    const container = find("signature-fields");
    container.replaceChildren();
    signatures.forEach((signature, position) => {
      const row = document.createElement("div");
      row.className = "assembly-signature-row";
      const role = field(signature.role, "Cargo", 100, value => { signature.role = value; });
      const name = field(signature.name, "Nome opcional", 100, value => { signature.name = value; });
      const remove = button("Remover", () => {
        signatures.splice(position, 1);
        renderSignatures();
        updateReviewControls();
        find("add-signature").focus();
      });
      remove.setAttribute("aria-label", "Remover assinatura " + (signature.role || (position + 1)));
      row.append(signatureField("Cargo", role), signatureField("Nome (opcional)", name), remove);
      container.append(row);
    });
    find("add-signature").disabled = signatures.length >= 3;
  }

  function renderHistory(history) {
    const container = find("meeting-history");
    const events = history.meeting || [];
    container.replaceChildren(...events.map(event => {
      const item = document.createElement("li");
      item.textContent = [occurrenceDate(event.issued_at * 1000), event.actor, event.format === "selection" ? "Confirmação do nome original" : event.format.toUpperCase(),
        event.topic, event.company_name, event.company_status === "original" ? "Nome original" : "",
        event.success ? "Sucesso" : "Falha"].filter(Boolean).join(" · ");
      return item;
    }));
    if (!events.length) {
      const empty = document.createElement("li");
      empty.textContent = "Nenhuma emissão registrada.";
      container.append(empty);
    }
  }

  function renderReview(result, {preserveHeader = false} = {}) {
    model = result;
    linkedCompany = result.company_ref;
    if (!meetingHeaderEdited) {
      for (const key of meetingHeaderFields) {
        const input = review.elements[key];
        const value = result.meeting_header[key];
        input.value = input.type === "datetime-local" ? value.slice(0, 19) : value;
      }
      updateMeetingDuration();
    }
    closeCompanyOptions();
    companyFeedback.textContent = "";
    companyInput.value = selectedCompanyName();
    groups = result.groups.map(group => ({
      ...group, sessions: group.sessions.map(session => ({...session,
        included: session.status === "in_meeting" || (result.participant_source === "csv_import" && !session.status),
      })),
    }));
    if (!preserveHeader) {
      signatures = result.signatures.map(signature => ({...signature}));
      for (const key of ["name", "address", "cep"]) review.elements["header_" + key].value = result.header[key];
      review.elements.remember_header.checked = false;
    }
    find("import-status").textContent = result.participant_source === "csv_import"
      ? `Fonte: CSV do Zoom. ${result.participant_records} registros lidos e ${groups.length} participantes na tabela.`
      : "";
    find("company").textContent = selectedCompanyName() || selection.meeting.topic;
    warning.hidden = result.company_status !== "unmatched";
    find("original-option").hidden = result.company_status !== "unmatched";
    originalConfirmation.checked = false;
    find("correlation-status").textContent = result.company_status === "original" ? "Nome original confirmado." : "";
    find("participant-search").value = "";
    renderParticipants();
    renderSignatures();
    renderHistory(result.history);
    updateReviewControls();
    if (dialog.open) dialog.close();
    list.hidden = true;
    review.hidden = false;
  }

  async function loadReview(id, signal) {
    let response;
    do {
      response = await request(root.dataset.preview + "/" + encodeURIComponent(id), {signal});
      if (response.status === 202) await wait(signal);
    } while (response.status === 202 && !signal.aborted);
    signal.throwIfAborted();
    return response.json();
  }

  async function extract(refresh = false) {
    if (extracting || exporting) return;
    extracting = true;
    setControls();
    const signal = AbortSignal.any([viewRequest.signal, AbortSignal.timeout(240000)]);
    const {account_alias, uuid} = selection.meeting;
    const refreshStatus = find("refresh-status");
    if (!refresh) refreshStatus.textContent = "";
    const message = refresh ? refreshStatus : find("extraction-status");
    message.textContent = "Carregando dados da reunião…";
    extractionForm.hidden = true;
    find("spinner").hidden = refresh;
    try {
      const response = await request(root.dataset.preview, {payload: {account_alias, uuid, refresh}, signal});
      const {job_id: id} = await response.json();
      const result = await loadReview(id, signal);
      jobId = id;
      renderReview(result);
      status.textContent = "";
      if (refresh) refreshStatus.textContent = "Dados atualizados.";
      if (!refresh) find("company").focus();
    } catch (error) {
      if (!viewRequest.signal.aborted) {
        message.textContent = error.message;
        if (!refresh) extractionForm.hidden = false;
      }
    } finally {
      extracting = false;
      find("spinner").hidden = true;
      setControls();
      if (refresh && !viewRequest.signal.aborted) find("refresh-data").focus();
    }
  }

  function selectMeeting(meeting, row) {
    if (extracting || dialog.open) return;
    viewRequest?.abort();
    viewRequest = new AbortController();
    selection = {meeting, row};
    meetingHeaderEdited = false;
    model = null;
    dialog.showModal();
    if (document.documentElement.hasAttribute("data-assembly-flow")) {
      dialog.scrollIntoView({block: "center"});
    }
    find("selected-topic").textContent = meeting.topic;
    extract();
  }

  async function changeCompany(payload) {
    if (extracting || exporting) return;
    extracting = true;
    closeCompanyOptions();
    companyFeedback.textContent = "";
    setControls();
    const signal = AbortSignal.any([viewRequest.signal, AbortSignal.timeout(60000)]);
    status.textContent = "Atualizando condomínio…";
    try {
      const response = await request(root.dataset.preview + "/" + jobId + "/condominium", {payload, signal});
      const {job_id: id} = await response.json();
      const result = await loadReview(id, signal);
      jobId = id;
      renderReview(result);
      status.textContent = "";
    } catch (error) {
      if (!viewRequest.signal.aborted) {
        status.textContent = "";
        companyFeedback.textContent = error.message;
        companyInput.value = selectedCompanyName();
        originalConfirmation.checked = false;
      }
    } finally {
      extracting = false;
      setControls();
      if (!viewRequest.signal.aborted) companyInput.focus();
    }
  }

  function selectedCompanyName() {
    return model?.company_header?.name || (model?.company_status === "automatic" ? model.header.name : "");
  }

  function closeCompanyOptions() {
    clearTimeout(companyTimer);
    companyRequest?.abort();
    companyOptions.replaceChildren();
    companyOptions.hidden = true;
    companyInput.setAttribute("aria-expanded", "false");
    companyInput.removeAttribute("aria-activedescendant");
    companyResults = [];
    activeCompanyIndex = -1;
  }

  function selectCompanyOption(index) {
    const company = companyResults[index];
    if (company) changeCompany({source: company.source, id: company.id});
  }

  function highlightCompanyOption(index) {
    activeCompanyIndex = index;
    for (const [position, option] of Array.from(companyOptions.children).entries()) {
      option.setAttribute("aria-selected", String(position === index));
    }
    const option = companyOptions.children[index];
    companyInput.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({block: "nearest"});
  }

  async function searchCompanies(query) {
    const controller = new AbortController();
    companyRequest = controller;
    const signal = AbortSignal.any([controller.signal, viewRequest.signal, AbortSignal.timeout(15000)]);
    const url = new URL(root.dataset.condominiums, location.href);
    url.searchParams.set("q", query);
    companyFeedback.textContent = "Buscando condomínios…";
    try {
      const {companies} = await (await request(url, {signal})).json();
      if (signal.aborted || companyInput.value.trim() !== query) return;
      companyResults = companies;
      companyOptions.replaceChildren(...companies.map((company, index) => {
        const option = document.createElement("li");
        option.id = "assembly-company-option-" + index;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        option.textContent = [company.name, company.code, company.registration, company.city, company.state,
          catalogNames[company.source]].filter(Boolean).join(" · ");
        option.addEventListener("mousedown", event => event.preventDefault());
        option.addEventListener("click", () => selectCompanyOption(index));
        return option;
      }));
      companyOptions.hidden = !companies.length;
      companyInput.setAttribute("aria-expanded", String(Boolean(companies.length)));
      companyFeedback.textContent = companies.length ? "" : "Nenhum condomínio encontrado.";
    } catch (error) {
      if (!controller.signal.aborted && !viewRequest.signal.aborted && companyInput.value.trim() === query) {
        companyFeedback.textContent = signal.aborted ? "A busca demorou. Tente novamente." : error.message;
      }
    }
  }

  companyInput.addEventListener("input", () => {
    closeCompanyOptions();
    companyFeedback.textContent = "";
    const query = companyInput.value.trim();
    if (query.length >= 2) companyTimer = setTimeout(() => searchCompanies(query), 250);
  });
  companyInput.addEventListener("blur", () => {
    closeCompanyOptions();
    companyInput.value = selectedCompanyName();
    companyFeedback.textContent = "";
  });
  companyInput.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeCompanyOptions();
      companyInput.value = selectedCompanyName();
      companyFeedback.textContent = "";
    } else if (event.key === "Enter") {
      event.preventDefault();
      selectCompanyOption(activeCompanyIndex);
    } else if (companyResults.length && ["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      const last = companyResults.length - 1;
      const next = event.key === "ArrowDown" ? (activeCompanyIndex + 1) % companyResults.length
        : activeCompanyIndex <= 0 ? last : activeCompanyIndex - 1;
      highlightCompanyOption(next);
    }
  });
  find("participant-search").addEventListener("input", () => filterParticipants());
  const participantsFile = find("participants-file");
  const importButton = find("import-participants");
  importButton.addEventListener("click", () => participantsFile.click());
  participantsFile.addEventListener("change", async () => {
    const file = participantsFile.files[0];
    participantsFile.value = "";
    if (!file || extracting || exporting || !jobId) return;
    const message = find("import-status");
    if (!/\.csv$/i.test(file.name) || !file.size || file.size > 10 * 1024 * 1024) {
      message.textContent = "Selecione um CSV não vazio de até 10 MiB.";
      return;
    }
    if (!window.confirm(`Substituir os participantes e suas edições em “${selection.meeting.topic}” pelos dados de “${file.name}”?`)) return;
    extracting = true;
    importButton.setAttribute("aria-busy", "true");
    setControls();
    message.textContent = "Importando participantes…";
    const signal = AbortSignal.any([viewRequest.signal, AbortSignal.timeout(60000)]);
    try {
      const url = root.dataset.preview + "/" + encodeURIComponent(jobId) + "/participants-csv";
      const {job_id: id} = await (await request(url, {csvFile: file, signal})).json();
      const result = await loadReview(id, signal);
      jobId = id;
      renderReview(result, {preserveHeader: true});
    } catch (error) {
      message.textContent = error.message;
    } finally {
      extracting = false;
      importButton.removeAttribute("aria-busy");
      setControls();
      importButton.focus();
    }
  });
  find("add-participant").addEventListener("click", () => {
    groups.push({id: nextManualId--, name: "", unit: "", sessions: [], manual: true});
    find("participant-search").value = "";
    renderParticipants();
    participantBody.lastElementChild?.querySelector('input[aria-label="Nome para o PDF"]')?.focus();
    updateReviewControls();
  });
  find("add-signature").addEventListener("click", () => {
    if (signatures.length >= 3) return;
    signatures.push({role: "", name: ""});
    renderSignatures();
    updateReviewControls();
  });
  originalConfirmation.addEventListener("change", () => {
    if (originalConfirmation.checked) changeCompany({use_original: true});
  });
  find("refresh-data").addEventListener("click", () => extract(true));
  find("lookup-address").addEventListener("click", async () => {
    if (!linkedCompany || extracting || exporting) return;
    const url = new URL(root.dataset.condominiums, location.href);
    for (const [key, value] of Object.entries(linkedCompany)) url.searchParams.set(key, value);
    try {
      const header = await (await request(url, {signal: viewRequest.signal})).json();
      review.elements.header_address.value = header.address;
      review.elements.header_cep.value = header.cep;
      updateReviewControls();
    } catch (error) {
      if (!viewRequest.signal.aborted) status.textContent = error.message;
    }
  });
  for (const key of ["header_name", "header_address", "header_cep"]) {
    review.elements[key].addEventListener("input", updateReviewControls);
  }
  find("back").addEventListener("click", () => {
    if (extracting || exporting) return;
    viewRequest.abort();
    closeCompanyOptions();
    updateReviewControls();
    review.hidden = true;
    list.hidden = false;
    selection.row.querySelector("button")?.focus();
    loadMeetings(page);
  });
  extractionForm.addEventListener("submit", event => { event.preventDefault(); extract(); });
  find("close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => { if (extracting) event.preventDefault(); });

  review.addEventListener("submit", async event => {
    event.preventDefault();
    if (!event.submitter?.matches("[data-export]") || event.submitter.disabled || exporting) return;
    const format = event.submitter.value;
    if (model.history.meeting.some(event => event.success && event.format === format)
      && !window.confirm("Já existe uma emissão deste formato para a reunião. Gerar novamente?")) return;
    const entries = groups.filter(includesParticipant).map(group => ({
      group_id: group.id,
      reorganized: group.id < 0,
      name: group.name, unit: group.unit, manual: Boolean(group.manual),
      catalog: group.appliedCatalog?.source ? group.appliedCatalog : undefined,
      session_ids: group.sessions.filter(session => session.included && !session.manual).map(session => session.id),
      manual_sessions: group.sessions.filter(session => session.included && session.manual)
        .map(session => ({join_time: session.start, leave_time: session.end, name: session.name})),
    }));
    if (format !== "csv" && (entries.some(entry => !entry.name.trim()) || signatures.some(signature => !signature.role.trim()))) {
      status.textContent = "Preencha os nomes dos participantes e os cargos das assinaturas.";
      return;
    }
    const header = Object.fromEntries(["name", "address", "cep"].map(key => [key, review.elements["header_" + key].value]));
    const payload = {job_id: jobId, entries, signatures, header,
      remember_header: review.elements.remember_header.checked};
    if (format === "pdf") payload.meeting_header = editedMeetingHeader();
    exporting = true;
    setControls();
    status.textContent = "Preparando arquivo…";
    try {
      const response = await request(root.dataset[format], {payload, signal: AbortSignal.any([viewRequest.signal, AbortSignal.timeout(60000)])});
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = (format === "pdf" ? "lista-de-presenca" : "participantes") + "-" + selection.meeting.meeting_id + "." + format;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      status.textContent = "Arquivo gerado. Confira os downloads do navegador.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      try {
        model.history = (await loadReview(jobId, viewRequest.signal)).history;
        renderHistory(model.history);
      } catch {
        // A mensagem da emissão continua disponível se a consulta do histórico falhar.
      }
      exporting = false;
      setControls();
    }
  });

  loadMeetings();
})();
