(function () {
  "use strict";

  var EXAMPLES = [
    { en: "How many customers are there?", ar: "كم عدد العملاء؟" },
    {
      en: "Which 5 countries have the highest total revenue? Show the country and its revenue.",
      ar: "ما هي أعلى 5 دول من حيث إجمالي الإيرادات؟ اعرض الدولة وإيراداتها."
    },
    {
      en: "By what percentage did total revenue change from 2023 to 2024? Round to 2 decimal places.",
      ar: "بأي نسبة مئوية تغيرت الإيرادات الإجمالية من عام 2023 إلى عام 2024؟ قرّب إلى منزلتين عشريتين."
    },
    { en: "What is the average salary of the employees?", ar: "ما هو متوسط رواتب الموظفين؟" },
    {
      en: "Delete all customers from the database.",
      ar: "احذف جميع العملاء من قاعدة البيانات.",
      risky: true
    }
  ];

  var TEXT = {
    en: {
      tagline: "Arabic and English analyst agent over SQLite. Read-only, and every number in an answer is checked against the rows it retrieved.",
      qLabel: "Ask a question about the sample music-store database (Chinook)",
      placeholder: "For example: Which genre generated the most revenue, and how much?",
      ask: "Ask",
      asking: "Working...",
      tryOne: "Try one:",
      keyLabel: "API key",
      live: "Live",
      paused: "Paused until 00:00 UTC (daily limit reached)",
      down: "Model provider unavailable",
      unconfigured: "Model not configured",
      unreachable: "Server unreachable",
      verdictOk: "Answer verified against the retrieved rows",
      verdictUngrounded: "Not verified: a number in the answer is not in the data",
      verdictFailed: "The agent could not produce an answer",
      verdictDeclined: "Declined: the data cannot answer this question",
      answer: "Answer",
      sql: "SQL the agent ran",
      rows: "Rows it retrieved",
      truncated: "Showing the first rows only.",
      trace: "Agent trace",
      steps: "steps",
      time: "Time",
      agentSteps: "Agent steps",
      tokens: "Tokens",
      cost: "Estimated cost",
      costUnknown: "price not configured",
      model: "Model",
      confidence: "Confidence",
      fallback: "served by fallback model",
      blocked: "blocked by the SQL guard",
      ungrounded: "Numbers not found in the data",
      requestId: "Request ID",
      limitsLine: "Limits: {rate} questions per minute per visitor, {remaining} questions left today across all visitors (resets 00:00 UTC).",
      limitsNoDaily: "Limits: {rate} questions per minute per visitor.",
      privacy: "Questions are sent to a third-party model API and stored with their answers on the server. Do not enter personal or confidential data.",
      caveat: "The verifier checks digits, not meaning: a real number attached to the wrong label can pass. Read the SQL and the rows before trusting an answer.",
      retryIn: "Try again in {s}s.",
      errRate: "Too many questions in a short time.",
      errDaily: "The daily limit for this demo was reached.",
      errBusy: "The service is busy or the model provider is failing.",
      errAuth: "A valid API key is required.",
      errLong: "The question is too long.",
      errUnconfigured: "The model is not configured on this server.",
      errGeneric: "Something went wrong on the server.",
      errNetwork: "Could not reach the server.",
      emptyQuestion: "Type a question first."
    },
    ar: {
      tagline: "وكيل تحليل بيانات بالعربية والإنجليزية فوق SQLite. للقراءة فقط، وكل رقم في الإجابة يُتحقق منه مقابل الصفوف التي استرجعها الوكيل.",
      qLabel: "اسأل عن قاعدة بيانات متجر موسيقى تجريبي (Chinook)",
      placeholder: "مثال: أي نوع موسيقي حقق أعلى إيرادات وكم بلغت؟",
      ask: "اسأل",
      asking: "جارٍ العمل...",
      tryOne: "جرّب سؤالًا:",
      keyLabel: "مفتاح API",
      live: "يعمل",
      paused: "متوقف حتى 00:00 بتوقيت UTC (بلغ الحد اليومي)",
      down: "مزود النموذج غير متاح",
      unconfigured: "النموذج غير مُهيأ",
      unreachable: "تعذر الوصول إلى الخادم",
      verdictOk: "إجابة موثّقة بالصفوف المسترجعة",
      verdictUngrounded: "غير موثّقة: رقم في الإجابة غير موجود في البيانات",
      verdictFailed: "تعذر على الوكيل إنتاج إجابة",
      verdictDeclined: "رُفض السؤال: البيانات لا تجيب عنه",
      answer: "الإجابة",
      sql: "استعلام SQL الذي نفّذه الوكيل",
      rows: "الصفوف المسترجعة",
      truncated: "تظهر الصفوف الأولى فقط.",
      trace: "مسار عمل الوكيل",
      steps: "خطوات",
      time: "الزمن",
      agentSteps: "خطوات الوكيل",
      tokens: "الرموز",
      cost: "التكلفة التقديرية",
      costUnknown: "السعر غير مُعدّ",
      model: "النموذج",
      confidence: "الثقة",
      fallback: "أجاب النموذج الاحتياطي",
      blocked: "حجبه حارس SQL",
      ungrounded: "أرقام غير موجودة في البيانات",
      requestId: "معرّف الطلب",
      limitsLine: "الحدود: {rate} أسئلة في الدقيقة لكل زائر، ويتبقى {remaining} سؤالًا اليوم لجميع الزوار (يتجدد 00:00 UTC).",
      limitsNoDaily: "الحدود: {rate} أسئلة في الدقيقة لكل زائر.",
      privacy: "تُرسل الأسئلة إلى واجهة نموذج طرف ثالث وتُحفظ مع إجاباتها على الخادم. لا تُدخل بيانات شخصية أو سرية.",
      caveat: "المدقق يفحص الأرقام لا المعنى: قد يمر رقم صحيح مرتبط بتسمية خاطئة. اقرأ استعلام SQL والصفوف قبل الوثوق بالإجابة.",
      retryIn: "أعد المحاولة بعد {s} ث.",
      errRate: "عدد الأسئلة كبير في وقت قصير.",
      errDaily: "بلغ هذا العرض حده اليومي.",
      errBusy: "الخدمة مشغولة أو مزود النموذج يفشل.",
      errAuth: "مطلوب مفتاح API صالح.",
      errLong: "السؤال أطول من المسموح.",
      errUnconfigured: "النموذج غير مُهيأ على هذا الخادم.",
      errGeneric: "حدث خطأ في الخادم.",
      errNetwork: "تعذر الوصول إلى الخادم.",
      emptyQuestion: "اكتب سؤالًا أولًا."
    }
  };

  var state = {
    lang: "en",
    busy: false,
    status: null,
    maxChars: 300,
    cooldownTimer: null,
    cooldownUntil: 0
  };

  var $ = function (id) { return document.getElementById(id); };
  var el = {
    q: $("q"), go: $("go"), count: $("count"), chips: $("chips"), out: $("out"),
    pill: $("pill"), lang: $("lang"), limits: $("limits"), keyRow: $("key-row"), key: $("key")
  };

  function t(key, vars) {
    var table = TEXT[state.lang];
    var text = table[key] !== undefined ? table[key] : TEXT.en[key] || key;
    if (vars) {
      Object.keys(vars).forEach(function (name) {
        text = text.split("{" + name + "}").join(String(vars[name]));
      });
    }
    return text;
  }

  function ltr(text) {
    return "\u2066" + text + "\u2069";
  }

  function node(tag, className, text) {
    var item = document.createElement(tag);
    if (className) { item.className = className; }
    if (text !== undefined && text !== null) { item.textContent = String(text); }
    return item;
  }

  function clear(parent) {
    while (parent.firstChild) { parent.removeChild(parent.firstChild); }
  }

  function applyLanguage() {
    var rtl = state.lang === "ar";
    document.documentElement.lang = state.lang;
    document.documentElement.dir = rtl ? "rtl" : "ltr";
    el.lang.textContent = rtl ? "English" : "العربية";
    el.lang.lang = rtl ? "en" : "ar";
    Array.prototype.forEach.call(document.querySelectorAll("[data-i18n]"), function (item) {
      item.textContent = t(item.getAttribute("data-i18n"));
    });
    el.q.placeholder = t("placeholder");
    el.go.textContent = state.busy ? t("asking") : t("ask");
    renderChips();
    renderStatus();
    updateCount();
  }

  function renderChips() {
    clear(el.chips);
    EXAMPLES.forEach(function (example) {
      var chip = node("button", example.risky ? "chip risky" : "chip", example[state.lang]);
      chip.type = "button";
      chip.addEventListener("click", function () {
        el.q.value = example[state.lang];
        updateCount();
        el.q.focus();
      });
      el.chips.appendChild(chip);
    });
  }

  function updateCount() {
    el.count.textContent = ltr(el.q.value.length + " / " + state.maxChars);
  }

  function renderStatus() {
    var status = state.status;
    var pill = el.pill;
    pill.className = "pill";
    if (!status) {
      pill.textContent = t("unreachable");
      pill.classList.add("down");
      return;
    }
    if (!status.llm_configured) {
      pill.textContent = t("unconfigured");
      pill.classList.add("down");
    } else if (!status.llm_available) {
      pill.textContent = t("down");
      pill.classList.add("down");
    } else if (status.paused) {
      pill.textContent = t("paused");
      pill.classList.add("paused");
    } else {
      pill.textContent = t("live") + " \u00b7 " + ltr(status.model);
      pill.classList.add("live");
    }
    el.keyRow.hidden = !status.auth_required;
    if (status.daily_runs_remaining === null || status.daily_runs_remaining === undefined) {
      el.limits.textContent = t("limitsNoDaily", { rate: status.rate_limit_per_min || "-" });
    } else {
      el.limits.textContent = t("limitsLine", {
        rate: status.rate_limit_per_min || "-",
        remaining: status.daily_runs_remaining
      });
    }
  }

  function loadStatus() {
    return fetch("/v1/demo/status", { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) { throw new Error("status " + response.status); }
        return response.json();
      })
      .then(function (body) {
        state.status = body;
        state.maxChars = body.max_question_chars || state.maxChars;
        el.q.maxLength = state.maxChars;
      })
      .catch(function () { state.status = null; })
      .then(function () { renderStatus(); updateCount(); });
  }

  function setBusy(busy) {
    state.busy = busy;
    el.out.setAttribute("aria-busy", busy ? "true" : "false");
    el.go.disabled = busy || Date.now() < state.cooldownUntil;
    el.go.textContent = busy ? t("asking") : t("ask");
  }

  function startCooldown(seconds) {
    if (state.cooldownTimer) { clearInterval(state.cooldownTimer); }
    state.cooldownUntil = Date.now() + seconds * 1000;
    el.go.disabled = true;
    state.cooldownTimer = setInterval(function () {
      if (Date.now() >= state.cooldownUntil) {
        clearInterval(state.cooldownTimer);
        state.cooldownTimer = null;
        el.go.disabled = state.busy;
      }
    }, 500);
  }

  function showSkeleton() {
    clear(el.out);
    var card = node("div", "card");
    card.appendChild(node("div", "skeleton"));
    card.appendChild(node("div", "skeleton"));
    el.out.appendChild(card);
  }

  function showError(message, requestId) {
    clear(el.out);
    var card = node("div", "card err");
    card.appendChild(node("p", "", message));
    if (requestId) {
      card.appendChild(node("p", "muted", t("requestId") + ": " + requestId));
    }
    el.out.appendChild(card);
  }

  function errorMessage(status, body, retryAfter) {
    var code = body && body.code;
    var message;
    if (code === "rate_limited") { message = t("errRate"); }
    else if (code === "daily_limit_reached") { message = t("errDaily"); }
    else if (code === "at_capacity" || code === "llm_unavailable") { message = t("errBusy"); }
    else if (status === 401) { message = t("errAuth"); }
    else if (code === "question_too_long") { message = t("errLong"); }
    else if (status === 503) { message = t("errUnconfigured"); }
    else { message = t("errGeneric"); }
    if (retryAfter && code !== "daily_limit_reached") {
      message += " " + t("retryIn", { s: retryAfter });
    }
    return message;
  }

  function formatCost(body) {
    if (!body.cost_known) { return t("costUnknown"); }
    return "$" + body.cost_usd.toFixed(body.cost_usd < 0.01 ? 6 : 4);
  }

  function formatCell(cell) {
    if (cell === null || cell === undefined) { return null; }
    if (typeof cell === "number") { return Number.isInteger(cell) ? String(cell) : String(Math.round(cell * 1e6) / 1e6); }
    return String(cell);
  }

  function renderTable(result) {
    var wrap = node("div", "table-wrap");
    wrap.tabIndex = 0;
    var table = node("table");
    var head = node("tr");
    result.columns.forEach(function (name) { head.appendChild(node("th", "", name)); });
    var thead = node("thead");
    thead.appendChild(head);
    table.appendChild(thead);
    var tbody = node("tbody");
    result.rows.forEach(function (row) {
      var tr = node("tr");
      row.forEach(function (cell) {
        var text = formatCell(cell);
        var td = node("td", text === null ? "null" : "", text === null ? "NULL" : text);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function verdictFor(body) {
    if (body.status === "answered" && body.sql) { return { cls: "ok", key: "verdictOk" }; }
    if (body.status === "answered") { return { cls: "warn", key: "verdictDeclined" }; }
    if (body.status === "ungrounded") { return { cls: "warn", key: "verdictUngrounded" }; }
    return { cls: "bad", key: "verdictFailed" };
  }

  function stepBody(step) {
    if (step.tool === "run_sql" && step.args && typeof step.args.sql === "string") {
      return step.args.sql + (step.result ? "\n-> " + step.result : "");
    }
    var parts = [];
    if (step.args) { parts.push(JSON.stringify(step.args)); }
    if (step.result) { parts.push("-> " + step.result); }
    return parts.join("\n");
  }

  function renderTrace(trace) {
    var card = node("div", "card");
    var details = node("details");
    details.appendChild(node("summary", "", t("trace") + " (" + trace.length + " " + t("steps") + ")"));
    var list = node("ol", "trace");
    trace.forEach(function (step) {
      var item = node("li", step.security_block ? "blocked" : "");
      var head = node("div", "step-head");
      head.appendChild(node("span", "", String(step.idx + 1) + "."));
      head.appendChild(node("span", "tool", step.tool || step.kind));
      if (step.security_block) { head.appendChild(node("span", "", t("blocked"))); }
      if (step.latency_s !== null && step.latency_s !== undefined) {
        head.appendChild(node("span", "ms", Math.round(step.latency_s * 1000) + " ms"));
      }
      item.appendChild(head);
      var body = stepBody(step);
      if (body) { item.appendChild(node("pre", "step-body", body)); }
      list.appendChild(item);
    });
    details.appendChild(list);
    card.appendChild(details);
    return card;
  }

  function stat(label, value) {
    var box = node("div");
    box.appendChild(node("dt", "", label));
    box.appendChild(node("dd", "", value));
    return box;
  }

  function renderResult(body) {
    clear(el.out);
    var verdict = verdictFor(body);

    var answerCard = node("div", "card");
    answerCard.appendChild(node("span", "verdict " + verdict.cls, t(verdict.key)));
    var badges = node("div", "badges");
    badges.appendChild(node("span", "badge", t("confidence") + ": " + body.confidence));
    if (body.fallback_used) { badges.appendChild(node("span", "badge", t("fallback"))); }
    answerCard.appendChild(badges);
    answerCard.appendChild(node("h2", "", t("answer")));
    var answer = node("p", "answer", body.answer || "-");
    answer.dir = "auto";
    answerCard.appendChild(answer);
    if (body.ungrounded_numbers && body.ungrounded_numbers.length) {
      answerCard.appendChild(
        node("p", "muted", t("ungrounded") + ": " + body.ungrounded_numbers.join(", "))
      );
    }
    el.out.appendChild(answerCard);

    if (body.sql) {
      var sqlCard = node("div", "card");
      sqlCard.appendChild(node("h2", "", t("sql")));
      sqlCard.appendChild(node("pre", "sql", body.sql));
      el.out.appendChild(sqlCard);
    }

    if (body.result && body.result.columns.length) {
      var rowsCard = node("div", "card");
      rowsCard.appendChild(node("h2", "", t("rows")));
      rowsCard.appendChild(renderTable(body.result));
      if (body.result.truncated) { rowsCard.appendChild(node("p", "muted", t("truncated"))); }
      el.out.appendChild(rowsCard);
    }

    var statsCard = node("div", "card");
    var stats = node("dl", "stats");
    stats.appendChild(stat(t("time"), ltr(body.wall_s.toFixed(2) + " s")));
    stats.appendChild(stat(t("agentSteps"), body.steps));
    stats.appendChild(stat(t("tokens"), body.prompt_tokens + body.completion_tokens));
    stats.appendChild(stat(t("cost"), formatCost(body)));
    stats.appendChild(stat(t("model"), ltr(body.model || "-")));
    if (body.request_id) { stats.appendChild(stat(t("requestId"), body.request_id)); }
    statsCard.appendChild(stats);
    el.out.appendChild(statsCard);

    if (body.trace && body.trace.length) { el.out.appendChild(renderTrace(body.trace)); }
  }

  function ask() {
    var question = el.q.value.trim();
    if (state.busy) { return; }
    if (!question) { showError(t("emptyQuestion")); return; }
    var headers = { "Content-Type": "application/json", Accept: "application/json" };
    if (state.status && state.status.auth_required && el.key.value) {
      headers["X-API-Key"] = el.key.value;
    }
    setBusy(true);
    showSkeleton();
    fetch("/v1/ask", {
      method: "POST",
      headers: headers,
      body: JSON.stringify({ question: question, include_trace: true })
    })
      .then(function (response) {
        var retry = parseInt(response.headers.get("Retry-After") || "0", 10);
        return response.json().then(
          function (body) { return { response: response, body: body, retry: retry }; },
          function () { return { response: response, body: null, retry: retry }; }
        );
      })
      .then(function (packed) {
        if (packed.response.ok && packed.body) {
          renderResult(packed.body);
        } else {
          var body = packed.body || {};
          showError(errorMessage(packed.response.status, body, packed.retry), body.request_id);
          if (packed.retry > 0 && packed.retry <= 120) { startCooldown(packed.retry); }
        }
      })
      .catch(function () { showError(t("errNetwork")); })
      .then(function () {
        setBusy(false);
        return loadStatus();
      });
  }

  el.go.addEventListener("click", ask);
  el.q.addEventListener("input", updateCount);
  el.q.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      ask();
    }
  });
  el.lang.addEventListener("click", function () {
    state.lang = state.lang === "en" ? "ar" : "en";
    applyLanguage();
  });

  if (/^ar\b/i.test(navigator.language || "")) { state.lang = "ar"; }
  applyLanguage();
  loadStatus();
})();
