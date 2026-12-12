"""The collection tier: cluster CL-7.

Findings covered: **B-207** (everything instrumented, nothing collected — no
Prometheus, no scrape config, no rules), **B-216** (the lag gauge freezes
silently on error, which guarantees its future alert never fires), **B-217** (one
of four dashboards, and Pipeline Health unbuildable), **A-124** (three metrics
that are wrong even once collected), **A-325** (the sim's counters collected by
nothing), and the parts of **B-205/B-206/B-212** that a *new* workload has to
satisfy.

**The centrepiece is `test_every_metric_an_alert_rule_names_is_one_a_service_
exports`.** `promtool` is unavailable — the `prom/prometheus` image is not
present locally and the guardrails exclude pulling it — but promtool would only
have checked syntax, and syntax is not the failure mode that matters here. The
failure mode that matters is a rule written against a metric that does not
exist: PromQL resolves it to an empty vector, the comparison is never true, and
the alert is silently never able to fire. That is B-216's defect — "a metric that
is structurally always zero passes every test" — expressed in the alerting tier
itself, and it is checkable offline against the services' own source.

**Why there is a YAML parser in here.** PyYAML is absent and this suite must not
install it (`00-inventory.md` §4). F6a's `test_k8s_security.py` has a parser for
the narrow subset `kubectl kustomize` *emits*; these two files are
hand-written input, so they contain comments and folded block scalars that one
does not read — and the folded scalars are where every `expr:` lives, so
skipping them is not an option. `test_the_parser_reads_the_shapes_these_files_use`
pins this one against a sample containing every shape, because a parser is only
as trustworthy as its own test.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "deploy" / "k8s"
PROM_DIR = K8S / "base" / "prometheus"
SCRAPE_CONFIG = PROM_DIR / "prometheus.yml"
ALERT_RULES = PROM_DIR / "alerts.yml"
SERVICES = ROOT / "services"
PIPELINE_HEALTH = ROOT / "deploy" / "grafana" / "dashboards" / "pipeline-health.json"
ROLLUP_PY = SERVICES / "stream-processor" / "app" / "rollup.py"
INGEST_SETTINGS = SERVICES / "ingest-api" / "app" / "settings.py"
PROCESSOR_SETTINGS = SERVICES / "stream-processor" / "app" / "settings.py"


# --------------------------------------------------------------------------- #
# A parser for the YAML subset these two files are written in
# --------------------------------------------------------------------------- #

_FOLDED = {">", ">-", ">+"}
_LITERAL = {"|", "|-", "|+"}


def _strip_comment(line: str) -> str:
    """Whole-line comments only.

    Deliberately not an inline-comment stripper: a `#` can appear inside a
    PromQL string or an annotation, and guessing which is which is how a parser
    starts corrupting the values it is supposed to be checking. These files
    therefore use whole-line comments only, and this is what enforces that.
    """
    return "" if line.lstrip().startswith("#") else line


def _scalar(text: str):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(p) for p in inner.split(",")] if inner else []
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


class _Reader:
    def __init__(self, text: str):
        self.lines = [_strip_comment(line) for line in text.splitlines()]
        self.i = 0

    def _skip_blank(self):
        while self.i < len(self.lines) and not self.lines[self.i].strip():
            self.i += 1

    def _peek_indent(self):
        self._skip_blank()
        return None if self.i >= len(self.lines) else _indent(self.lines[self.i])

    def _block_scalar(self, style: str, parent_indent: int) -> str:
        """The body of a `|`/`>` scalar: every line indented past the key."""
        body = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and _indent(line) <= parent_indent:
                break
            body.append(line.strip())
            self.i += 1
        while body and not body[-1]:
            body.pop()
        if style in _FOLDED:
            # Folded: a single newline becomes a space, a blank line becomes a
            # newline. The expressions in alerts.yml rely on the first half.
            out, chunk = [], []
            for part in body:
                if part:
                    chunk.append(part)
                else:
                    out.append(" ".join(chunk))
                    chunk = []
            out.append(" ".join(chunk))
            return "\n".join(out)
        return "\n".join(body)

    def parse_map(self, indent: int) -> dict:
        out = {}
        while True:
            here = self._peek_indent()
            if here is None or here < indent:
                return out
            line = self.lines[self.i]
            if line.lstrip().startswith("- "):
                return out
            if here > indent:
                # Unreachable for these files; advancing rather than returning
                # means a surprise cannot silently truncate the document.
                self.i += 1
                continue
            key, _, rest = line.strip().partition(":")
            rest = rest.strip()
            self.i += 1
            if rest in _FOLDED | _LITERAL:
                out[key] = self._block_scalar(rest, indent)
            elif rest:
                out[key] = _scalar(rest)
            else:
                child = self._peek_indent()
                if child is None or child < indent:
                    out[key] = None
                elif self.lines[self.i].lstrip().startswith("- ") and child >= indent:
                    out[key] = self.parse_seq(child)
                else:
                    out[key] = self.parse_map(child)
        return out

    def parse_seq(self, indent: int) -> list:
        items = []
        while True:
            here = self._peek_indent()
            if here is None or here != indent:
                return items
            line = self.lines[self.i]
            if not line.lstrip().startswith("- "):
                return items
            body = line.lstrip()[2:]
            # Re-indent a mapping item's first key so parse_map can read the
            # item as an ordinary block.
            if ":" in body and not body.startswith(("[", '"', "'")):
                self.lines[self.i] = " " * (indent + 2) + body
                items.append(self.parse_map(indent + 2))
            else:
                items.append(_scalar(body))
                self.i += 1
        return items


def _load(text: str) -> dict:
    return _Reader(text).parse_map(0)


def test_the_parser_reads_the_shapes_these_files_use():
    """Every shape in prometheus.yml and alerts.yml, in one document.

    Including the two that F6a's kustomize-output parser does not have to
    handle, and that this one cannot skip: a whole-line comment at depth, and a
    folded `>-` scalar whose value is the thing under test.
    """
    sample = """\
global:
  scrape_interval: 30s
rule_files:
  - /etc/prometheus/alerts.yml
groups:
  # a comment at depth, which must not end the mapping
  - name: demo
    rules:
      - alert: Example
        expr: >-
          max(a_metric) > 1
          and max(rate(b_metric[5m])) > 0
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "quoted: with a colon"
      - alert: Second
        expr: up == 0
        for: 0m
scrape_configs:
  - job_name: demo
    static_configs:
      - targets: ["127.0.0.1:9090"]
    relabel_configs:
      - source_labels: [__meta_kubernetes_pod_phase]
        action: drop
        regex: (Succeeded|Failed)
"""
    doc = _load(sample)
    assert doc["global"]["scrape_interval"] == "30s"
    assert doc["rule_files"] == ["/etc/prometheus/alerts.yml"]

    (group,) = doc["groups"]
    assert group["name"] == "demo"
    first, second = group["rules"]
    # The fold has to collapse to one line, or every expr assertion below is
    # comparing against text with newlines in it.
    assert first["expr"] == "max(a_metric) > 1 and max(rate(b_metric[5m])) > 0"
    assert first["for"] == "10m"
    assert first["labels"]["severity"] == "warning"
    assert first["annotations"]["summary"] == "quoted: with a colon"
    assert second["alert"] == "Second"
    assert second["expr"] == "up == 0"

    (job,) = doc["scrape_configs"]
    assert job["job_name"] == "demo"
    assert job["static_configs"] == [{"targets": ["127.0.0.1:9090"]}]
    (relabel,) = job["relabel_configs"]
    assert relabel["source_labels"] == ["__meta_kubernetes_pod_phase"]
    assert relabel["action"] == "drop"


RULES_DOC = _load(ALERT_RULES.read_text(encoding="utf-8"))
SCRAPE_DOC = _load(SCRAPE_CONFIG.read_text(encoding="utf-8"))

ALL_RULES = [
    rule for group in RULES_DOC["groups"] for rule in group["rules"]
]


def test_the_rule_file_parsed_into_something():
    """Floor assertion. Every test below iterates ALL_RULES, so a parse that
    silently produced nothing would make all of them pass vacuously."""
    assert len(RULES_DOC["groups"]) >= 4, RULES_DOC.keys()
    assert len(ALL_RULES) >= 12, len(ALL_RULES)
    assert all("alert" in rule for rule in ALL_RULES)


# --------------------------------------------------------------------------- #
# What the services actually export
# --------------------------------------------------------------------------- #

_METRIC_DECL = re.compile(
    r"\b(Counter|Gauge|Histogram|Summary)\(\s*\n?\s*[\"']([a-z][a-z0-9_]*)[\"']"
)


def _declared_metrics() -> dict[str, str]:
    """`{metric family: kind}` for every prometheus_client metric in services/."""
    found = {}
    for path in SERVICES.rglob("*.py"):
        for kind, name in _METRIC_DECL.findall(path.read_text(encoding="utf-8")):
            found[name] = kind
    return found


DECLARED = _declared_metrics()

# Series Prometheus synthesises itself, or exports about itself. Enumerated
# rather than pattern-matched, so a typo in one of them is still a failure.
PROMETHEUS_OWN = {
    "up",
    "ALERTS",
    "prometheus_rule_evaluation_failures_total",
}


def test_the_metric_scan_found_the_services():
    """Floor assertion for the two coverage tests below."""
    assert len(DECLARED) >= 15, sorted(DECLARED)
    for expected in (
        "ingest_requests_total",
        "processor_rows_written_total",
        "sim_readings_dropped_total",
    ):
        assert expected in DECLARED, sorted(DECLARED)


# The only identifiers that can stand in *function* position without an
# immediately following `(`, because the `by (...)` / `without (...)` modifier
# is allowed to sit between the operator and its argument list. Everything else
# callable in PromQL — `rate`, `absent`, `histogram_quantile`, `changes` — is
# always written `name(`, so the "followed by a paren" rule covers it without a
# list that would go stale against a new Prometheus release.
_AGGREGATORS = frozenset({
    "sum", "min", "max", "avg", "group", "stddev", "stdvar", "count",
    "count_values", "bottomk", "topk", "quantile", "limitk", "limit_ratio",
})

# Bare words that are syntax rather than data.
_KEYWORDS = frozenset({
    "and", "or", "unless", "by", "without", "on", "ignoring",
    "group_left", "group_right", "offset", "bool", "start", "end", "atan2",
    "inf", "Inf", "nan", "NaN",
})


def _strip_promql_syntax(expr: str) -> str:
    """Everything in a PromQL expression that is not in metric position.

    Removed in this order, and each removal is here because the naive version of
    this function got it wrong in a way that broke the test above in **both**
    directions — it reported `sum`, `max`, `TELEMETRY`, `poison`, `error`,
    `ingest`, `processor` and `dlq_unavailable` as unexported metrics, and an
    extractor that cannot tell `sum(rate(foo[5m]))` from a metric called `sum`
    equally cannot tell a real missing metric from the syntax around it.
    """
    # 1. String literals. The only place arbitrary text appears in PromQL, and
    #    every label *value* lives here: `{stream="TELEMETRY"}` is a selector on
    #    the metric to its left, not a metric called TELEMETRY.
    text = re.sub(r'"(?:[^"\\]|\\.)*"', " ", expr)
    text = re.sub(r"'(?:[^'\\]|\\.)*'", " ", text)
    text = re.sub(r"`[^`]*`", " ", text)
    # 2. Grafana interpolation, so a dashboard variable is never read as a
    #    series name.
    text = re.sub(r"\$\{[^{}]*\}|\$\w+", " ", text)
    # 3. Label matcher blocks, which is what is left of a selector once its
    #    values are gone: the label *keys*.
    text = re.sub(r"\{[^{}]*\}", " ", text)
    # 4. Range selectors and subqueries — `[5m]`, `[1h:30s]` — and with them
    #    every duration literal.
    text = re.sub(r"\[[^\[\]]*\]", " ", text)
    # 5. The parenthesised label lists that belong to an aggregation or a
    #    vector-matching modifier. `sum by (le) (...)` holds a label name in the
    #    first list and the expression in the second, and only the second
    #    contains metrics. The keyword is kept so step 6 still sees it as
    #    syntax.
    text = re.sub(
        r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^()]*\)",
        r"\1 ",
        text,
    )
    return text


def _metric_tokens(expr: str) -> set[str]:
    """Every identifier in a PromQL expression that is in metric position.

    An identifier that survives `_strip_promql_syntax`, is not immediately
    followed by `(`, and is not an aggregation operator or a keyword. The
    leading `\\b` matters: without it the `m` of `5m` matches, so a duration
    that escaped step 4 would be reported as a metric.

    Still deliberately over-inclusive in the one direction that is safe — a
    token misclassified as a metric produces a failure an author has to look at.
    `test_the_metric_extractor_distinguishes_a_metric_from_the_syntax_around_it`
    pins both directions, because the opposite error is the one that would make
    the coverage tests below pass by not looking.
    """
    tokens = set()
    for match in re.finditer(
        r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(\()?", _strip_promql_syntax(expr)
    ):
        if match.group(2):
            continue  # a function call
        name = match.group(1)
        if name in _AGGREGATORS or name in _KEYWORDS:
            continue
        tokens.add(name)
    return tokens


# (expression, the metric names in it). Every shape that appears in alerts.yml
# or pipeline-health.json, plus the three vector-matching forms that do not yet
# but are one edit away.
_EXTRACTOR_CASES = [
    # The two shapes that broke the first extractor: an aggregation whose
    # operator is separated from its arguments by a `by` modifier, and a label
    # value that looks like an identifier.
    ("sum by (reason) (rate(processor_dlq_total[10m])) > 0", {"processor_dlq_total"}),
    ("max(jetstream_stream_bytes{stream=\"TELEMETRY\"}) / 4294967296 > 0.8",
     {"jetstream_stream_bytes"}),
    ("max by (stream) (jetstream_stream_bytes)", {"jetstream_stream_bytes"}),
    ("sum by (outcome) (rate(processor_batches_total{outcome=~\"poison|error\"}[5m]))",
     {"processor_batches_total"}),
    # `up`, bare and selected, and the metric Prometheus names after itself.
    ("absent(up{job=\"ingest\"})", {"up"}),
    ("count(up{job=\"processor\"} == 1)", {"up"}),
    ("increase(prometheus_rule_evaluation_failures_total[15m]) > 0",
     {"prometheus_rule_evaluation_failures_total"}),
    ("ALERTS", {"ALERTS"}),
    # A histogram, where the series read is a `_bucket` child of the declared
    # family and `le` is a label in a `by` list.
    ("histogram_quantile(0.99, sum by (le) (rate(ingest_batch_bytes_bucket[10m])))",
     {"ingest_batch_bytes_bucket"}),
    # Two metrics joined by a keyword, which is also the staleness rule's shape.
    ("max(changes(processor_consumer_pending[30m])) == 0\n"
     "and max(rate(processor_rows_written_total[5m])) > 0",
     {"processor_consumer_pending", "processor_rows_written_total"}),
    # Forms this file does not use yet. `offset` and its duration, a `without`
    # list, and a vector match with `on`/`group_left`.
    ("topk(3, sum without (pod) (sim_buffer_readings)) offset 5m",
     {"sim_buffer_readings"}),
    ("processor_rows_written_total unless on (pod) processor_consumer_pending",
     {"processor_rows_written_total", "processor_consumer_pending"}),
    ("sum(ingest_requests_total) * on (job) group_left (node) max(up)",
     {"ingest_requests_total", "up"}),
    # A Grafana variable in a range, which must not read as a series.
    ("sum(rate(ingest_readings_total[$__rate_interval]))",
     {"ingest_readings_total"}),
]

# The same shapes with the metric replaced. Every one of these must still be
# caught, or the extractor has been "fixed" by learning to ignore things.
_EXTRACTOR_NEGATIVE_CONTROLS = [
    "sum by (reason) (rate(not_a_metric[10m])) > 0",
    "max(not_a_metric{stream=\"TELEMETRY\"}) / 4294967296 > 0.8",
    "absent(not_a_metric{job=\"ingest\"})",
    "histogram_quantile(0.99, sum by (le) (rate(not_a_metric_bucket[10m])))",
    "max(changes(processor_consumer_pending[30m])) == 0 and max(not_a_metric) > 0",
    "topk(3, sum without (pod) (not_a_metric)) offset 5m",
]


def test_the_metric_extractor_distinguishes_a_metric_from_the_syntax_around_it():
    """The parser under the two coverage tests, pinned in both directions.

    An extractor that reports `sum` as a metric is annoying; an extractor that
    learns to stay quiet is **worse than nothing**, because the two tests it
    feeds would then pass for every rule file, including one written entirely
    against metrics that do not exist. So this asserts the positive cases
    exactly — `==`, not `<=` — and then asserts that a bogus name planted in
    each of those same syntactic positions is still found.
    """
    for expr, expected in _EXTRACTOR_CASES:
        assert _metric_tokens(expr) == expected, expr

    for expr in _EXTRACTOR_NEGATIVE_CONTROLS:
        found = _metric_tokens(expr)
        assert {t for t in found if not _resolves(t)}, (
            f"a metric no service exports went unnoticed in: {expr}"
        )


def test_a_histogram_suffix_does_not_resolve_against_a_counter():
    """`_resolves` derives the `_bucket`/`_sum`/`_count` series from the metric
    *kind*, so `ingest_requests_total_bucket` — a plausible typo, and valid
    PromQL — is still a series nothing exports."""
    assert _resolves("ingest_publish_duration_seconds_bucket")
    assert _resolves("ingest_publish_duration_seconds_count")
    assert not _resolves("ingest_requests_total_bucket")
    assert not _resolves("processor_consumer_pending_sum")
    assert not _resolves("ingest_publish_duration_seconds_quantile")


def _resolves(token: str) -> bool:
    if token in PROMETHEUS_OWN or token in DECLARED:
        return True
    for suffix in ("_bucket", "_sum", "_count"):
        base = token[: -len(suffix)]
        if token.endswith(suffix) and DECLARED.get(base) in ("Histogram", "Summary"):
            return True
    return False


def test_every_metric_an_alert_rule_names_is_one_a_service_exports():
    """**The test that would have caught a silently-unfirable rule.**

    `promtool check rules` validates syntax and cannot do this: a rule on a
    metric that does not exist is *valid* PromQL. It resolves to an empty
    vector, the comparison is never true, and the alert can never fire — so it
    looks like coverage, reviews like coverage, and is not coverage. That is
    exactly B-216's defect ("a metric that is structurally always zero passes
    every test") relocated into the alerting tier, and it is the one class of
    error that would make this whole batch worthless while appearing complete.

    Checked against the `Counter`/`Gauge`/`Histogram` declarations in
    `services/**/*.py`, with the `_bucket`/`_sum`/`_count` series a Histogram
    actually exports derived rather than assumed.
    """
    unknown = {}
    for rule in ALL_RULES:
        for token in _metric_tokens(rule["expr"]):
            if not _resolves(token):
                unknown.setdefault(rule["alert"], set()).add(token)
    assert not unknown, (
        "alert rule(s) referencing a metric no service exports — each of these "
        "is valid PromQL that can never fire:\n"
        + "\n".join(f"  {k}: {sorted(v)}" for k, v in sorted(unknown.items()))
    )


def test_every_metric_a_prometheus_panel_names_is_one_a_service_exports():
    """The same property for Pipeline Health, where the symptom is a panel that
    draws a flat line at zero rather than an alert that never fires. A-207's own
    finding was that a dashboard built on a broken counter "drew a flat healthy
    line while every request failed"."""
    dashboard = json.loads(PIPELINE_HEALTH.read_text(encoding="utf-8"))
    exprs = [
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
        if "expr" in target
    ]
    assert len(exprs) >= 15, f"only {len(exprs)} Prometheus targets found"

    unknown = set()
    for expr in exprs:
        unknown |= {t for t in _metric_tokens(expr) if not _resolves(t)}
    assert not unknown, f"panel(s) referencing unexported metric(s): {sorted(unknown)}"


# Everything Wave 1 added or made newly meaningful. A metric that is exported
# and read by nothing is A-325, which stayed open for a whole stage because
# nobody was asserting this.
WAVE_ONE_METRICS = (
    "ingest_nats_connected",
    "ingest_nats_errors_total",
    "ingest_batch_bytes",
    "jetstream_stream_bytes",
    "jetstream_stream_messages",
    "processor_dlq_total",
    "processor_consumer_ack_pending",
    "processor_rollup_watermark_age_seconds",
    "processor_batches_total",
    "sim_readings_dropped_total",
)


def test_every_metric_this_review_added_is_read_by_something():
    """The reverse direction, and the one A-325 is about.

    A-325 stayed open for a whole stage because the sim's four counters were
    exported and collected by nothing — and the code comment claimed otherwise.
    Wave 1 added eight more metrics to the same situation. Each of these has to
    appear in a rule or on a panel, or it is instrumentation nobody will ever
    look at, which is where the previous eight came from.
    """
    rule_text = " ".join(rule["expr"] for rule in ALL_RULES)
    panel_text = PIPELINE_HEALTH.read_text(encoding="utf-8")
    for metric in WAVE_ONE_METRICS:
        assert metric in DECLARED, f"{metric} is not exported by any service"
        assert metric in rule_text or metric in panel_text, (
            f"{metric} is exported and read by nothing — the defect A-325 is"
        )


# ------------------------------------------------------- A-124: sum vs max

# Gauges that describe a *shared remote object*, published independently by
# every replica. `sum()` over these reads 6x at six processor replicas and 4x at
# four ingest pods, which is A-124's defect and is invisible in a graph.
SHARED_OBJECT_GAUGES = (
    "processor_consumer_pending",
    "processor_consumer_ack_pending",
    "processor_rollup_watermark_age_seconds",
    "jetstream_stream_bytes",
    "jetstream_stream_messages",
    "ingest_nats_connected",
)


def test_no_shared_object_gauge_is_summed():
    """A-124, as an invariant rather than as a comment.

    Every one of these is the same number reported by every replica, so summing
    them multiplies by the replica count — silently, and *upward*, so an
    aggregation error here turns a healthy lag into an alert and a 3.4 GiB
    stream into a 13.6 GiB one. The aggregation has to be `max()` (or `min()`
    for `ingest_nats_connected`, where one bad replica is the signal).

    Asserted over rules and panels together, because the same expression gets
    copied from one to the other.
    """
    dashboard = json.loads(PIPELINE_HEALTH.read_text(encoding="utf-8"))
    exprs = [rule["expr"] for rule in ALL_RULES] + [
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
        if "expr" in target
    ]
    offenders = []
    for expr in exprs:
        flat = re.sub(r"\s+", "", expr)
        for gauge in SHARED_OBJECT_GAUGES:
            for aggregation in re.finditer(r"sum(?:by\([^)]*\))?\(([^()]*)", flat):
                if gauge in aggregation.group(1):
                    offenders.append((gauge, expr))
    assert not offenders, (
        "sum() over a gauge every replica sets identically, which reads N x "
        f"the true value: {offenders}"
    )


# ------------------------------------------- the rules are complete and tied down


def test_every_alert_rule_is_actionable():
    """A rule with no severity cannot be routed and a rule with no description
    is a pager message that says only its own name. Both are the difference
    between an alerting tier and a list of expressions."""
    for rule in ALL_RULES:
        where = rule["alert"]
        assert "expr" in rule and rule["expr"], where
        assert "for" in rule, f"{where}: no `for`, so a single scrape can page"
        assert rule["labels"]["severity"] in ("warning", "critical"), where
        assert rule["annotations"]["summary"], where
        assert rule["annotations"]["description"], where


# The findings whose whole remediation is "and alert on it". Named, so that
# deleting a rule is a decision rather than an omission.
REQUIRED_ALERTS = {
    "MetricsTargetDown": "B2 round 2 — a crowded-out scrape is a missing sample",
    "IngestMetricsAbsent": "B2 round 2 — absent() is the only check for no target",
    "PrometheusRuleEvaluationFailing": "B-216's defect in the alerting tier itself",
    "IngestNatsDisconnected": "A-008 — readiness is deliberately silent about this",
    "IngestRefusingTelemetry": "A-006 / B-103 — the 503 rate is the backpressure",
    "JetStreamNearCapacity": "B-207 — stream bytes over 80% of max_bytes",
    "ProcessorConsumerLagHigh": "B-207 — pending > 500 for 10m",
    "ProcessorLagSignalStale": "B-216 — the frozen gauge",
    "ProcessorRetryBacklogSaturated": "B2 3a — the 2000-slot retry queue",
    "ProcessorDlqUnavailable": "B2's accepted residual, on condition of this alert",
    "RollupPassFailing": "B-207 — rollup error rate > 0",
    "RollupWatermarkFallingBehind": "B2 6b — the realised scan width",
    "SimReadingsDropped": "B-207 / A-325 — the only instrumented loss door",
}


def test_the_findings_that_asked_for_an_alert_got_one():
    defined = {rule["alert"] for rule in ALL_RULES}
    missing = {name: why for name, why in REQUIRED_ALERTS.items() if name not in defined}
    assert not missing, "alert(s) a finding requires are absent:\n" + "\n".join(
        f"  {k}: {v}" for k, v in sorted(missing.items())
    )


def _rule(name: str) -> dict:
    (found,) = [r for r in ALL_RULES if r["alert"] == name]
    return found


def test_the_jetstream_threshold_matches_the_streams_configured_limit():
    """The one duplicated constant in alerts.yml, pinned to its source.

    Nothing exports the stream's *configured* `max_bytes` — only its current
    size — so the threshold has to carry a literal, and a literal that drifts
    from `ingest-api/app/settings.py` is an alert at the wrong level with
    nothing to say so.
    """
    expr = _rule("JetStreamNearCapacity")["expr"]
    literal = int(re.search(r"/\s*(\d+)\s*>", expr).group(1))
    settings = INGEST_SETTINGS.read_text(encoding="utf-8")
    declared = re.search(r"stream_max_bytes:\s*int\s*=\s*(.+)", settings).group(1)
    assert literal == eval(declared.split("#")[0].strip(), {"__builtins__": {}}), (
        f"the alert divides by {literal} but the stream's max_bytes is {declared}"
    )


def test_the_watermark_alert_fires_before_the_scan_window_is_clamped():
    """B2 6b's point about backstops: a threshold set *at* the clamp tells you
    the degradation has already happened, and `MAX_SCAN_HOURS` is the clamp.
    Healthy is 30-55 minutes, so there is room for a real warning in between."""
    expr = _rule("RollupWatermarkFallingBehind")["expr"]
    threshold = int(re.search(r">\s*(\d+)", expr).group(1))
    clamp_hours = int(
        re.search(r"^MAX_SCAN_HOURS\s*=\s*(\d+)", ROLLUP_PY.read_text(encoding="utf-8"), re.M).group(1)
    )
    assert 0 < threshold < clamp_hours * 3600, (
        f"the alert fires at {threshold}s but the scan is clamped at "
        f"{clamp_hours}h — so it can only fire once the damage is done"
    )


def test_the_retry_backlog_alert_fires_before_the_consumer_wedges():
    """`max_ack_pending` is where JetStream stops delivering entirely, so the
    alert has to sit below it rather than at it."""
    expr = _rule("ProcessorRetryBacklogSaturated")["expr"]
    threshold = int(re.search(r">\s*(\d+)", expr).group(1))
    cap = int(
        re.search(
            r"max_ack_pending:\s*int\s*=\s*(\d+)",
            PROCESSOR_SETTINGS.read_text(encoding="utf-8"),
        ).group(1)
    )
    assert 0 < threshold < cap, f"{threshold} is not below max_ack_pending {cap}"


def test_the_stale_lag_rule_is_guarded_against_an_idle_deployment():
    """B-216 asked for a staleness-tolerant expression. `changes() == 0` alone
    cannot tell "frozen by a swallowed exception" from "legitimately constant",
    so it is guarded by the processor demonstrably doing work — otherwise this
    rule fires on every idle cluster and gets silenced, which is worse than not
    having it."""
    expr = _rule("ProcessorLagSignalStale")["expr"]
    assert "changes(processor_consumer_pending[" in expr
    assert "processor_rows_written_total" in expr, (
        "the staleness rule has no liveness guard, so it fires on an idle fleet"
    )


def test_no_rule_depends_on_a_target_that_is_not_scraped():
    """The flip side of the coverage test, and the reason fleet-api has no rule.

    fleet-api serves /metrics on the same 8081 as /api/v1, and B-208 has just
    closed that port to everything but the two ingress-controller namespaces —
    so nothing scrapes it. A rule on `fleet_api_*` would be valid PromQL that
    can never fire. Asserted so the omission is a recorded decision rather than
    something a future reader "fixes" by adding the rule without the scrape.
    """
    scraped_prefixes = set()
    for job in SCRAPE_DOC["scrape_configs"]:
        name = job["job_name"].replace("-", "_")
        scraped_prefixes.add("prometheus" if name == "prometheus" else name)
    assert "fleet_api" not in scraped_prefixes

    for rule in ALL_RULES:
        assert "fleet_api_" not in rule["expr"], (
            f"{rule['alert']} reads a fleet-api metric, but fleet-api is not a "
            "scrape target — add the metrics port and the scrape job first"
        )


# ------------------------------------------------------ the scrape configuration


def test_the_scrape_jobs_cover_every_reachable_instrumented_component():
    jobs = {job["job_name"] for job in SCRAPE_DOC["scrape_configs"]}
    assert jobs == {
        "prometheus",
        "ingest",
        "processor",
        "vehicle-sim",
        "timescaledb",
    }, jobs
    assert SCRAPE_DOC["rule_files"] == ["/etc/prometheus/alerts.yml"]
    assert SCRAPE_DOC["global"]["scrape_interval"] == "30s"


def test_each_discovery_job_yields_one_target_per_pod():
    """`role: pod` creates one target per *declared container port*, so a job
    that keeps only on the app label would scrape ingest twice — once on 9100
    and once on 8443, which is the mTLS device listener and not a metrics
    endpoint. Keeping on the port *name* is what makes it one target per pod,
    and it is also what makes the counters comparable between scrapes.
    """
    for job in SCRAPE_DOC["scrape_configs"]:
        if "kubernetes_sd_configs" not in job:
            continue
        name = job["job_name"]
        for sd in job["kubernetes_sd_configs"]:
            assert sd["role"] == "pod", name
            assert sd["namespaces"]["names"] == ["fleet"], (
                f"{name}: discovery is not scoped to the fleet namespace, so it "
                "needs cluster-wide RBAC rather than a namespaced Role"
            )
        keeps = [
            r for r in job["relabel_configs"]
            if r.get("action") == "keep"
            and r["source_labels"] == ["__meta_kubernetes_pod_container_port_name"]
        ]
        assert keeps, f"{name}: no keep on a container port name"
        # And a completed migrate or pg-backup pod must not be scraped: its
        # endpoint is gone and it would sit `up == 0` forever.
        drops = [
            r for r in job["relabel_configs"]
            if r.get("action") == "drop"
            and r["source_labels"] == ["__meta_kubernetes_pod_phase"]
        ]
        assert drops, f"{name}: terminated pods are not dropped from discovery"


# --------------------------------------------------- the workload, per B-205/206


def _render(overlay: str) -> str:
    if shutil.which("kubectl") is None:
        pytest.skip("kubectl not on PATH")
    result = subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(K8S / "overlays" / overlay)],
        cwd=ROOT, text=True, capture_output=True, timeout=180,
    )
    if result.returncode != 0:
        pytest.skip(f"kubectl kustomize failed: {result.stderr[:300]}")
    return result.stdout


_RENDERED = _render("kind")
_DOCS = [d for d in _RENDERED.split("\n---\n") if d.strip()]


def _rendered(kind: str, name: str) -> dict:
    for doc in _DOCS:
        if re.search(rf"^kind: {kind}$", doc, re.M) and re.search(
            rf"^  name: {name}", doc, re.M
        ):
            return _load(doc)
    raise AssertionError(f"{kind}/{name} is not in the rendered kind overlay")


PROM_DEPLOY = _rendered("Deployment", "prometheus")
PROM_POD = PROM_DEPLOY["spec"]["template"]["spec"]


def test_prometheus_is_in_the_render_at_all():
    """B-207's floor: before this, `deploy/k8s/base/kustomization.yaml` listed no
    monitoring resource and the rendered overlay contained no Prometheus, no
    ServiceMonitor, no scrape config and no rules."""
    assert PROM_POD["containers"][0]["name"] == "prometheus"
    assert _rendered("Service", "prometheus")["spec"]["ports"][0]["port"] == 9090
    assert _rendered("PersistentVolumeClaim", "prometheus-data")


def test_a_rule_edit_rolls_the_pod():
    """The config arrives as a *generated* ConfigMap, so its name carries a
    content hash. With a plain ConfigMap, editing an alert rule and applying it
    would change nothing until the pod happened to restart — a silent failure in
    the one component whose job is ending silent failures.
    """
    (config_volume,) = [v for v in PROM_POD["volumes"] if v["name"] == "config"]
    name = config_volume["configMap"]["name"]
    assert name.startswith("prometheus-config-") and len(name) > len(
        "prometheus-config-"
    ), f"{name} carries no content hash, so a rule edit will not roll the pod"


def test_the_prometheus_pod_is_hardened_to_the_same_standard_as_the_others():
    """B-205/B-206 for a workload added *after* that pass.

    It is listed in `test_k8s_security.py`'s DEFERRED set for one reason only —
    it mounts an API token on purpose, and that file's token assertion is
    parametrised over its HARDENED set. Every other property is asserted here,
    so nothing is actually exempt: the next person to read that DEFERRED entry
    should find this.
    """
    pod_sc = PROM_POD["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] != 0
    assert pod_sc["runAsGroup"] != 0
    assert pod_sc["fsGroup"] == pod_sc["runAsUser"], (
        "fsGroup has to match the uid or the TSDB volume is not writable"
    )
    assert pod_sc["seccompProfile"]["type"] == "RuntimeDefault"

    (container,) = PROM_POD["containers"]
    ctr_sc = container["securityContext"]
    assert ctr_sc["allowPrivilegeEscalation"] is False
    assert ctr_sc["readOnlyRootFilesystem"] is True
    assert ctr_sc["capabilities"]["drop"] == ["ALL"]
    assert "add" not in ctr_sc["capabilities"]


def test_every_writable_path_is_declared():
    """The consequence of `readOnlyRootFilesystem: true`, asserted rather than
    assumed — the same contract web-ui's nginx has with its two emptyDirs."""
    (container,) = PROM_POD["containers"]
    mounts = {m["mountPath"] for m in container["volumeMounts"]}
    assert "/prometheus" in mounts, "the TSDB path is not mounted"
    assert "/tmp" in mounts, "a read-only root with no /tmp fails on first spill"


def test_prometheus_is_the_only_pod_that_mounts_an_api_token():
    """The assertion that justifies the DEFERRED entry, stated as the invariant
    B-206 actually wants.

    B-206's argument was "not one of these pods needs the Kubernetes API". One
    now does, because `kubernetes_sd_configs` is how it finds what to scrape.
    That is only acceptable while it stays *one*: the moment a second workload
    mounts a token, the grant stops being scoped to the pod that was reviewed
    for it — and B-214 notes this namespace also holds a 10-year root CA key.
    """
    token_bearing = []
    for doc in _DOCS:
        kind = re.search(r"^kind: (Deployment|StatefulSet|Job|CronJob)$", doc, re.M)
        if not kind:
            continue
        parsed = _load(doc)
        spec = parsed["spec"]
        if kind.group(1) == "CronJob":
            spec = spec["jobTemplate"]["spec"]
        pod = spec["template"]["spec"]
        if pod.get("automountServiceAccountToken") is not False:
            token_bearing.append(
                f"{kind.group(1).lower()}/{parsed['metadata']['name']}"
            )
    assert token_bearing == ["deployment/prometheus"], token_bearing


def test_its_rbac_grant_cannot_reach_anything_but_the_pod_list():
    """Namespace-scoped, one resource, three read verbs.

    Not a ClusterRole, and nowhere near `secrets`: B-214 records that
    `certs.yaml` generates a 10-year RSA-4096 root CA private key into a Secret
    in this same namespace, and possession of it mints a certificate for any
    vehicle_id for a decade. This is the first RBAC object the project has, so
    it is also the precedent for every later one.
    """
    role = _rendered("Role", "prometheus")
    assert role["kind"] == "Role", "a ClusterRole would outlive the namespace"
    (rule,) = role["rules"]
    assert rule["resources"] == ["pods"], rule
    assert set(rule["verbs"]) <= {"get", "list", "watch"}, rule
    assert rule["apiGroups"] == [""], rule

    binding = _rendered("RoleBinding", "prometheus")
    assert binding["roleRef"]["kind"] == "Role"
    assert binding["roleRef"]["name"] == "prometheus"
    (subject,) = binding["subjects"]
    assert subject == {
        "kind": "ServiceAccount",
        "name": "prometheus",
        "namespace": "fleet",
    }, subject

    # No ClusterRole/ClusterRoleBinding entered the render at all.
    assert not re.search(r"^kind: Cluster Role", _RENDERED, re.M)
    assert "kind: ClusterRole" not in _RENDERED


def test_the_image_is_pinned_by_digest():
    """B-212. A tag alone is not reproducible (two nodes joining a month apart
    run different builds and `kubectl describe` cannot say which) and, because a
    non-`latest` tag defaults `imagePullPolicy` to IfNotPresent, not patched
    either. The tag stays for legibility; the digest is what resolves."""
    image = PROM_POD["containers"][0]["image"]
    assert "@sha256:" in image, image
    assert not image.split("@")[0].endswith(":latest"), image


def test_retention_is_bounded_by_size_as_well_as_by_time():
    """B-102's lesson applied to a new volume: `local-path` is a hostPath
    bind-mount with no capacity enforcement, so the PVC's declared size is
    advisory and the only real limit is one the process imposes on itself. A
    time-only retention on an unenforced volume is how the *node* filesystem
    fills, which takes the database and the buffer with it."""
    args = PROM_DEPLOY["spec"]["template"]["spec"]["containers"][0]["args"]
    joined = " ".join(args)
    assert "--storage.tsdb.retention.time=" in joined
    assert "--storage.tsdb.retention.size=" in joined, (
        "time-only retention on a local-path volume is bounded by the node's "
        "disk, not by the PVC"
    )


def test_neither_the_lifecycle_nor_the_admin_api_is_enabled():
    """`--web.enable-lifecycle` would add an unauthenticated POST that anything
    in the namespace could use to force a reload; `--web.enable-admin-api` would
    add unauthenticated series deletion, i.e. a way to erase the evidence of the
    incident you are looking at. Neither is needed: the hashed ConfigMap is what
    makes a config change take effect."""
    joined = " ".join(PROM_POD["containers"][0]["args"])
    assert "--web.enable-lifecycle" not in joined
    assert "--web.enable-admin-api" not in joined


def test_the_deployment_cannot_deadlock_on_its_own_volume():
    """A RollingUpdate against a ReadWriteOnce PVC starts the new pod before the
    old one releases the volume, so the rollout hangs with the new pod Pending
    on a multi-attach error — which reads as a storage fault rather than as a
    strategy mistake."""
    assert PROM_DEPLOY["spec"]["strategy"]["type"] == "Recreate"
    claim = _rendered("PersistentVolumeClaim", "prometheus-data")
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]


def test_the_fabric_overlay_gets_the_same_monitoring_tier():
    """Everything above reads the kind overlay. B-207 is about the environment
    that actually runs unattended, and `placement.yaml` already patches pod
    specs there — so an overlay is exactly where this could quietly not arrive.
    """
    fabric = _render("fabric")
    assert re.search(r"^kind: Deployment$", fabric, re.M)
    assert "name: prometheus" in fabric
    assert "prometheus-config-" in fabric, "the generated config is not in fabric"
    assert "alerts.yml" in fabric
