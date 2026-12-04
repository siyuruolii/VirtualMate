(function () {
  "use strict";

  var dataEl = document.getElementById("eval-data");
  var data = JSON.parse(dataEl ? dataEl.textContent : "{}");
  var root = document.getElementById("app-root");
  var activeFilter = "all";
  var searchQuery = "";
  var TAXONOMY_TAGS = [
    "memory_miss",
    "say_vs_do",
    "hallucination",
    "ooc_persona",
    "tool_error",
    "safety_boundary",
    "compaction_loss",
    "incomplete_answer",
    "other",
  ];
  var VERDICT_CHOICES = [
    { key: "pass", label: "pass", score: 1.0, cls: "v-pass" },
    { key: "partial", label: "partial", score: 0.5, cls: "v-partial" },
    { key: "fail", label: "fail", score: 0.0, cls: "v-fail" },
    { key: "unknown", label: "unsure", score: null, cls: "v-unknown" },
  ];

  function getStorageKey() {
    if (data.kind === "report" && data.report && data.report.meta) {
      var m = data.report.meta;
      return (
        "vm_eval_reviews_v2:" +
        (m.suite || "") +
        ":" +
        (m.variant || "") +
        ":" +
        (m.recorded_at || "")
      );
    }
    return "vm_eval_reviews_v2:diff";
  }

  function loadReviewState() {
    var fallback = { blindMode: false, reviewer: "", items: {} };
    try {
      if (typeof localStorage === "undefined") {
        return fallback;
      }
      var raw = localStorage.getItem(getStorageKey());
      if (!raw) {
        return fallback;
      }
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") {
        return fallback;
      }
      return {
        blindMode: Boolean(parsed.blindMode),
        reviewer: typeof parsed.reviewer === "string" ? parsed.reviewer : "",
        items:
          parsed.items && typeof parsed.items === "object" ? parsed.items : {},
      };
    } catch {
      return fallback;
    }
  }

  var reviewState = loadReviewState();

  function saveReviewState() {
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem(getStorageKey(), JSON.stringify(reviewState));
      }
    } catch {
      // Ignore storage quota or restricted context errors
    }
  }

  function makeBlindId(index) {
    var num = String(index + 1);
    while (num.length < 3) {
      num = "0" + num;
    }
    return "BLIND-" + num;
  }

  function makeReviewItemKey(caseId, repeatIndex) {
    return caseId + "::" + String(repeatIndex || 1);
  }

  function scoreForVerdict(verdict) {
    if (verdict === "pass") {
      return 1.0;
    }
    if (verdict === "partial") {
      return 0.5;
    }
    if (verdict === "fail") {
      return 0.0;
    }
    return null;
  }

  function buildHumanReviewFilePayload() {
    var meta = data.report && data.report.meta ? data.report.meta : {};
    var annotations = [];
    var cases = data.report && data.report.cases ? data.report.cases : [];
    cases.forEach(function (c, idx) {
      var blindId = makeBlindId(idx);
      var trialReps =
        c.trials && c.trials.length > 0
          ? c.trials.map(function (t) {
              return t.repeat_index || 1;
            })
          : [1];
      trialReps.forEach(function (rep) {
        var key = makeReviewItemKey(c.case_id, rep);
        var entry = reviewState.items[key];
        if (!entry || !entry.verdict) {
          return;
        }
        var dimVerdicts = {};
        var dimScores = {};
        if (entry.dimension_verdicts) {
          Object.keys(entry.dimension_verdicts).forEach(function (dim) {
            var dv = entry.dimension_verdicts[dim];
            if (dv) {
              dimVerdicts[dim] = dv;
              var ds = scoreForVerdict(dv);
              if (ds !== null) {
                dimScores[dim] = ds;
              }
            }
          });
        }
        var tagsPrefix =
          entry.tags && entry.tags.length > 0
            ? "[tags: " + entry.tags.join(", ") + "]"
            : "";
        var rawNote = entry.notes ? entry.notes.trim() : "";
        var combinedNotes =
          tagsPrefix && rawNote
            ? tagsPrefix + " " + rawNote
            : tagsPrefix || rawNote || null;
        annotations.push({
          case_id: c.case_id,
          repeat_index: rep,
          blind_id: entry.blind_id || blindId,
          verdict: entry.verdict,
          score: scoreForVerdict(entry.verdict),
          dimension_verdicts: dimVerdicts,
          dimension_scores: dimScores,
          notes: combinedNotes,
          reviewer: reviewState.reviewer.trim() || null,
          annotated_at: entry.annotated_at || new Date().toISOString(),
        });
      });
    });
    return {
      schema_version: 2,
      run_variant: meta.variant || null,
      recorded_at: new Date().toISOString(),
      blinded: Boolean(reviewState.blindMode),
      annotations: annotations,
    };
  }

  function downloadReviewsJson(statusEl) {
    var payload = buildHumanReviewFilePayload();
    var jsonText = JSON.stringify(payload, null, 2) + "\n";
    try {
      var blob = new Blob([jsonText], { type: "application/json" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "human_reviews.json";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      if (statusEl) {
        statusEl.textContent =
          "Exported " + payload.annotations.length + " review(s)";
      }
    } catch {
      if (statusEl) {
        statusEl.textContent =
          "Export ready (" + payload.annotations.length + " reviews)";
      }
    }
    return payload;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function fmtNum(val, digits) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    return Number(val).toFixed(digits === undefined ? 1 : digits);
  }

  function fmtTok(val) {
    if (!isFiniteNum(val)) {
      return "-";
    }
    var n = Math.round(Number(val));
    if (Math.abs(n) >= 1000) {
      return (n / 1000).toFixed(1) + "k";
    }
    return String(n);
  }

  function fmtSignedTok(val) {
    if (!isFiniteNum(val)) {
      return "-";
    }
    var n = Math.round(Number(val));
    var prefix = n > 0 ? "+" : "";
    if (Math.abs(n) >= 1000) {
      return prefix + (n / 1000).toFixed(1) + "k";
    }
    return prefix + String(n);
  }

  function fmtPct(val) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    return (Number(val) * 100).toFixed(1) + "%";
  }

  function fmtDeltaPct(val) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    var pct = (Number(val) * 100).toFixed(1);
    return (Number(val) > 0 ? "+" : "") + pct + "%";
  }

  function fmtDeltaNum(val, digits) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    var num = Number(val);
    return (
      (num > 0 ? "+" : "") + num.toFixed(digits === undefined ? 1 : digits)
    );
  }

  function lookupK(mapObj, repeats) {
    if (!mapObj) {
      return null;
    }
    var key = String(repeats);
    if (Object.prototype.hasOwnProperty.call(mapObj, key)) {
      return mapObj[key];
    }
    var keys = Object.keys(mapObj).filter(function (k) {
      return /^\d+$/.test(k);
    });
    keys.sort(function (a, b) {
      return Number(a) - Number(b);
    });
    if (keys.length > 0) {
      return mapObj[keys[keys.length - 1]];
    }
    return Object.prototype.hasOwnProperty.call(mapObj, "1")
      ? mapObj["1"]
      : null;
  }

  function createBadge(text, kind) {
    return el("span", "badge badge-" + (kind || "suite"), text);
  }

  function buildMetaPill(label, value) {
    return el(
      "span",
      "meta-pill",
      label +
        ": " +
        (value === null || value === undefined ? "-" : String(value)),
    );
  }

  function renderHeader() {
    var header = el("header", "page-header");
    if (data.kind === "diff") {
      var diff = data.diff;
      header.appendChild(
        el(
          "h1",
          "",
          "Eval Comparison: " + diff.before.suite + " -> " + diff.after.suite,
        ),
      );
      var rowBefore = el("div", "meta-row");
      var beforeVarPill = buildMetaPill("before.variant", diff.before.variant);
      beforeVarPill.classList.add("blind-hide-identity");
      rowBefore.appendChild(beforeVarPill);
      var beforeShaPill = buildMetaPill("before.sha", diff.before.git_sha);
      beforeShaPill.classList.add("blind-hide-identity");
      rowBefore.appendChild(beforeShaPill);
      rowBefore.appendChild(buildMetaPill("before.mode", diff.before.mode));
      var beforeModelPill = buildMetaPill(
        "before.model",
        diff.before.requested_model,
      );
      beforeModelPill.classList.add("blind-hide-identity");
      rowBefore.appendChild(beforeModelPill);
      rowBefore.appendChild(
        buildMetaPill("before.repeats", diff.before.repeats),
      );
      header.appendChild(rowBefore);
      var rowAfter = el("div", "meta-row");
      rowAfter.style.marginTop = "6px";
      var afterVarPill = buildMetaPill("after.variant", diff.after.variant);
      afterVarPill.classList.add("blind-hide-identity");
      rowAfter.appendChild(afterVarPill);
      var afterShaPill = buildMetaPill("after.sha", diff.after.git_sha);
      afterShaPill.classList.add("blind-hide-identity");
      rowAfter.appendChild(afterShaPill);
      rowAfter.appendChild(buildMetaPill("after.mode", diff.after.mode));
      var afterModelPill = buildMetaPill(
        "after.model",
        diff.after.requested_model,
      );
      afterModelPill.classList.add("blind-hide-identity");
      rowAfter.appendChild(afterModelPill);
      rowAfter.appendChild(buildMetaPill("after.repeats", diff.after.repeats));
      rowAfter.appendChild(buildMetaPill("recorded_at", diff.recorded_at));
      header.appendChild(rowAfter);
      return header;
    }

    var meta = data.report.meta;
    header.appendChild(
      el("h1", "", "Evaluation Report: " + meta.suite + " (" + meta.mode + ")"),
    );
    var row = el("div", "meta-row");
    row.appendChild(buildMetaPill("track", data.report.track || "regression"));
    var modelPill = buildMetaPill("model", meta.requested_model);
    modelPill.classList.add("blind-hide-identity");
    row.appendChild(modelPill);
    var variantPill = buildMetaPill("variant", meta.variant);
    variantPill.classList.add("blind-hide-identity");
    row.appendChild(variantPill);
    var shaPill = buildMetaPill(
      "git_sha",
      meta.git_sha + (meta.git_dirty ? "-dirty" : ""),
    );
    shaPill.classList.add("blind-hide-identity");
    row.appendChild(shaPill);
    row.appendChild(buildMetaPill("repeats", meta.repeats));
    row.appendChild(buildMetaPill("capture_content", meta.capture_content));
    row.appendChild(buildMetaPill("human_review", data.report.human_review));
    if (data.report.grading_meta && data.report.grading_meta.judge_model) {
      var judgePill = buildMetaPill(
        "judge_model",
        data.report.grading_meta.judge_model,
      );
      judgePill.classList.add("blind-hide-identity");
      row.appendChild(judgePill);
    }
    row.appendChild(buildMetaPill("recorded_at", meta.recorded_at));
    header.appendChild(row);
    return header;
  }

  function addKpiCard(grid, label, value, sub, extraClass) {
    var card = el("div", extraClass ? "kpi-card " + extraClass : "kpi-card");
    card.appendChild(el("div", "kpi-label", label));
    card.appendChild(el("div", "kpi-value", value));
    if (sub) {
      card.appendChild(el("div", "kpi-sub", sub));
    }
    grid.appendChild(card);
    return card;
  }

  function renderKpis() {
    var grid = el("section", "kpi-grid");
    if (data.kind === "diff") {
      var diff = data.diff;
      var beforeLat = [];
      var afterLat = [];
      var beforeTok = [];
      var afterTok = [];
      var beforeErr = 0;
      var afterErr = 0;
      var beforeMaxReq = 0;
      var afterMaxReq = 0;
      var beforeToolErr = 0;
      var afterToolErr = 0;
      diff.cases.forEach(function (c) {
        if (c.before_median_elapsed_ms !== null) {
          beforeLat.push(c.before_median_elapsed_ms);
        }
        if (c.after_median_elapsed_ms !== null) {
          afterLat.push(c.after_median_elapsed_ms);
        }
        if (c.before_median_input_tokens !== null) {
          beforeTok.push(c.before_median_input_tokens);
        }
        if (c.after_median_input_tokens !== null) {
          afterTok.push(c.after_median_input_tokens);
        }
        beforeErr += c.before_error_count || 0;
        afterErr += c.after_error_count || 0;
        beforeMaxReq += c.before_max_requests_count || 0;
        afterMaxReq += c.after_max_requests_count || 0;
        beforeToolErr += c.before_tool_error_count || 0;
        afterToolErr += c.after_tool_error_count || 0;
      });
      var medBeforeLat = median(beforeLat);
      var medAfterLat = median(afterLat);
      var latDelta =
        medBeforeLat !== null && medAfterLat !== null
          ? medAfterLat - medBeforeLat
          : null;
      var medBeforeTok = median(beforeTok);
      var medAfterTok = median(afterTok);
      var tokDelta =
        medBeforeTok !== null && medAfterTok !== null
          ? medAfterTok - medBeforeTok
          : null;

      addKpiCard(
        grid,
        "Pass Rate",
        fmtPct(diff.after_pass_rate) +
          " (" +
          fmtDeltaPct(diff.pass_rate_delta) +
          ")",
        "before=" +
          fmtPct(diff.before_pass_rate) +
          " -> after=" +
          fmtPct(diff.after_pass_rate),
      );
      addKpiCard(
        grid,
        "Case Diff Counts",
        "+" +
          diff.improved_count +
          " / -" +
          diff.regressed_count +
          " / =" +
          diff.unchanged_count,
        "added=" + diff.added_count + ", removed=" + diff.removed_count,
      );
      addKpiCard(
        grid,
        "Median Latency & Tokens",
        fmtNum(medAfterLat, 1) + " ms (" + fmtDeltaNum(latDelta, 1) + ")",
        "in_tok=" +
          fmtNum(medAfterTok, 0) +
          " (" +
          fmtDeltaNum(tokDelta, 0) +
          ")",
      );
      addKpiCard(
        grid,
        "Errors / Max Requests",
        afterErr + " / " + afterMaxReq,
        "before=" +
          beforeErr +
          "/" +
          beforeMaxReq +
          ", tool_err=" +
          beforeToolErr +
          "->" +
          afterToolErr,
      );
      if (
        isFiniteNum(diff.before_mean_score) ||
        isFiniteNum(diff.after_mean_score) ||
        diff.before_unknown_count > 0 ||
        diff.after_unknown_count > 0
      ) {
        addKpiCard(
          grid,
          "Mean Score & Unknown",
          fmtNum(diff.after_mean_score, 3) +
            " (" +
            fmtDeltaNum(diff.score_delta, 3) +
            ")",
          "before=" +
            fmtNum(diff.before_mean_score, 3) +
            ", unknown=" +
            (diff.before_unknown_count || 0) +
            "->" +
            (diff.after_unknown_count || 0),
        );
      }
      return grid;
    }

    var report = data.report;
    var activeCases = report.cases.filter(function (c) {
      return c.status !== "skipped";
    });
    var passAt1Vals = activeCases
      .map(function (c) {
        return c.pass_at_k["1"];
      })
      .filter(isFiniteNum);
    var passAtKVals = activeCases
      .map(function (c) {
        return lookupK(c.pass_at_k, c.repeats);
      })
      .filter(isFiniteNum);
    var passPowKVals = activeCases
      .map(function (c) {
        return lookupK(c.pass_pow_k, c.repeats);
      })
      .filter(isFiniteNum);
    var latVals = activeCases
      .map(function (c) {
        return c.elapsed_ms ? c.elapsed_ms.median : null;
      })
      .filter(isFiniteNum);
    var tokVals = activeCases
      .map(function (c) {
        return c.input_tokens ? c.input_tokens.median : null;
      })
      .filter(isFiniteNum);

    addKpiCard(
      grid,
      "Pass Rate",
      fmtPct(report.pass_rate),
      report.passed_cases +
        " passed, " +
        report.failed_cases +
        " failed, " +
        report.skipped_cases +
        " skipped",
      "blind-hide-auto",
    );
    addKpiCard(
      grid,
      "pass@k / pass^k",
      fmtNum(mean(passAtKVals), 3) + " / " + fmtNum(mean(passPowKVals), 3),
      "mean pass@1=" +
        fmtNum(mean(passAt1Vals), 3) +
        " across " +
        activeCases.length +
        " cases",
      "blind-hide-auto",
    );
    addKpiCard(
      grid,
      "Median Latency & Tokens",
      fmtNum(median(latVals), 1) + " ms",
      "median input_tokens=" + fmtNum(median(tokVals), 0),
    );
    addKpiCard(
      grid,
      "Errors & Limits",
      report.error_count + " err / " + report.max_requests_count + " max_req",
      "cancelled=" +
        report.cancelled_count +
        ", tool_errors=" +
        report.tool_error_count,
    );
    if (
      isFiniteNum(report.mean_score) ||
      (report.unknown_grader_count && report.unknown_grader_count > 0) ||
      (report.ungraded_cases && report.ungraded_cases > 0)
    ) {
      var scoreCard = el("div", "kpi-card blind-hide-auto");
      scoreCard.appendChild(
        el(
          "div",
          "kpi-label",
          "Mean Score & Unknowns (" + (report.track || "regression") + ")",
        ),
      );
      scoreCard.appendChild(
        el(
          "div",
          "kpi-value",
          isFiniteNum(report.mean_score) ? fmtNum(report.mean_score, 3) : "-",
        ),
      );
      scoreCard.appendChild(
        el(
          "div",
          "kpi-sub",
          "unknown=" +
            (report.unknown_grader_count || 0) +
            ", ungraded=" +
            (report.ungraded_cases || 0),
        ),
      );
      grid.appendChild(scoreCard);
    }
    return grid;
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function median(arr) {
    if (!arr || arr.length === 0) {
      return null;
    }
    var sorted = arr.slice().sort(function (a, b) {
      return a - b;
    });
    var mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 === 1
      ? sorted[mid]
      : (sorted[mid - 1] + sorted[mid]) / 2;
  }

  function mean(arr) {
    if (!arr || arr.length === 0) {
      return null;
    }
    var sum = arr.reduce(function (acc, item) {
      return acc + item;
    }, 0);
    return sum / arr.length;
  }

  function getSpanDeltaSummary(span) {
    var attrs = span.attributes || {};
    if (span.operation === "context") {
      var beforeCtx = attrs.before_estimated_tokens;
      var afterCtx = attrs.after_estimated_tokens;
      var newPruned = isFiniteNum(attrs.newly_pruned_count)
        ? attrs.newly_pruned_count
        : 0;
      var replayed = isFiniteNum(attrs.replayed_pruned_count)
        ? attrs.replayed_pruned_count
        : 0;
      if (isFiniteNum(beforeCtx) && isFiniteNum(afterCtx)) {
        if (afterCtx !== beforeCtx) {
          var text =
            "ctx " +
            fmtTok(beforeCtx) +
            " -> " +
            fmtTok(afterCtx) +
            " (" +
            fmtSignedTok(afterCtx - beforeCtx) +
            ")";
          if (newPruned > 0) {
            text += " | pruned +" + newPruned;
          }
          return {
            text: text,
            cls: afterCtx < beforeCtx ? "delta-down" : "delta-up",
          };
        }
        if (replayed > 0) {
          return {
            text: "ctx " + fmtTok(afterCtx) + " | replayed " + replayed,
            cls: "delta-down",
          };
        }
        if (isFiniteNum(attrs.high_watermark_tokens)) {
          return {
            text:
              "ctx " +
              fmtTok(afterCtx) +
              " / hw " +
              fmtTok(attrs.high_watermark_tokens),
            cls: "",
          };
        }
        return { text: "ctx " + fmtTok(afterCtx), cls: "" };
      }
      if (span.context_budget) {
        var prunedCnt = span.context_budget.pruned_tool_result_count || 0;
        return {
          text:
            "ctx " +
            fmtTok(span.context_budget.estimated_input_tokens) +
            (prunedCnt > 0 ? " | pruned " + prunedCnt : ""),
          cls: prunedCnt > 0 ? "delta-down" : "",
        };
      }
      return null;
    }
    if (span.operation === "chat") {
      var parts = [];
      if (isFiniteNum(span.input_tokens) || isFiniteNum(span.output_tokens)) {
        parts.push(
          "tok " +
            (isFiniteNum(span.input_tokens) ? span.input_tokens : "-") +
            "/" +
            (isFiniteNum(span.output_tokens) ? span.output_tokens : "-"),
        );
      }
      if (
        isFiniteNum(attrs.before_estimated_tokens) &&
        isFiniteNum(attrs.after_estimated_tokens)
      ) {
        var dTok = attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        parts.push(
          "ctx " +
            fmtTok(attrs.before_estimated_tokens) +
            " -> " +
            fmtTok(attrs.after_estimated_tokens) +
            " (" +
            fmtSignedTok(dTok) +
            ")",
        );
      } else if (span.context_budget) {
        parts.push("est " + fmtTok(span.context_budget.estimated_input_tokens));
      }
      return parts.length > 0 ? { text: parts.join(" | "), cls: "" } : null;
    }
    if (span.operation === "execute_tool") {
      if (attrs.skipped) {
        return {
          text: "skipped (" + fmtTok(attrs.result_chars || 0) + " ch)",
          cls: "delta-warn",
        };
      }
      if (
        isFiniteNum(attrs.delta_estimated_tokens) &&
        isFiniteNum(attrs.result_chars)
      ) {
        return {
          text:
            fmtSignedTok(attrs.delta_estimated_tokens) +
            " tok (+" +
            fmtTok(attrs.result_chars) +
            " ch)",
          cls: attrs.delta_estimated_tokens > 0 ? "delta-up" : "",
        };
      }
      if (span.tool_is_error) {
        return { text: "tool_error", cls: "delta-warn" };
      }
      return null;
    }
    if (
      span.operation === "persistence" ||
      span.operation === "user_persistence"
    ) {
      var kind = attrs.persistence_kind || span.operation;
      var cnt = isFiniteNum(attrs.saved_count) ? attrs.saved_count : 0;
      return {
        text: kind + (cnt > 0 ? " (" + cnt + ")" : ""),
        cls: kind === "tool_result_pruned" ? "delta-down" : "",
      };
    }
    return null;
  }

  function buildSpanStateBanner(span) {
    var attrs = span.attributes || {};
    var lines = [];
    if (
      span.operation === "context" &&
      isFiniteNum(attrs.before_estimated_tokens) &&
      isFiniteNum(attrs.after_estimated_tokens)
    ) {
      var deltaCtx =
        attrs.after_estimated_tokens - attrs.before_estimated_tokens;
      var line =
        "Context Transition: " +
        attrs.before_estimated_tokens +
        " -> " +
        attrs.after_estimated_tokens +
        " tokens (" +
        (deltaCtx >= 0 ? "+" : "") +
        deltaCtx +
        ")";
      if (
        isFiniteNum(attrs.raw_estimated_tokens) &&
        attrs.raw_estimated_tokens !== attrs.before_estimated_tokens
      ) {
        line += " | raw=" + attrs.raw_estimated_tokens;
      }
      lines.push(line);
      var meta = [];
      if (isFiniteNum(attrs.effective_trigger_tokens)) {
        meta.push(
          "trigger=" +
            attrs.effective_trigger_tokens +
            (attrs.trigger_source ? " (" + attrs.trigger_source + ")" : ""),
        );
      }
      if (
        isFiniteNum(attrs.low_watermark_tokens) &&
        isFiniteNum(attrs.high_watermark_tokens)
      ) {
        meta.push(
          "watermark=" +
            attrs.low_watermark_tokens +
            ".." +
            attrs.high_watermark_tokens,
        );
      }
      if (
        isFiniteNum(attrs.replayed_pruned_count) ||
        isFiniteNum(attrs.newly_pruned_count)
      ) {
        meta.push(
          "pruned: replayed=" +
            (attrs.replayed_pruned_count || 0) +
            ", new=" +
            (attrs.newly_pruned_count || 0) +
            (isFiniteNum(attrs.newly_pruned_chars) &&
            attrs.newly_pruned_chars > 0
              ? " (-" + attrs.newly_pruned_chars + " chars)"
              : ""),
        );
      }
      if (meta.length > 0) {
        lines.push(meta.join(" | "));
      }
    } else if (span.operation === "chat") {
      var chatParts = [];
      if (isFiniteNum(span.input_tokens) || isFiniteNum(span.output_tokens)) {
        chatParts.push(
          "Provider Usage: in=" +
            (isFiniteNum(span.input_tokens) ? span.input_tokens : "-") +
            ", out=" +
            (isFiniteNum(span.output_tokens) ? span.output_tokens : "-"),
        );
      }
      if (
        isFiniteNum(attrs.before_estimated_tokens) &&
        isFiniteNum(attrs.after_estimated_tokens)
      ) {
        var dChat =
          attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        chatParts.push(
          "After Reply Ctx: " +
            attrs.before_estimated_tokens +
            " -> " +
            attrs.after_estimated_tokens +
            " (" +
            (dChat >= 0 ? "+" : "") +
            dChat +
            " tok, +" +
            (attrs.history_delta_chars || 0) +
            " ch)",
        );
      }
      if (chatParts.length > 0) {
        lines.push(chatParts.join(" | "));
      }
    } else if (
      span.operation === "execute_tool" &&
      isFiniteNum(attrs.result_chars)
    ) {
      var toolLine = "Tool Output: " + attrs.result_chars + " chars";
      if (
        isFiniteNum(attrs.before_estimated_tokens) &&
        isFiniteNum(attrs.after_estimated_tokens)
      ) {
        var dTool =
          attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        toolLine +=
          " | Ctx: " +
          attrs.before_estimated_tokens +
          " -> " +
          attrs.after_estimated_tokens +
          " (" +
          (dTool >= 0 ? "+" : "") +
          dTool +
          " tok)";
      }
      lines.push(toolLine);
    }
    if (lines.length === 0) {
      return null;
    }
    return el("div", "state-banner", lines.join("\n"));
  }

  function renderCompositionBar(budget) {
    if (!budget) {
      return null;
    }
    var inst = Number(budget.instructions_chars || 0);
    var tools = Number(budget.tool_definitions_chars || 0);
    var hist = Number(budget.history_chars || 0);
    var total = Math.max(1, inst + tools + hist);
    var instPct = (inst / total) * 100;
    var toolsPct = (tools / total) * 100;
    var histPct = (hist / total) * 100;

    var wrap = el("div", "comp-bar-wrap");
    var bar = el("div", "comp-bar");
    if (inst > 0) {
      var s1 = el("div", "comp-seg comp-seg-inst");
      s1.style.width = instPct.toFixed(1) + "%";
      s1.title = "Instructions: " + inst + " chars";
      bar.appendChild(s1);
    }
    if (tools > 0) {
      var s2 = el("div", "comp-seg comp-seg-tools");
      s2.style.width = toolsPct.toFixed(1) + "%";
      s2.title = "Tool Definitions: " + tools + " chars";
      bar.appendChild(s2);
    }
    if (hist > 0) {
      var s3 = el("div", "comp-seg comp-seg-hist");
      s3.style.width = histPct.toFixed(1) + "%";
      s3.title = "History: " + hist + " chars";
      bar.appendChild(s3);
    }
    wrap.appendChild(bar);
    var memNote =
      budget.memory_chars > 0 ? ", mem " + budget.memory_chars + " ch" : "";
    wrap.appendChild(
      el(
        "div",
        "comp-legend",
        "Composition (" +
          total +
          " chars): Instructions " +
          instPct.toFixed(0) +
          "% (" +
          inst +
          " ch" +
          memNote +
          ")" +
          " | Tools " +
          toolsPct.toFixed(0) +
          "% (" +
          tools +
          " ch)" +
          " | History " +
          histPct.toFixed(0) +
          "% (" +
          hist +
          " ch)",
      ),
    );
    return wrap;
  }

  function buildContextTrajectory(traceRecords) {
    var sorted = (traceRecords || []).slice().sort(function (a, b) {
      return (a.round_index || 0) - (b.round_index || 0);
    });
    var points = [];
    var highWm = null;
    var lowWm = null;
    sorted.forEach(function (rec) {
      var rIdx = rec.round_index || 1;
      var spans = (rec.trace.spans || []).slice().sort(function (a, b) {
        return a.sequence - b.sequence;
      });
      var lastChat = null;
      spans.forEach(function (sp) {
        var attrs = sp.attributes || {};
        if (sp.operation === "context") {
          if (isFiniteNum(attrs.high_watermark_tokens)) {
            highWm = attrs.high_watermark_tokens;
          }
          if (isFiniteNum(attrs.low_watermark_tokens)) {
            lowWm = attrs.low_watermark_tokens;
          }
          if (
            isFiniteNum(attrs.before_estimated_tokens) &&
            isFiniteNum(attrs.after_estimated_tokens) &&
            attrs.after_estimated_tokens !== attrs.before_estimated_tokens
          ) {
            points.push({
              label: "R" + rIdx + " pre-prune",
              est: attrs.before_estimated_tokens,
              real: null,
              kind: "pre_prune",
              prunedCount: 0,
              delta: 0,
            });
            points.push({
              label: "R" + rIdx + " pruned",
              est: attrs.after_estimated_tokens,
              real: null,
              kind: "pruned",
              prunedCount: attrs.newly_pruned_count || 0,
              delta:
                attrs.after_estimated_tokens - attrs.before_estimated_tokens,
            });
          } else if (sp.context_budget) {
            points.push({
              label: "R" + rIdx + " ctx",
              est: sp.context_budget.estimated_input_tokens,
              real: null,
              kind: "context",
              prunedCount: 0,
              delta: 0,
            });
          }
        } else if (sp.operation === "chat") {
          lastChat = sp;
          var estChat = sp.context_budget
            ? sp.context_budget.estimated_input_tokens
            : null;
          if (isFiniteNum(estChat) || isFiniteNum(sp.input_tokens)) {
            points.push({
              label: "R" + rIdx + ".c" + (sp.round_number || 1),
              est: estChat,
              real: isFiniteNum(sp.input_tokens) ? sp.input_tokens : null,
              outTok: isFiniteNum(sp.output_tokens) ? sp.output_tokens : null,
              kind: "chat",
              prunedCount: 0,
              delta: 0,
            });
          }
        } else if (sp.operation === "execute_tool") {
          if (isFiniteNum(attrs.after_estimated_tokens)) {
            points.push({
              label: "R" + rIdx + " " + (sp.tool_name || "tool"),
              est: attrs.after_estimated_tokens,
              real: null,
              kind: "tool",
              prunedCount: 0,
              delta: isFiniteNum(attrs.delta_estimated_tokens)
                ? attrs.delta_estimated_tokens
                : 0,
            });
          }
        }
      });
      if (
        lastChat &&
        lastChat.attributes &&
        isFiniteNum(lastChat.attributes.after_estimated_tokens) &&
        isFiniteNum(lastChat.attributes.history_delta_tokens) &&
        lastChat.attributes.history_delta_tokens !== 0
      ) {
        points.push({
          label: "R" + rIdx + " end",
          est: lastChat.attributes.after_estimated_tokens,
          real: null,
          kind: "chat_end",
          prunedCount: 0,
          delta: lastChat.attributes.history_delta_tokens,
        });
      }
    });
    return { points: points, highWm: highWm, lowWm: lowWm };
  }

  function renderContextChart(traceRecords, titleLabel) {
    var traj = buildContextTrajectory(traceRecords);
    var points = traj.points;
    if (points.length < 2) {
      return null;
    }
    var panel = el("div", "chart-panel");
    var hdr = el("div", "chart-header");
    hdr.appendChild(
      el("span", "", titleLabel || "Context Window Trajectory (tokens)"),
    );
    var statsParts = [points.length + " checkpoints"];
    if (isFiniteNum(traj.highWm) && isFiniteNum(traj.lowWm)) {
      statsParts.push(
        "watermark=" + fmtTok(traj.lowWm) + ".." + fmtTok(traj.highWm),
      );
    }
    hdr.appendChild(el("span", "mono", statsParts.join(" | ")));
    panel.appendChild(hdr);

    var wrap = el("div", "chart-wrap");
    var canvas = el("canvas", "chart-canvas");
    var tooltip = el("div", "chart-tooltip hidden");
    wrap.appendChild(canvas);
    wrap.appendChild(tooltip);
    panel.appendChild(wrap);

    var legend = el("div", "chart-legend");
    [
      ["#58a6ff", "Estimated ctx tokens"],
      ["#a371f7", "Provider input_tokens"],
      ["#2dd4bf", "Pruned drop"],
      ["#d29922", "High/Low watermark"],
    ].forEach(function (spec) {
      var item = el("span", "legend-item");
      var sw = el("span", "legend-swatch");
      sw.style.background = spec[0];
      item.appendChild(sw);
      item.appendChild(document.createTextNode(spec[1]));
      legend.appendChild(item);
    });
    panel.appendChild(legend);

    var renderedCoords = [];
    function draw() {
      var rect = wrap.getBoundingClientRect();
      var w = Math.max(320, Math.floor(rect.width || wrap.clientWidth || 640));
      var h = Math.max(180, Math.floor(rect.height || 210));
      var dpr = window.devicePixelRatio || 1;
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      var ctx = canvas.getContext("2d");
      if (!ctx) {
        return;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      var cs = getComputedStyle(document.documentElement);
      var mutedColor = cs.getPropertyValue("--muted").trim() || "#93a4b5";
      var borderColor = cs.getPropertyValue("--border").trim() || "#2e3b48";
      var infoColor = cs.getPropertyValue("--info").trim() || "#58a6ff";
      var purpleColor = cs.getPropertyValue("--purple").trim() || "#a371f7";
      var tealColor = cs.getPropertyValue("--teal").trim() || "#2dd4bf";
      var warnColor = cs.getPropertyValue("--warn").trim() || "#d29922";

      var padL = 54;
      var padR = 16;
      var padT = 16;
      var padB = 34;
      var plotW = Math.max(40, w - padL - padR);
      var plotH = Math.max(40, h - padT - padB);

      var maxY = 100;
      points.forEach(function (pt) {
        if (isFiniteNum(pt.est)) {
          maxY = Math.max(maxY, pt.est);
        }
        if (isFiniteNum(pt.real)) {
          maxY = Math.max(maxY, pt.real);
        }
      });
      if (isFiniteNum(traj.highWm)) {
        maxY = Math.max(maxY, traj.highWm * 1.05);
      }
      maxY = Math.ceil(maxY * 1.1);

      function xFor(idx) {
        if (points.length <= 1) {
          return padL + plotW / 2;
        }
        return padL + (idx / (points.length - 1)) * plotW;
      }
      function yFor(val) {
        return padT + plotH - (Math.max(0, val) / maxY) * plotH;
      }

      ctx.font = "11px ui-monospace, Menlo, Consolas, monospace";
      ctx.lineWidth = 1;
      for (var g = 0; g <= 4; g += 1) {
        var val = (maxY / 4) * g;
        var gy = yFor(val);
        ctx.strokeStyle = borderColor;
        ctx.beginPath();
        ctx.moveTo(padL, gy);
        ctx.lineTo(w - padR, gy);
        ctx.stroke();
        ctx.fillStyle = mutedColor;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(fmtTok(val), padL - 6, gy);
      }

      if (isFiniteNum(traj.highWm)) {
        var hy = yFor(traj.highWm);
        ctx.save();
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = warnColor;
        ctx.beginPath();
        ctx.moveTo(padL, hy);
        ctx.lineTo(w - padR, hy);
        ctx.stroke();
        ctx.fillStyle = warnColor;
        ctx.textAlign = "left";
        ctx.fillText(
          "HW " + fmtTok(traj.highWm),
          padL + 4,
          Math.max(padT + 8, hy - 8),
        );
        ctx.restore();
      }
      if (isFiniteNum(traj.lowWm)) {
        var ly = yFor(traj.lowWm);
        ctx.save();
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = tealColor;
        ctx.beginPath();
        ctx.moveTo(padL, ly);
        ctx.lineTo(w - padR, ly);
        ctx.stroke();
        ctx.fillStyle = tealColor;
        ctx.textAlign = "left";
        ctx.fillText(
          "LW " + fmtTok(traj.lowWm),
          padL + 4,
          Math.min(padT + plotH - 8, ly + 9),
        );
        ctx.restore();
      }

      // Estimated tokens line
      ctx.strokeStyle = infoColor;
      ctx.lineWidth = 2;
      ctx.beginPath();
      var startedEst = false;
      renderedCoords = [];
      points.forEach(function (pt, idx) {
        var px = xFor(idx);
        var py = isFiniteNum(pt.est) ? yFor(pt.est) : null;
        if (py !== null) {
          if (!startedEst) {
            ctx.moveTo(px, py);
            startedEst = true;
          } else {
            ctx.lineTo(px, py);
          }
        }
        renderedCoords.push({
          x: px,
          y:
            py !== null
              ? py
              : isFiniteNum(pt.real)
                ? yFor(pt.real)
                : padT + plotH,
          pt: pt,
        });
      });
      ctx.stroke();

      // Provider real input_tokens dashed overlay
      var realPts = [];
      points.forEach(function (pt, idx) {
        if (isFiniteNum(pt.real)) {
          realPts.push({ x: xFor(idx), y: yFor(pt.real), val: pt.real });
        }
      });
      if (realPts.length >= 2) {
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = purpleColor;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        realPts.forEach(function (rp, i) {
          if (i === 0) {
            ctx.moveTo(rp.x, rp.y);
          } else {
            ctx.lineTo(rp.x, rp.y);
          }
        });
        ctx.stroke();
        ctx.restore();
      }
      realPts.forEach(function (rp) {
        ctx.fillStyle = purpleColor;
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, 4, 0, Math.PI * 2);
        ctx.fill();
      });

      // Estimated checkpoint dots & X labels (collision-guarded)
      var labelStep = Math.max(1, Math.ceil(points.length / 8));
      var lastLabelRight = -Infinity;
      renderedCoords.forEach(function (rc, idx) {
        var pt = rc.pt;
        if (isFiniteNum(pt.est)) {
          ctx.fillStyle = pt.kind === "pruned" ? tealColor : infoColor;
          ctx.beginPath();
          ctx.arc(rc.x, rc.y, pt.kind === "pruned" ? 5 : 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
        if (
          idx % labelStep === 0 ||
          idx === points.length - 1 ||
          pt.kind === "pruned"
        ) {
          var lw = ctx.measureText(pt.label).width;
          var cx = Math.max(padL + lw / 2, Math.min(w - padR - lw / 2, rc.x));
          var leftEdge = cx - lw / 2;
          if (leftEdge >= lastLabelRight + 8) {
            ctx.fillStyle = mutedColor;
            ctx.textAlign = "center";
            ctx.textBaseline = "top";
            ctx.fillText(pt.label, cx, padT + plotH + 8);
            lastLabelRight = cx + lw / 2;
          }
        }
      });
    }

    canvas.addEventListener("mousemove", function (ev) {
      if (renderedCoords.length === 0) {
        return;
      }
      var rect = canvas.getBoundingClientRect();
      var mx = ev.clientX - rect.left;
      var best = null;
      var bestDist = Infinity;
      renderedCoords.forEach(function (rc) {
        var d = Math.abs(rc.x - mx);
        if (d < bestDist) {
          bestDist = d;
          best = rc;
        }
      });
      if (!best || bestDist > 42) {
        tooltip.classList.add("hidden");
        return;
      }
      var pt = best.pt;
      var lines = [pt.label];
      if (isFiniteNum(pt.est)) {
        lines.push("estimated_ctx: " + pt.est + " tok");
      }
      if (isFiniteNum(pt.real)) {
        lines.push(
          "provider_in: " +
            pt.real +
            " tok" +
            (isFiniteNum(pt.outTok) ? " (out: " + pt.outTok + ")" : ""),
        );
      }
      if (isFiniteNum(pt.delta) && pt.delta !== 0) {
        lines.push("delta: " + (pt.delta > 0 ? "+" : "") + pt.delta + " tok");
      }
      if (pt.prunedCount > 0) {
        lines.push("newly_pruned: " + pt.prunedCount);
      }
      tooltip.textContent = lines.join("\n");
      tooltip.classList.remove("hidden");
      var leftPx = Math.min(
        Math.max(8, best.x + 10),
        Math.max(8, rect.width - 210),
      );
      var topPx = Math.max(
        6,
        Math.min(best.y - 12, Math.max(6, rect.height - 76)),
      );
      tooltip.style.left = leftPx + "px";
      tooltip.style.top = topPx + "px";
    });
    canvas.addEventListener("mouseleave", function () {
      tooltip.classList.add("hidden");
    });

    if (typeof ResizeObserver === "function") {
      var ro = new ResizeObserver(function () {
        draw();
      });
      ro.observe(wrap);
    } else {
      window.addEventListener("resize", draw);
    }
    requestAnimationFrame(draw);
    return panel;
  }

  function renderCheckBadges(checks) {
    if (!checks || checks.length === 0) {
      return null;
    }
    var ordered = checks.slice().sort(function (a, b) {
      if (Boolean(a.passed) === Boolean(b.passed)) {
        return 0;
      }
      return a.passed ? 1 : -1;
    });
    var wrap = el("div", "");
    var row = el("div", "check-badges");
    var failedDetails = [];
    ordered.forEach(function (chk) {
      var badge = el(
        "span",
        "check-badge " + (chk.passed ? "ok" : "fail"),
        (chk.passed ? "[OK] " : "[FAIL] ") + chk.name,
      );
      if (chk.detail) {
        badge.title = chk.detail;
      }
      row.appendChild(badge);
      if (!chk.passed && chk.detail) {
        failedDetails.push(chk.name + ": " + chk.detail);
      }
    });
    wrap.appendChild(row);
    if (failedDetails.length > 0) {
      wrap.appendChild(
        el("div", "check-detail-list", failedDetails.join("\n")),
      );
    }
    return wrap;
  }

  function renderGraderResults(graderResults) {
    if (!graderResults || graderResults.length === 0) {
      return null;
    }
    var wrap = el("div", "blind-hide-auto");
    var row = el("div", "check-badges");
    var notes = [];
    graderResults.forEach(function (g) {
      var label =
        "[" +
        String(g.verdict || "unknown").toUpperCase() +
        "] " +
        g.name +
        " (" +
        g.role +
        (isFiniteNum(g.score) ? ", " + fmtNum(g.score, 2) : "") +
        ")";
      var badge = el("span", "grader-badge " + (g.verdict || "unknown"), label);
      if (g.reason) {
        badge.title = g.reason;
      }
      row.appendChild(badge);
      if (g.verdict !== "pass" && g.reason) {
        notes.push(g.name + ": " + g.reason);
      }
    });
    wrap.appendChild(row);
    if (notes.length > 0) {
      wrap.appendChild(el("div", "check-detail-list", notes.join("\n")));
    }
    return wrap;
  }

  function discoverCaseDimensions(caseObj) {
    var seen = {};
    var dims = [];
    function addDim(name, metaObj) {
      if (!name || Object.prototype.hasOwnProperty.call(seen, name)) {
        return;
      }
      seen[name] = true;
      dims.push({ name: name, meta: metaObj || null });
    }
    var specsMap = data.task_specs || {};
    var spec = specsMap[caseObj.case_id];
    if (spec && spec.rubric_dimensions) {
      spec.rubric_dimensions.forEach(function (d) {
        addDim(d.name, d);
      });
    }
    if (caseObj.dimension_scores) {
      Object.keys(caseObj.dimension_scores)
        .sort()
        .forEach(function (d) {
          addDim(d, null);
        });
    }
    (caseObj.trials || []).forEach(function (t) {
      (t.grader_results || []).forEach(function (g) {
        if (g.dimension) {
          addDim(g.dimension, null);
        }
      });
    });
    return dims;
  }

  function renderHumanReviewDrawer(
    caseObj,
    blindId,
    repeatIndex,
    onUpdateCount,
  ) {
    var rep = repeatIndex || 1;
    var itemKey = makeReviewItemKey(caseObj.case_id, rep);
    var saved = reviewState.items[itemKey] || {
      blind_id: blindId,
      verdict: null,
      dimension_verdicts: {},
      tags: [],
      notes: "",
      annotated_at: null,
    };

    var drawer = el("div", "review-drawer");
    var hdr = el("div", "review-drawer-hdr");
    hdr.appendChild(
      el(
        "strong",
        "mono",
        "Human Review Annotation (Trial #" + rep + ", " + blindId + ")",
      ),
    );

    var btnGroup = el("div", "review-btn-group");
    var verdictBtns = [];
    function refreshVerdictButtons() {
      verdictBtns.forEach(function (ref) {
        if (saved.verdict === ref.key) {
          ref.btn.classList.add("active");
        } else {
          ref.btn.classList.remove("active");
        }
      });
    }

    function commit() {
      saved.blind_id = blindId;
      saved.annotated_at = new Date().toISOString();
      reviewState.items[itemKey] = saved;
      saveReviewState();
      if (onUpdateCount) {
        onUpdateCount();
      }
    }

    VERDICT_CHOICES.forEach(function (vc) {
      var b = el("button", "verdict-btn " + vc.cls, vc.label);
      b.type = "button";
      b.addEventListener("click", function () {
        saved.verdict = saved.verdict === vc.key ? null : vc.key;
        refreshVerdictButtons();
        commit();
      });
      verdictBtns.push({ key: vc.key, btn: b });
      btnGroup.appendChild(b);
    });
    refreshVerdictButtons();
    hdr.appendChild(btnGroup);
    drawer.appendChild(hdr);

    var dims = discoverCaseDimensions(caseObj);
    if (dims.length > 0) {
      var dimList = el("div", "dim-review-list");
      dims.forEach(function (dimObj) {
        var row = el("div", "dim-review-row");
        var labelWrap = el("div", "");
        labelWrap.appendChild(el("strong", "mono", dimObj.name));
        if (dimObj.meta && dimObj.meta.description) {
          labelWrap.appendChild(
            el("div", "case-desc", dimObj.meta.description),
          );
        }
        row.appendChild(labelWrap);

        var dGroup = el("div", "review-btn-group");
        var dBtns = [];
        function refreshDimBtns() {
          var cur =
            saved.dimension_verdicts && saved.dimension_verdicts[dimObj.name];
          dBtns.forEach(function (ref) {
            if (cur === ref.key) {
              ref.btn.classList.add("active");
            } else {
              ref.btn.classList.remove("active");
            }
          });
        }
        VERDICT_CHOICES.forEach(function (vc) {
          var db = el("button", "verdict-btn " + vc.cls, vc.label);
          db.type = "button";
          db.addEventListener("click", function () {
            if (!saved.dimension_verdicts) {
              saved.dimension_verdicts = {};
            }
            saved.dimension_verdicts[dimObj.name] =
              saved.dimension_verdicts[dimObj.name] === vc.key ? null : vc.key;
            refreshDimBtns();
            commit();
          });
          dBtns.push({ key: vc.key, btn: db });
          dGroup.appendChild(db);
        });
        refreshDimBtns();
        row.appendChild(dGroup);
        dimList.appendChild(row);
      });
      drawer.appendChild(dimList);
    }

    var tagRow = el("div", "tag-chips");
    tagRow.appendChild(el("span", "mono", "Failure tags:"));
    TAXONOMY_TAGS.forEach(function (tag) {
      var chip = el("button", "tag-chip", tag);
      chip.type = "button";
      if (saved.tags && saved.tags.indexOf(tag) !== -1) {
        chip.classList.add("active");
      }
      chip.addEventListener("click", function () {
        if (!saved.tags) {
          saved.tags = [];
        }
        var idx = saved.tags.indexOf(tag);
        if (idx === -1) {
          saved.tags.push(tag);
          chip.classList.add("active");
        } else {
          saved.tags.splice(idx, 1);
          chip.classList.remove("active");
        }
        commit();
      });
      tagRow.appendChild(chip);
    });
    drawer.appendChild(tagRow);

    var noteInput = document.createElement("input");
    noteInput.type = "text";
    noteInput.className = "review-note-input";
    noteInput.placeholder = "Review notes / rationale...";
    noteInput.value = saved.notes || "";
    noteInput.addEventListener("input", function () {
      saved.notes = noteInput.value;
      commit();
    });
    drawer.appendChild(noteInput);
    return drawer;
  }

  function resolveRoundSteps(rnd, matchedTrace) {
    if (rnd.steps && rnd.steps.length > 0) {
      return rnd.steps;
    }
    if (!matchedTrace || !matchedTrace.trace || !matchedTrace.trace.spans) {
      return [];
    }
    var chatSpans = matchedTrace.trace.spans
      .filter(function (sp) {
        return sp.operation === "chat";
      })
      .sort(function (a, b) {
        return a.sequence - b.sequence;
      });
    return chatSpans.map(function (sp, idx) {
      var pl = sp.payload || {};
      return {
        step_index: idx + 1,
        finish_reason: sp.finish_reason || null,
        reply: pl.reply_preview || "",
        tool_calls: pl.tool_calls_requested || [],
        input_tokens: sp.input_tokens,
        output_tokens: sp.output_tokens,
      };
    });
  }

  function buildWaterfallId(runId, labelPrefix) {
    var safePrefix = labelPrefix
      ? labelPrefix.toLowerCase().replace(/[^a-z0-9]+/g, "-") + "-"
      : "";
    return "wf-" + safePrefix + runId;
  }

  function renderRoundCard(rnd, matchedTrace, wfPrefix) {
    var card = el("div", "round-item");
    var hdr = el("div", "round-hdr");
    var left = el("div", "round-meta");
    left.appendChild(el("strong", "", "Round #" + rnd.round_index));
    left.appendChild(
      createBadge(
        rnd.status + "/" + rnd.stop_reason,
        rnd.status === "ok"
          ? "ok"
          : rnd.status === "cancelled"
            ? "cancelled"
            : "error",
      ),
    );
    if (rnd.tool_calls && rnd.tool_calls.length > 0) {
      left.appendChild(
        el("span", "meta-pill", "tools=[" + rnd.tool_calls.join(", ") + "]"),
      );
    }
    hdr.appendChild(left);

    var right = el("div", "round-meta");
    var inTok = isFiniteNum(rnd.input_tokens)
      ? rnd.input_tokens
      : matchedTrace
        ? matchedTrace.trace.input_tokens
        : null;
    var outTok = isFiniteNum(rnd.output_tokens)
      ? rnd.output_tokens
      : matchedTrace
        ? matchedTrace.trace.output_tokens
        : null;
    if (isFiniteNum(inTok) || isFiniteNum(outTok)) {
      right.appendChild(
        el(
          "span",
          "meta-pill",
          "tok=" +
            (inTok !== null ? inTok : "-") +
            "/" +
            (outTok !== null ? outTok : "-"),
        ),
      );
    }
    if (isFiniteNum(rnd.peak_context_tokens)) {
      right.appendChild(
        el("span", "meta-pill", "peak_ctx=" + rnd.peak_context_tokens),
      );
    }
    if (
      matchedTrace &&
      matchedTrace.trace.context_budget &&
      matchedTrace.trace.context_budget.pruned_tool_result_count > 0
    ) {
      right.appendChild(
        el(
          "span",
          "meta-pill",
          "pruned=" +
            matchedTrace.trace.context_budget.pruned_tool_result_count,
        ),
      );
    }
    right.appendChild(
      el("span", "meta-pill", fmtNum(rnd.elapsed_ms, 1) + " ms"),
    );
    if (matchedTrace) {
      var jumpBtn = el("button", "jump-btn", "Waterfall");
      jumpBtn.type = "button";
      var targetId = buildWaterfallId(rnd.run_id, wfPrefix);
      jumpBtn.addEventListener("click", function () {
        var targetEl = document.getElementById(targetId);
        if (targetEl) {
          targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
          targetEl.classList.add("wf-highlight");
          setTimeout(function () {
            targetEl.classList.remove("wf-highlight");
          }, 1800);
        }
      });
      right.appendChild(jumpBtn);
    }
    hdr.appendChild(right);
    card.appendChild(hdr);

    card.appendChild(el("pre", "detail-pre", "Input: " + rnd.input));
    var steps = resolveRoundSteps(rnd, matchedTrace);
    if (steps.length > 1) {
      steps.forEach(function (st) {
        var stWrap = el("div", "round-step");
        var stMeta = [
          "Step #" +
            st.step_index +
            (st.finish_reason ? " [" + st.finish_reason + "]" : ""),
        ];
        if (st.tool_calls && st.tool_calls.length > 0) {
          stMeta.push("calls=[" + st.tool_calls.join(", ") + "]");
        }
        if (isFiniteNum(st.input_tokens) || isFiniteNum(st.output_tokens)) {
          stMeta.push(
            "tok=" +
              (st.input_tokens !== null && st.input_tokens !== undefined
                ? st.input_tokens
                : "-") +
              "/" +
              (st.output_tokens !== null && st.output_tokens !== undefined
                ? st.output_tokens
                : "-"),
          );
        }
        stWrap.appendChild(el("div", "round-step-hdr", stMeta.join(" | ")));
        stWrap.appendChild(
          el("pre", "detail-pre", st.reply || "<no text output>"),
        );
        card.appendChild(stWrap);
      });
    } else {
      card.appendChild(
        el("pre", "detail-pre", "Reply: " + (rnd.reply || "<empty>")),
      );
    }
    return card;
  }

  function renderWaterfall(traceRecord, labelPrefix) {
    var trace = traceRecord.trace;
    var box = el("div", "waterfall-box");
    box.id = buildWaterfallId(trace.run_id, labelPrefix);
    var hdr = el("div", "waterfall-header");
    var titleText =
      (labelPrefix ? labelPrefix + " | " : "") +
      "trial #" +
      traceRecord.repeat_index +
      " round #" +
      traceRecord.round_index +
      " | run_id=" +
      trace.run_id.slice(0, 12) +
      " | status=" +
      trace.status +
      " (" +
      trace.stop_reason +
      ")";
    hdr.appendChild(el("span", "", titleText));
    var cachedMeta = isFiniteNum(trace.cached_tokens)
      ? " | cached=" +
        trace.cached_tokens +
        (isFiniteNum(trace.input_tokens) && trace.input_tokens > 0
          ? " (" +
            fmtNum((trace.cached_tokens / trace.input_tokens) * 100, 1) +
            "%)"
          : "")
      : "";
    var prunedMeta =
      trace.context_budget && trace.context_budget.pruned_tool_result_count > 0
        ? " | pruned=" + trace.context_budget.pruned_tool_result_count
        : "";
    hdr.appendChild(
      el(
        "span",
        "",
        fmtNum(trace.elapsed_ms, 1) +
          " ms | tok=" +
          (trace.input_tokens === null ? "-" : trace.input_tokens) +
          "/" +
          (trace.output_tokens === null ? "-" : trace.output_tokens) +
          cachedMeta +
          prunedMeta,
      ),
    );
    box.appendChild(hdr);

    var spans = (trace.spans || []).slice().sort(function (a, b) {
      return a.sequence - b.sequence;
    });
    var rootStartMs = Date.parse(trace.started_at);
    var totalMs = Math.max(trace.elapsed_ms || 0, 1);
    spans.forEach(function (sp) {
      var spEnd = Date.parse(sp.ended_at);
      if (!Number.isNaN(rootStartMs) && !Number.isNaN(spEnd)) {
        totalMs = Math.max(totalMs, spEnd - rootStartMs);
      }
      totalMs = Math.max(totalMs, sp.elapsed_ms || 0);
    });

    spans.forEach(function (span) {
      var row = el("div", "span-row");
      var label = el(
        "div",
        "span-label",
        "#" + span.sequence + " " + span.name,
      );
      var track = el("div", "span-track");
      var spStartMs = Date.parse(span.started_at);
      var offsetMs =
        !Number.isNaN(rootStartMs) && !Number.isNaN(spStartMs)
          ? Math.max(0, spStartMs - rootStartMs)
          : 0;
      var durMs = Math.max(0, span.elapsed_ms || 0);
      var leftPct = Math.min(98, (offsetMs / totalMs) * 100);
      var widthPct = Math.max(
        1.5,
        Math.min(100 - leftPct, (durMs / totalMs) * 100),
      );

      var barClass = "span-bar op-" + span.operation;
      if (span.status === "error") {
        barClass += " status-error";
      } else if (span.status === "cancelled") {
        barClass += " status-cancelled";
      }
      var bar = el("div", barClass);
      bar.style.left = leftPct.toFixed(2) + "%";
      bar.style.width = widthPct.toFixed(2) + "%";

      if (
        span.operation === "chat" &&
        span.ttft_ms !== null &&
        span.ttft_ms !== undefined &&
        durMs > 0
      ) {
        var ttftPct = Math.min(100, Math.max(0, (span.ttft_ms / durMs) * 100));
        var marker = el("div", "ttft-marker");
        marker.style.left = ttftPct.toFixed(2) + "%";
        marker.title = "TTFT: " + fmtNum(span.ttft_ms, 1) + " ms";
        bar.appendChild(marker);
      }
      track.appendChild(bar);

      var deltaInfo = getSpanDeltaSummary(span);
      var deltaEl = el(
        "div",
        "span-delta" + (deltaInfo && deltaInfo.cls ? " " + deltaInfo.cls : ""),
        deltaInfo ? deltaInfo.text : "",
      );
      if (deltaInfo) {
        deltaEl.title = deltaInfo.text;
      }

      var timeEl = el("div", "span-time", fmtNum(durMs, 1) + " ms");
      row.appendChild(label);
      row.appendChild(track);
      row.appendChild(deltaEl);
      row.appendChild(timeEl);

      var detail = el("div", "span-detail hidden");
      var metaParts = [
        "operation=" + span.operation,
        "status=" + span.status,
        "round=" + (span.round_number === null ? "-" : span.round_number),
        "span_id=" + span.span_id,
      ];
      if (span.error_type) {
        metaParts.push("error_type=" + span.error_type);
      }
      if (span.ttft_ms !== null && span.ttft_ms !== undefined) {
        metaParts.push("ttft_ms=" + fmtNum(span.ttft_ms, 1));
      }
      if (span.model) {
        metaParts.push("model=" + span.model);
      }
      if (span.finish_reason) {
        metaParts.push("finish_reason=" + span.finish_reason);
      }
      if (span.input_tokens !== null && span.input_tokens !== undefined) {
        metaParts.push("input_tokens=" + span.input_tokens);
      }
      if (span.output_tokens !== null && span.output_tokens !== undefined) {
        metaParts.push("output_tokens=" + span.output_tokens);
      }
      if (span.cached_tokens !== null && span.cached_tokens !== undefined) {
        metaParts.push("cached_tokens=" + span.cached_tokens);
      }
      if (span.tool_name) {
        metaParts.push(
          "tool=" +
            span.tool_name +
            " (err=" +
            Boolean(span.tool_is_error) +
            ")",
        );
      }
      detail.appendChild(el("div", "mono", metaParts.join(" | ")));

      var stateBanner = buildSpanStateBanner(span);
      if (stateBanner) {
        detail.appendChild(stateBanner);
      }

      if (span.context_budget) {
        var compBar = renderCompositionBar(span.context_budget);
        if (compBar) {
          detail.appendChild(compBar);
        }
        detail.appendChild(el("div", "", "ContextBudget:"));
        detail.appendChild(
          el("pre", "detail-pre", JSON.stringify(span.context_budget, null, 2)),
        );
      }
      if (span.payload) {
        detail.appendChild(el("div", "", "Redacted SpanPayload:"));
        detail.appendChild(
          el("pre", "detail-pre", JSON.stringify(span.payload, null, 2)),
        );
      } else {
        detail.appendChild(
          el("div", "mono", "SpanPayload: Not captured (metadata-only)"),
        );
      }
      if (span.attributes && Object.keys(span.attributes).length > 0) {
        detail.appendChild(el("div", "", "Attributes:"));
        detail.appendChild(
          el("pre", "detail-pre", JSON.stringify(span.attributes, null, 2)),
        );
      }

      row.addEventListener("click", function () {
        detail.classList.toggle("hidden");
      });
      box.appendChild(row);
      box.appendChild(detail);
    });
    return box;
  }

  function renderDistributionTable(caseObj) {
    var table = el("table", "data-table");
    var thead = el("thead");
    var hr = el("tr");
    ["Metric", "Median", "Min", "Max", "Spread", "IQR"].forEach(function (h) {
      hr.appendChild(el("th", "", h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);

    var tbody = el("tbody");
    [
      ["elapsed_ms (trial sum)", caseObj.elapsed_ms, 1],
      ["ttft_ms (median)", caseObj.ttft_ms, 1],
      ["peak_context_tokens (single-req peak)", caseObj.peak_context_tokens, 0],
      ["input_tokens (trial sum)", caseObj.input_tokens, 0],
      ["output_tokens (trial sum)", caseObj.output_tokens, 0],
      ["cached_tokens (trial sum)", caseObj.cached_tokens, 0],
      ["cache_hit_rate", caseObj.cache_hit_rate, 3],
      ["round_count (trial sum)", caseObj.round_count, 1],
    ].forEach(function (rowSpec) {
      var stats = rowSpec[1];
      var digits = rowSpec[2];
      var tr = el("tr");
      tr.appendChild(el("td", "mono", rowSpec[0]));
      if (stats) {
        tr.appendChild(el("td", "mono", fmtNum(stats.median, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.min, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.max, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.spread, digits)));
        tr.appendChild(
          el(
            "td",
            "mono",
            stats.iqr === null ? "-" : fmtNum(stats.iqr, digits),
          ),
        );
      } else {
        for (var i = 0; i < 5; i += 1) {
          tr.appendChild(el("td", "mono", "-"));
        }
      }
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  function renderSideBySidePane(title, caseSummary, traceList) {
    var pane = el("div", "diff-pane");
    pane.appendChild(el("h3", "", title));
    if (!caseSummary && traceList.length === 0) {
      pane.appendChild(el("div", "empty-state", "No case data in this run."));
      return pane;
    }
    var traceByRunId = {};
    var tracesByRepeat = {};
    traceList.forEach(function (rec) {
      traceByRunId[rec.trace.run_id] = rec;
      var repKey = String(rec.repeat_index || 1);
      if (!Object.prototype.hasOwnProperty.call(tracesByRepeat, repKey)) {
        tracesByRepeat[repKey] = [];
      }
      tracesByRepeat[repKey].push(rec);
    });

    if (caseSummary) {
      pane.appendChild(
        el(
          "div",
          "mono",
          "status=" +
            caseSummary.status +
            " | pass_rate=" +
            fmtPct(caseSummary.pass_rate) +
            " | tool_err=" +
            caseSummary.tool_error_count,
        ),
      );
      (caseSummary.trials || []).forEach(function (trial) {
        var card = el("div", "round-card");
        card.appendChild(
          el(
            "div",
            "mono",
            "Trial #" +
              trial.repeat_index +
              " [" +
              trial.status +
              "] elapsed=" +
              fmtNum(trial.elapsed_ms, 1) +
              "ms",
          ),
        );
        var chkBadges = renderCheckBadges(trial.checks);
        if (chkBadges) {
          card.appendChild(chkBadges);
        }
        var chart = renderContextChart(
          tracesByRepeat[String(trial.repeat_index)] || [],
          title + " Trial #" + trial.repeat_index + " Context Trajectory",
        );
        if (chart) {
          card.appendChild(chart);
        }
        (trial.rounds || []).forEach(function (rnd) {
          card.appendChild(
            renderRoundCard(rnd, traceByRunId[rnd.run_id] || null, title),
          );
        });
        pane.appendChild(card);
      });
    }
    traceList.forEach(function (rec) {
      pane.appendChild(renderWaterfall(rec, title));
    });
    return pane;
  }

  function groupTracesByCase(traceRecords) {
    var map = {};
    (traceRecords || []).forEach(function (rec) {
      if (!Object.prototype.hasOwnProperty.call(map, rec.case_id)) {
        map[rec.case_id] = [];
      }
      map[rec.case_id].push(rec);
    });
    return map;
  }

  function groupCasesById(caseList) {
    var map = {};
    (caseList || []).forEach(function (item) {
      map[item.case_id] = item;
    });
    return map;
  }

  function caseMatchesFilter(item) {
    if (searchQuery) {
      var hay = (
        item.case_id +
        " " +
        item.suite +
        " " +
        (item.description || "")
      ).toLowerCase();
      if (hay.indexOf(searchQuery) === -1) {
        return false;
      }
    }
    if (activeFilter === "all") {
      return true;
    }
    if (data.kind === "diff") {
      if (activeFilter === "failed") {
        return (
          item.after_status === "failed" || item.before_status === "failed"
        );
      }
      return item.classification === activeFilter;
    }
    if (activeFilter === "failed") {
      return item.status === "failed";
    }
    return false;
  }

  function renderCaseCards(container) {
    clearNode(container);
    if (data.kind === "diff") {
      var diff = data.diff;
      var beforeMap = groupTracesByCase(data.before_traces);
      var afterMap = groupTracesByCase(data.after_traces);
      var beforeCaseMap = groupCasesById(data.before_cases);
      var afterCaseMap = groupCasesById(data.after_cases);
      var visible = diff.cases.filter(caseMatchesFilter);
      if (visible.length === 0) {
        container.appendChild(
          el("div", "empty-state", "No cases match current filter."),
        );
        return;
      }
      visible.forEach(function (c) {
        var details = el("details", "case-card");
        if (c.classification === "regressed" || c.after_status === "failed") {
          details.open = true;
        }
        var summary = el("summary");
        var left = el("div", "case-title-wrap");
        left.appendChild(el("span", "case-id", c.case_id));
        left.appendChild(createBadge(c.suite, "suite"));
        left.appendChild(createBadge(c.classification, c.classification));
        if (c.before_status) {
          left.appendChild(
            createBadge("before:" + c.before_status, c.before_status),
          );
        }
        if (c.after_status) {
          left.appendChild(
            createBadge("after:" + c.after_status, c.after_status),
          );
        }
        if (c.after_unknown_count > c.before_unknown_count) {
          left.appendChild(
            createBadge(
              "unknown +" + (c.after_unknown_count - c.before_unknown_count),
              "unknown",
            ),
          );
        }
        summary.appendChild(left);

        var right = el("div", "case-metrics-inline");
        right.appendChild(
          el("span", "", "pass=" + fmtDeltaPct(c.pass_rate_delta)),
        );
        if (isFiniteNum(c.score_delta)) {
          right.appendChild(
            el("span", "", "score=" + fmtDeltaNum(c.score_delta, 3)),
          );
        }
        right.appendChild(
          el("span", "", "lat=" + fmtDeltaNum(c.elapsed_ms_delta, 1) + "ms"),
        );
        right.appendChild(
          el("span", "", "in_tok=" + fmtDeltaNum(c.input_tokens_delta, 0)),
        );
        right.appendChild(
          el(
            "span",
            "",
            "tool_err=" +
              (c.tool_error_delta > 0 ? "+" : "") +
              c.tool_error_delta,
          ),
        );
        summary.appendChild(right);
        details.appendChild(summary);

        var body = el("div", "case-body");
        if (c.reasons && c.reasons.length > 0) {
          body.appendChild(
            el("div", "mono", "Reasons: " + c.reasons.join("; ")),
          );
        }
        if (c.dimension_deltas && Object.keys(c.dimension_deltas).length > 0) {
          var dimRow = el("div", "dim-score-grid");
          Object.keys(c.dimension_deltas)
            .sort()
            .forEach(function (d) {
              dimRow.appendChild(
                el(
                  "span",
                  "dim-score-pill",
                  d + ": " + fmtDeltaNum(c.dimension_deltas[d], 3),
                ),
              );
            });
          body.appendChild(dimRow);
        }
        var grid = el("div", "diff-grid");
        grid.appendChild(
          renderSideBySidePane(
            "Before",
            beforeCaseMap[c.case_id] || null,
            beforeMap[c.case_id] || [],
          ),
        );
        grid.appendChild(
          renderSideBySidePane(
            "After",
            afterCaseMap[c.case_id] || null,
            afterMap[c.case_id] || [],
          ),
        );
        body.appendChild(grid);
        details.appendChild(body);
        container.appendChild(details);
      });
      return;
    }

    var traceMap = groupTracesByCase(data.traces);
    var visibleCases = data.report.cases.filter(caseMatchesFilter);
    if (visibleCases.length === 0) {
      container.appendChild(
        el("div", "empty-state", "No cases match current filter."),
      );
      return;
    }
    visibleCases.forEach(function (c, idx) {
      var blindId = makeBlindId(idx);
      var details = el("details", "case-card");
      if (c.status === "failed") {
        details.open = true;
      }
      var summary = el("summary");
      var left = el("div", "case-title-wrap");
      var cidSpan = el("span", "case-id blind-hide-identity", c.case_id);
      left.appendChild(cidSpan);
      left.appendChild(el("span", "case-id blind-show-only", blindId));
      left.appendChild(createBadge(c.suite, "suite"));
      if (c.domain) {
        left.appendChild(createBadge(c.domain, "suite"));
      }
      if (c.track && c.track !== "regression") {
        left.appendChild(
          createBadge(
            c.reliability_metric === "pass_at_k" ? "pass@k" : "pass^k",
            "metric",
          ),
        );
      }
      var statusBadge = createBadge(c.status, c.status);
      statusBadge.classList.add("blind-hide-auto");
      left.appendChild(statusBadge);
      if (c.gate_pass_rate !== null && c.gate_pass_rate !== undefined) {
        var gateBadge = createBadge(
          c.gate_pass_rate >= 0.999999 ? "GATE PASS" : "GATE FAIL",
          c.gate_pass_rate >= 0.999999 ? "passed" : "failed",
        );
        gateBadge.classList.add("blind-hide-auto");
        left.appendChild(gateBadge);
      }
      if (c.unknown_grader_count && c.unknown_grader_count > 0) {
        var unkBadge = createBadge(
          "unknown:" + c.unknown_grader_count,
          "unknown",
        );
        unkBadge.classList.add("blind-hide-auto");
        left.appendChild(unkBadge);
      }
      var hasReviewFlag = (c.trials || []).some(function (t) {
        return Boolean(t.needs_human_review);
      });
      if (hasReviewFlag) {
        var revBadge = createBadge("needs_human_review", "review");
        revBadge.classList.add("blind-hide-auto");
        left.appendChild(revBadge);
      }
      summary.appendChild(left);

      var right = el("div", "case-metrics-inline blind-hide-auto");
      var caseScore = isFiniteNum(c.mean_score)
        ? c.mean_score
        : isFiniteNum(c.score)
          ? c.score
          : null;
      if (caseScore !== null) {
        right.appendChild(el("span", "", "score=" + fmtNum(caseScore, 3)));
      }
      right.appendChild(
        el(
          "span",
          "",
          "pass=" +
            fmtPct(c.pass_rate) +
            " (" +
            c.passed_count +
            "/" +
            c.repeats +
            ")",
        ),
      );
      right.appendChild(
        el("span", "", "pass@1=" + fmtNum(c.pass_at_k["1"], 3)),
      );
      right.appendChild(
        el("span", "", "pass@k=" + fmtNum(lookupK(c.pass_at_k, c.repeats), 3)),
      );
      right.appendChild(
        el("span", "", "pass^k=" + fmtNum(lookupK(c.pass_pow_k, c.repeats), 3)),
      );
      right.appendChild(
        el(
          "span",
          "",
          "med=" + (c.elapsed_ms ? fmtNum(c.elapsed_ms.median, 1) + "ms" : "-"),
        ),
      );
      summary.appendChild(right);
      details.appendChild(summary);

      var body = el("div", "case-body");
      body.appendChild(el("p", "case-desc", c.description));
      if (c.failed_checks && c.failed_checks.length > 0) {
        var fcEl = el(
          "div",
          "mono blind-hide-auto",
          "Failed checks: " + c.failed_checks.join(", "),
        );
        body.appendChild(fcEl);
      }
      if (c.dimension_scores && Object.keys(c.dimension_scores).length > 0) {
        var dimsWrap = el("div", "dim-score-grid blind-hide-auto");
        Object.keys(c.dimension_scores)
          .sort()
          .forEach(function (dim) {
            dimsWrap.appendChild(
              el(
                "span",
                "dim-score-pill",
                dim + ": " + fmtNum(c.dimension_scores[dim], 3),
              ),
            );
          });
        body.appendChild(dimsWrap);
      }
      body.appendChild(renderDistributionTable(c));

      var caseTraces = traceMap[c.case_id] || [];
      var caseTraceByRunId = {};
      var caseTracesByRepeat = {};
      caseTraces.forEach(function (rec) {
        caseTraceByRunId[rec.trace.run_id] = rec;
        var repKey = String(rec.repeat_index || 1);
        if (!Object.prototype.hasOwnProperty.call(caseTracesByRepeat, repKey)) {
          caseTracesByRepeat[repKey] = [];
        }
        caseTracesByRepeat[repKey].push(rec);
      });

      if (c.trials && c.trials.length > 0) {
        body.appendChild(el("h3", "", "Trials & Rounds"));
        c.trials.forEach(function (trial) {
          var tCard = el("div", "round-card");
          var trialTitle = el("div", "mono", "Trial #" + trial.repeat_index);
          trialTitle.appendChild(
            el("span", "blind-hide-auto", " [" + trial.status + "]"),
          );
          trialTitle.appendChild(
            document.createTextNode(
              " elapsed=" +
                fmtNum(trial.elapsed_ms, 1) +
                "ms" +
                " rounds=" +
                trial.round_count +
                " tool_calls=" +
                trial.tool_call_count +
                " tool_errors=" +
                trial.tool_error_count +
                (isFiniteNum(trial.peak_context_tokens)
                  ? " peak_ctx=" + trial.peak_context_tokens
                  : "") +
                (isFiniteNum(trial.input_tokens)
                  ? " in_tok=" + trial.input_tokens
                  : "") +
                (trial.error ? " error=" + trial.error : ""),
            ),
          );
          tCard.appendChild(trialTitle);
          var chkBadges = renderCheckBadges(trial.checks);
          if (chkBadges) {
            chkBadges.classList.add("blind-hide-auto");
            tCard.appendChild(chkBadges);
          }
          var graderBadges = renderGraderResults(trial.grader_results);
          if (graderBadges) {
            tCard.appendChild(graderBadges);
          }
          var chart = renderContextChart(
            caseTracesByRepeat[String(trial.repeat_index)] || [],
            "Trial #" +
              trial.repeat_index +
              " Context Window Trajectory (tokens)",
          );
          if (chart) {
            tCard.appendChild(chart);
          }
          (trial.rounds || []).forEach(function (rnd) {
            tCard.appendChild(
              renderRoundCard(rnd, caseTraceByRunId[rnd.run_id] || null, ""),
            );
          });
          tCard.appendChild(
            renderHumanReviewDrawer(
              c,
              blindId,
              trial.repeat_index,
              container._updateReviewCount,
            ),
          );
          body.appendChild(tCard);
        });
      } else {
        body.appendChild(
          renderHumanReviewDrawer(c, blindId, 1, container._updateReviewCount),
        );
      }

      if (caseTraces.length > 0) {
        body.appendChild(el("h3", "", "Span Waterfall"));
        caseTraces.forEach(function (rec) {
          body.appendChild(renderWaterfall(rec, ""));
        });
      }
      details.appendChild(body);
      container.appendChild(details);
    });
  }

  function renderChecklist() {
    var panel = el("section", "checklist-panel");
    var header = el("div", "toolbar");
    header.appendChild(el("h2", "", "Human Review Checklist"));
    var copyBtn = el("button", "action-btn", "Copy as Markdown");
    copyBtn.type = "button";
    var statusSpan = el("span", "mono", "");
    var controls = el("div", "tabs");
    controls.appendChild(copyBtn);
    controls.appendChild(statusSpan);
    header.appendChild(controls);
    panel.appendChild(header);

    var listWrap = el("div", "");
    var items = data.checklist || [];
    var rowRefs = [];
    items.forEach(function (item) {
      var row = el("div", "checklist-item");
      var cb = document.createElement("input");
      cb.type = "checkbox";
      var label = el("label", "", "[" + item.case_id + "] " + item.prompt);
      var note = document.createElement("input");
      note.type = "text";
      note.className = "checklist-note";
      note.placeholder = "Optional review note...";
      row.appendChild(cb);
      row.appendChild(label);
      row.appendChild(note);
      listWrap.appendChild(row);
      rowRefs.push({ cb: cb, item: item, note: note });
    });
    panel.appendChild(listWrap);

    copyBtn.addEventListener("click", function () {
      var md = rowRefs
        .map(function (ref) {
          var mark = ref.cb.checked ? "x" : " ";
          var extra = ref.note.value.trim()
            ? " -- " + ref.note.value.trim()
            : "";
          return (
            "- [" +
            mark +
            "] [" +
            ref.item.case_id +
            "] " +
            ref.item.prompt +
            extra
          );
        })
        .join("\n");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(md).then(
          function () {
            statusSpan.textContent = "Copied Markdown!";
          },
          function () {
            statusSpan.textContent = "Clipboard blocked; see preview below.";
          },
        );
      } else {
        var ta = document.createElement("textarea");
        ta.value = md;
        panel.appendChild(ta);
        ta.select();
        try {
          document.execCommand("copy");
          statusSpan.textContent = "Copied Markdown!";
        } catch {
          statusSpan.textContent = "Copy manually from box.";
        }
      }
    });
    return panel;
  }

  function renderGlossary() {
    var footer = el("footer", "glossary-panel");
    footer.appendChild(el("h2", "", "Abbreviations & Glossary"));
    var grid = el("div", "glossary-grid");
    [
      ["tok", "token(s)，词元数；tok=in/out 表示真实输入/输出 token"],
      [
        "in_tok / out_tok",
        "provider 返回的输入/输出 token 总量（Metric 表为整次 Trial 累加值）",
      ],
      ["ctx", "context window，上下文窗口占用（单位 token）"],
      ["est", "estimated，本地估算 token（ASCII 1/4 tok，非 ASCII 1 tok）"],
      [
        "peak_ctx",
        "single-req peak，单次请求发往模型的上下文估算 token 峰值（不跨轮累加）",
      ],
      [
        "ch / chars",
        "character(s)，字符数（如 +12.0k ch 表示新增约 12,000 字符）",
      ],
      ["mem", "RoleMemory，注入系统指令的角色记忆字符数"],
      [
        "HW / LW",
        "High Watermark / Low Watermark，历史裁剪触发高水位 / 回收目标低水位",
      ],
      [
        "TTFT",
        "Time To First Token，首字延迟（单位 ms，图中以白线标在 chat 条上）",
      ],
      [
        "med / Spread / IQR",
        "中位数 / 极差（Max - Min）/ 四分位距（重复试验 N >= 4 时计算）",
      ],
      [
        "pass@k / pass^k",
        "k 次试验至少成功 1 次的概率 / 连续 k 次全部成功的概率",
      ],
      [
        "R1 / R1.c2",
        "第 1 轮用户输入（Round #1）/ 第 1 轮内的第 2 次模型请求（chat round）",
      ],
      [
        "pruned / replayed",
        "已省略为占位符的历史工具结果条数 / 重启或续聊时从记录重放的已裁剪条数",
      ],
      [
        "err / max_req / lat",
        "错误次数 / 触达单轮最大请求上限次数 / 耗时延迟（ms）",
      ],
    ].forEach(function (pair) {
      var item = el("div", "glossary-item");
      item.appendChild(el("span", "glossary-term", pair[0]));
      item.appendChild(el("span", "glossary-desc", pair[1]));
      grid.appendChild(item);
    });
    footer.appendChild(grid);
    return footer;
  }

  function renderPairwisePanel() {
    if (
      data.kind !== "diff" ||
      !data.diff ||
      !data.diff.pairwise_results ||
      data.diff.pairwise_results.length === 0
    ) {
      return null;
    }
    var panel = el("section", "pairwise-panel");
    panel.appendChild(el("h2", "", "Pairwise Blinded Judge Results"));
    var table = el("table", "data-table");
    var thead = el("thead");
    var hr = el("tr");
    ["case_id", "repeat", "winner", "swap_consistent", "reason"].forEach(
      function (h) {
        hr.appendChild(el("th", "", h));
      },
    );
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el("tbody");
    data.diff.pairwise_results.forEach(function (pw) {
      var tr = el("tr");
      tr.appendChild(el("td", "mono", pw.case_id));
      tr.appendChild(el("td", "mono", String(pw.repeat_index || 1)));
      tr.appendChild(el("td", "mono", pw.winner));
      tr.appendChild(
        el("td", "mono", String(Boolean(pw.position_swapped_consistent))),
      );
      tr.appendChild(el("td", "", pw.reason || "-"));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    panel.appendChild(table);
    return panel;
  }

  function renderApp() {
    var container = el("div", "container");
    if (reviewState.blindMode) {
      root.classList.add("blind-mode");
    } else {
      root.classList.remove("blind-mode");
    }
    container.appendChild(renderHeader());
    container.appendChild(renderKpis());
    var pairwisePanel = renderPairwisePanel();
    if (pairwisePanel) {
      container.appendChild(pairwisePanel);
    }

    var casesContainer = el("section", "");
    var reviewCountEl = el("span", "review-status-pill", "");
    function updateReviewCount() {
      if (data.kind !== "report" || !data.report) {
        return;
      }
      var total = 0;
      var done = 0;
      data.report.cases.forEach(function (c) {
        var reps =
          c.trials && c.trials.length > 0
            ? c.trials.map(function (t) {
                return t.repeat_index || 1;
              })
            : [1];
        reps.forEach(function (rep) {
          total += 1;
          var item = reviewState.items[makeReviewItemKey(c.case_id, rep)];
          if (item && item.verdict) {
            done += 1;
          }
        });
      });
      reviewCountEl.textContent = "Annotated: " + done + "/" + total;
    }
    casesContainer._updateReviewCount = updateReviewCount;
    updateReviewCount();

    var toolbar = el("div", "toolbar");
    var tabs = el("div", "tabs");
    var filterDefs = [
      ["all", "All"],
      ["improved", "Improved"],
      ["regressed", "Regressed"],
      ["unchanged", "Unchanged"],
      ["failed", "Failed"],
    ];

    function countFor(key) {
      if (data.kind === "diff") {
        if (key === "all") {
          return data.diff.cases.length;
        }
        if (key === "failed") {
          return data.diff.cases.filter(function (c) {
            return c.after_status === "failed" || c.before_status === "failed";
          }).length;
        }
        return data.diff.cases.filter(function (c) {
          return c.classification === key;
        }).length;
      }
      if (key === "all") {
        return data.report.cases.length;
      }
      if (key === "failed") {
        return data.report.cases.filter(function (c) {
          return c.status === "failed";
        }).length;
      }
      return 0;
    }

    var tabButtons = [];
    filterDefs.forEach(function (pair) {
      var btn = el(
        "button",
        "tab-btn" + (pair[0] === activeFilter ? " active" : ""),
        pair[1] + " (" + countFor(pair[0]) + ")",
      );
      btn.type = "button";
      btn.addEventListener("click", function () {
        activeFilter = pair[0];
        tabButtons.forEach(function (b) {
          b.classList.remove("active");
        });
        btn.classList.add("active");
        renderCaseCards(casesContainer);
      });
      tabButtons.push(btn);
      tabs.appendChild(btn);
    });
    toolbar.appendChild(tabs);

    var rightTools = el("div", "tabs");
    if (data.kind === "report") {
      var blindBtn = el(
        "button",
        "action-btn" + (reviewState.blindMode ? " blind-active" : ""),
        "Blind Mode: " + (reviewState.blindMode ? "ON" : "OFF"),
      );
      blindBtn.type = "button";
      blindBtn.addEventListener("click", function () {
        reviewState.blindMode = !reviewState.blindMode;
        saveReviewState();
        if (reviewState.blindMode) {
          root.classList.add("blind-mode");
          blindBtn.classList.add("blind-active");
          blindBtn.textContent = "Blind Mode: ON";
        } else {
          root.classList.remove("blind-mode");
          blindBtn.classList.remove("blind-active");
          blindBtn.textContent = "Blind Mode: OFF";
        }
      });
      var reviewerInput = document.createElement("input");
      reviewerInput.type = "text";
      reviewerInput.className = "search-input";
      reviewerInput.style.minWidth = "130px";
      reviewerInput.placeholder = "Reviewer name...";
      reviewerInput.value = reviewState.reviewer || "";
      reviewerInput.addEventListener("input", function () {
        reviewState.reviewer = reviewerInput.value;
        saveReviewState();
      });
      var exportStatus = el("span", "review-status-pill", "");
      var exportBtn = el(
        "button",
        "action-btn export-btn",
        "Export Reviews JSON",
      );
      exportBtn.type = "button";
      exportBtn.addEventListener("click", function () {
        downloadReviewsJson(exportStatus);
      });
      rightTools.appendChild(blindBtn);
      rightTools.appendChild(reviewerInput);
      rightTools.appendChild(reviewCountEl);
      rightTools.appendChild(exportBtn);
      rightTools.appendChild(exportStatus);
    }
    var search = document.createElement("input");
    search.type = "search";
    search.className = "search-input";
    search.placeholder = "Filter by case_id or suite...";
    search.addEventListener("input", function () {
      searchQuery = search.value.trim().toLowerCase();
      renderCaseCards(casesContainer);
    });
    var expandAll = el("button", "action-btn", "Expand All");
    expandAll.type = "button";
    expandAll.addEventListener("click", function () {
      casesContainer
        .querySelectorAll("details.case-card")
        .forEach(function (d) {
          d.open = true;
        });
    });
    var collapseAll = el("button", "action-btn", "Collapse All");
    collapseAll.type = "button";
    collapseAll.addEventListener("click", function () {
      casesContainer
        .querySelectorAll("details.case-card")
        .forEach(function (d) {
          d.open = false;
        });
    });
    rightTools.appendChild(search);
    rightTools.appendChild(expandAll);
    rightTools.appendChild(collapseAll);
    toolbar.appendChild(rightTools);

    container.appendChild(toolbar);
    renderCaseCards(casesContainer);
    container.appendChild(casesContainer);
    container.appendChild(renderChecklist());
    container.appendChild(renderGlossary());

    clearNode(root);
    root.appendChild(container);
  }

  renderApp();
})();
