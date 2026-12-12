#!/usr/bin/env python3
"""Build FleetController.docx, the final technical report.

    .venv-fabric/Scripts/python.exe docs/report/build_report.py

Writes C:\\Users\\Ryan\\Documents\\Workspace\\FleetController\\FleetController.docx,
overwriting whatever is there. That overwrite is the point: the .docx is a
build artifact of this script, not a document anyone edits.

EDIT THIS SCRIPT, NEVER THE .docx. A hand-edit to the binary is lost the next
time anyone rebuilds, silently, and there is no diff to notice it by. Same
contract as midpointpres/build_deck.py.

ENVIRONMENT. Developed and verified against
C:\\Users\\Ryan\\Documents\\Workspace\\FleetController\\.venv-fabric\\Scripts\\python.exe
with python-docx 1.2.0, installed into that interpreter with

    .venv-fabric/Scripts/python.exe -m pip install python-docx

which also pulled typing_extensions 4.16.0 and resolved lxml 6.1.3. The pins
live in requirements-report.txt at the repo root, deliberately separate from
requirements-dev.txt because report generation is not on the test or CI path.

THE TWO FIGURES ARE NOT DRAWN HERE. docs/report/diagrams.py writes
fig1-node-layout.png and fig2-data-flow.png beside this file; this script only
places them. Run diagrams.py first if either is missing or stale.

WHERE THE NUMBERS COME FROM. Every measurement in this document was taken on
the FABRIC five-node RKE2 cluster and captured as raw command output under
docs/report/results/ (files 01 through 22). Nothing is estimated and nothing
came from `kind` or from local Docker. If you change a number in the prose
below, change it because the file under results/ says so, and cite the file.

AUDIENCE SPLIT, per CLAUDE.md. The comments in this file are AGENT-FACING:
dense, failure-mode-first. The report prose in the string literals is
HUMAN-FACING: short sentences, plain words, tables in preference to paragraphs,
no padding.

THE ASSERTIONS AT THE BOTTOM ARE NOT DECORATION. They re-open the written file
and check physical geometry: margins in twips, the Normal style's half-point
size in the XML, that the tables are real `<w:tbl>` elements rather than
pictures of tables, and that no inline image is wider than the text column. A
builder that prints a green line it did not actually verify is worse than no
check at all, because it converts an unnoticed defect into a believed one. Each
check therefore reads the SAVED FILE, not the in-memory document, and a failure
exits non-zero.
"""

from __future__ import annotations

import sys
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
OUT = REPO / "FleetController.docx"
# FIGURE NUMBERING. The ordinal in each filename IS the figure number used in
# this document, and the two must stay in step. Figure 1 is the data flow,
# because section 2 introduces the pipeline before it shows where the pieces
# run; Figure 2 is the node layout. An earlier revision had this inverted --
# the files were named fig1-node-layout.png and fig2-data-flow.png while the
# captions below said the opposite -- which is precisely the trap a later agent
# walks into when they open the folder and trust the filenames. The same note
# is at the top of docs/report/diagrams.py. If you reorder the figures here,
# rename the files there in the same edit.
FIG1 = HERE / "fig1-data-flow.png"      # captioned "Figure 1", section 2
FIG2 = HERE / "fig2-node-layout.png"    # captioned "Figure 2", section 2.2

# Geometry. The page is US Letter with 1 in margins, so the text column is
# EXACTLY 6.5 in. Figures are placed at 6.4 in -- the 0.1 in of slack is what
# stops a rounding difference in Word from pushing one past the right margin,
# which is the defect that made the previous version of this document look
# broken.
PAGE_W, PAGE_H = Inches(8.5), Inches(11)
MARGIN = Inches(1)
FIG_W = Inches(6.4)
BODY_PT = Pt(10)

# Palette, deliberately tiny: ink for text, one accent for headings, one muted
# grey for captions and table headers. A third accent would start to look like
# a status colour and mean something it does not.
INK = RGBColor(0x1A, 0x1D, 0x24)
ACCENT = RGBColor(0x1F, 0x4E, 0x79)
MUTED = RGBColor(0x5B, 0x63, 0x72)


# --------------------------------------------------------------------------- #
# Document helpers
# --------------------------------------------------------------------------- #
def setup(doc: Document) -> None:
    """Page geometry and the base text style.

    The font size is set on the `Normal` STYLE rather than on each run. Setting
    runs individually looks identical in a spot check and then fails the moment
    anything is added without the formatting -- a table cell, an empty
    paragraph, a caption -- and the document quietly mixes 10 pt and 11 pt.
    Setting the style once makes 10 pt the default everything inherits.
    """
    for section in doc.sections:
        section.page_width, section.page_height = PAGE_W, PAGE_H
        section.top_margin = section.bottom_margin = MARGIN
        section.left_margin = section.right_margin = MARGIN

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = BODY_PT
    normal.font.color.rgb = INK
    # East-Asian font name has to be set in the XML too, or Word substitutes a
    # different face for any character it decides is not Latin -- which here
    # includes the arrows and middots used throughout the tables.
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    pf = normal.paragraph_format
    pf.space_after = Pt(4)
    pf.space_before = Pt(0)
    pf.line_spacing = 1.08

    # Heading sizes are pulled DOWN from the python-docx defaults (Heading 1 is
    # 16 pt out of the box). At default sizes the eight sections alone eat most
    # of a page of the 6-8 page budget.
    for name, size, space_before in (("Heading 1", 13, 10),
                                      ("Heading 2", 11, 8),
                                      ("Heading 3", 10, 6)):
        st = doc.styles[name]
        st.font.size = Pt(size)
        st.font.color.rgb = ACCENT
        st.font.bold = True
        st.font.name = "Calibri"
        st.paragraph_format.space_before = Pt(space_before)
        st.paragraph_format.space_after = Pt(3)
        st.paragraph_format.keep_with_next = True


def h(doc: Document, text: str, level: int = 1):
    """A REAL heading style, not bold body text.

    Real styles are what give the document a navigation pane and a usable
    outline; bold runs look the same on paper and are useless in Word.
    """
    return doc.add_heading(text, level=level)


def p(doc: Document, text: str, *, size=None, color=None, italic=False,
      space_after=None, align=None):
    para = doc.add_paragraph()
    run = para.add_run(text)
    if size:
        run.font.size = size
    if color:
        run.font.color.rgb = color
    run.font.italic = italic
    if space_after is not None:
        para.paragraph_format.space_after = space_after
    if align is not None:
        para.alignment = align
    return para


def bullets(doc: Document, items) -> None:
    for item in items:
        para = doc.add_paragraph(style="List Bullet")
        para.add_run(item)
        para.paragraph_format.space_after = Pt(2)


def table(doc: Document, headers, rows, *, widths=None, font_pt=9) -> None:
    """A REAL Word table.

    `style="Table Grid"` gives it visible borders and, more importantly, makes
    it a genuine `<w:tbl>` the reader can select, sort and copy out of. The
    previous version of this document shipped its component inventory as part
    of a PNG, which is why that inventory could not be read at 100% zoom and
    could not be searched at all.

    Column widths are set on EVERY cell, not on the column. python-docx writes
    column widths in a way Word frequently ignores in favour of autofit; the
    per-cell width is the one that survives.
    """
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.LEFT
    t.autofit = False
    for i, head in enumerate(headers):
        cell = t.rows[0].cells[i]
        cell.text = ""
        run = cell.paragraphs[0].add_run(head)
        run.bold = True
        run.font.size = Pt(font_pt)
        run.font.color.rgb = ACCENT
        cell.paragraphs[0].paragraph_format.space_after = Pt(1)
    for row in rows:
        cells = t.add_row().cells
        for i, value in enumerate(row):
            cells[i].text = ""
            run = cells[i].paragraphs[0].add_run(str(value))
            run.font.size = Pt(font_pt)
            cells[i].paragraphs[0].paragraph_format.space_after = Pt(1)
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = w
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def figure(doc: Document, path: Path, caption: str) -> None:
    """Place a PNG at 6.4 in with a caption beneath it.

    Width is given explicitly on every insert. Without it python-docx uses the
    image's own pixel size and dpi, and a 200 dpi figure lands at whatever
    width it happens to be -- which is how a figure ends up past the margin.
    """
    if not path.exists():
        raise SystemExit(
            f"missing figure {path}. Run "
            f".venv-fabric/Scripts/python.exe docs/report/diagrams.py first; "
            f"this script places the PNGs, it does not draw them."
        )
    doc.add_picture(str(path), width=FIG_W)
    doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    cap = p(doc, caption, size=Pt(9), color=MUTED, italic=True,
            align=WD_ALIGN_PARAGRAPH.CENTER)
    cap.paragraph_format.space_after = Pt(8)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #
def build() -> Document:
    doc = Document()
    setup(doc)

    # ---- 1. FRONT MATTER -------------------------------------------------
    # Solo author. No co-author line, no acknowledgement of an assistant: the
    # human is the author of this report.
    title = p(doc, "FleetController \u2014 Final Technical Report",
              size=Pt(20), color=ACCENT)
    title.runs[0].bold = True
    title.paragraph_format.space_after = Pt(2)
    p(doc, "Ryan Fioravanti", size=Pt(11))
    p(doc, "12 December 2026", size=Pt(10), color=MUTED)
    p(doc,
      "Every measurement in this report was taken on the FABRIC five-node "
      "RKE2 cluster (Kubernetes v1.36.7+rke2r1, Ubuntu 22.04.5), not on a "
      "laptop and not under Docker Compose.",
      size=Pt(9), color=MUTED, space_after=Pt(1))
    p(doc,
      "Provenance: the measured workloads run image tag "
      "sha-c628ecd6bb055c88c190467e649e7990ce2cd08f (commit c628ecd), three "
      "commits behind the branch head 6fc3f1c. Raw command output for every "
      "figure quoted here is committed under docs/report/results/.",
      size=Pt(9), color=MUTED, space_after=Pt(10))

    # ---- 2. OVERVIEW -----------------------------------------------------
    # Prose on purpose, and the only place in the document where prose beats a
    # table. Keeps the voice of the original document's opening paragraph.
    h(doc, "1. Overview", 1)
    p(doc,
      "FleetController turns a fleet of vehicles into something you can "
      "actually watch. Each car reports its own telemetry once a second \u2014 "
      "speed, coolant temperature, battery voltage, fuel level and the rest "
      "\u2014 and the platform turns that stream into live dashboards, "
      "automatic trip logs, and early warning when something is going wrong. "
      "An engine running hot, a battery that is fading, a diagnostic trouble "
      "code the driver has not noticed yet: the system raises these as alerts "
      "instead of leaving them buried in raw data. Who sees what is part of "
      "the design rather than an afterthought. A driver sees only their own "
      "vehicles; an administrator sees the whole fleet. Every device proves "
      "who it is with its own certificate before a single reading is "
      "accepted, so a reading in the database can always be traced back to "
      "the vehicle that produced it.")

    # ---- 3. ARCHITECTURE -------------------------------------------------
    h(doc, "2. Architecture", 1)
    p(doc,
      "Telemetry travels one way: from the vehicles, through a mutual-TLS "
      "front door, into a durable buffer, out to a writer, and into a "
      "time-series database that the read path queries. Each hop is a "
      "separate workload so each can fail and scale on its own.")
    figure(doc, FIG1, "Figure 1 \u2014 the telemetry pipeline, from vehicle "
                      "to browser.")

    h(doc, "2.1 Components", 2)
    # Replaces the inventory that used to be fused into a PNG. Counts are the
    # observed baseline from docs/report/results/02- and 03-.
    table(doc,
          ["Component", "Kind", "Replicas", "Node tier", "Storage"],
          [["ingest", "Deployment", "4 (HPA 2\u21924)", "edge", "\u2014"],
           ["sim-car", "StatefulSet", "3 \u2192 50", "pipeline", "\u2014"],
           ["processor", "Deployment", "1 (KEDA 1\u21926 configured)",
            "pipeline", "\u2014"],
           ["nats", "StatefulSet", "1", "pipeline", "5Gi"],
           ["timescaledb", "StatefulSet",
            "1 + postgres-exporter sidecar", "state", "20Gi"],
           ["fleet-api", "Deployment", "2", "pipeline", "\u2014"],
           ["web-ui", "Deployment", "2", "pipeline", "\u2014"],
           ["grafana", "Deployment", "1", "pipeline", "\u2014"],
           ["prometheus", "Deployment", "1 (Pending)", "unscheduled",
            "8Gi, unbound"],
           ["pg-backup", "CronJob 17 3 * * *", "\u2014", "pipeline", "20Gi"],
           ["migrate", "Job", "runs once", "state", "\u2014"]],
          widths=[Inches(1.2), Inches(1.5), Inches(1.7), Inches(1.0),
                  Inches(1.1)])

    h(doc, "2.2 Where things run", 2)
    figure(doc, FIG2, "Figure 2 \u2014 the five FABRIC nodes and what runs on "
                      "each.")
    p(doc,
      "Nodes are labelled by tier and workloads are pinned with node "
      "selectors, so placement is a property of the manifests rather than of "
      "the scheduler's mood. Ingest sits on the edge node because that is "
      "where devices arrive. The simulators sit on the pipeline tier "
      "deliberately, so their traffic crosses the network to reach ingest "
      "instead of becoming a loopback call. The database is the only "
      "deliberate resident of the state node, and that node carries a taint "
      "so nothing else can land on it by accident.")

    # ---- 4. POD GROUPING -------------------------------------------------
    h(doc, "3. Pod grouping and sidecar choices", 1)
    p(doc,
      "The ingest pod is the important one. It holds two containers, Envoy "
      "and ingest-api, and ingest-api binds 127.0.0.1 only. Because both "
      "containers share one network namespace, Envoy can reach the "
      "application and nothing else in the cluster can. \u201cThe API is only "
      "reachable through Envoy\u201d is therefore a property of how the pod is "
      "built, not a rule someone has to keep enforcing in a policy file. "
      "Envoy terminates mutual TLS, requires a client certificate, and the "
      "application checks that the certificate's Common Name matches the "
      "vehicle named in the body \u2014 so a valid device cannot submit "
      "another device's data.")
    p(doc,
      "The database pod carries a second container, the Postgres exporter, "
      "for the same reason: it needs a local connection to the database and "
      "has no reason to be reachable from anywhere else.")
    p(doc,
      "The simulated fleet is a StatefulSet rather than a Deployment, and "
      "that choice carries the identity model. A StatefulSet gives each pod a "
      "stable ordinal name, and that name is the vehicle identity: the pod "
      "name, the certificate Common Name and the vehicle_id in the database "
      "are the same string. Certificates are issued per pod at mount time by "
      "the cert-manager CSI driver, so pod sim-car-7 receives the certificate "
      "for sim-car-7 and no other. A Deployment cannot express that. Its pods "
      "get random names, so there is nothing stable for a certificate to be "
      "issued against and nothing for a foreign key to point at.")
    p(doc,
      "Sidecars were deliberately not used elsewhere. The stream processor, "
      "fleet-api and web-ui are single-container pods: nothing in them needs "
      "a loopback-only neighbour, and a sidecar that is not load-bearing is "
      "just another container to patch.")

    # ---- 5. SERVICES AND ROUTING ----------------------------------------
    h(doc, "4. Services and routing", 1)
    # Ports, types and cluster IPs from docs/report/results/06-.
    table(doc,
          ["Service", "Type", "Port(s)", "Who reaches it"],
          [["ingest", "NodePort", "8443:30443/TCP",
            "the vehicles, from outside the cluster"],
           ["ingest-metrics", "ClusterIP", "9100/TCP", "Prometheus"],
           ["nats", "ClusterIP", "4222, 8222/TCP",
            "ingest, the processor, KEDA"],
           ["timescaledb", "ClusterIP (headless)", "5432, 9187/TCP",
            "the processor, fleet-api, backups"],
           ["fleet-api", "ClusterIP", "8081/TCP", "the ingress controller"],
           ["web-ui", "ClusterIP", "8080/TCP", "the ingress controller"],
           ["grafana", "ClusterIP", "3000/TCP", "the ingress controller"],
           ["prometheus", "ClusterIP", "9090/TCP",
            "nothing yet \u2014 the pod is unscheduled"],
           ["sim-car", "ClusterIP (headless)", "9101/TCP", "Prometheus"]],
          widths=[Inches(1.2), Inches(1.5), Inches(1.3), Inches(2.5)])
    p(doc,
      "Port 30443 is the only externally published port in the system. "
      "Everything else is cluster-internal. Nothing may be placed in front of "
      "that port to terminate TLS: a proxy there strips the client "
      "certificate, ingest then sees an anonymous request, and the identity "
      "model collapses quietly rather than loudly. That is why ingest is a "
      "NodePort service and deliberately not behind the ingress controller.")

    h(doc, "4.1 The single ingress", 2)
    table(doc,
          ["Path", "Backend", "Serves"],
          [["/api", "fleet-api:8081", "the read API, scope enforced in SQL"],
           ["/grafana", "grafana:3000", "the dashboards"],
           ["/", "web-ui:8080", "the fleet grid"]],
          widths=[Inches(1.0), Inches(1.7), Inches(3.8)])
    p(doc,
      "One Ingress object serves three backends. Traffic between workloads is "
      "default-deny: every flow that exists has an explicit NetworkPolicy "
      "allowing it, and anything not named cannot connect. Ingest, fleet-api "
      "and web-ui each carry a PodDisruptionBudget with minAvailable 1, so a "
      "node drain cannot take the whole of any of them out at once.")

    # ---- 6. SCALING AND SELF-HEALING ------------------------------------
    h(doc, "5. Scaling and self-healing results", 1)
    p(doc,
      "The fleet was ramped 3 \u2192 10 \u2192 25 \u2192 50 vehicles on the "
      "live cluster, holding three minutes at each step. Rates are measured "
      "against the database's own clock over a 60-second window; freshness is "
      "the age of the newest row at the end of that window.")
    table(doc,
          ["Fleet", "sim-car", "processor", "ingest", "ingest CPU",
           "lag", "rows/sec", "behind (s)"],
          [["3", "3/3", "1", "4/4", "84%", "2", "29.80", "1.97"],
           ["10", "10/10", "1", "4/4", "92\u219294%", "9\u21928", "99.49",
            "1.56"],
           ["25", "25/25", "1", "4/4", "89\u219291%", "25\u219221", "250.02",
            "2.01"],
           ["50", "50/50", "1", "4/4", "89\u2192101%", "51\u219228", "502.72",
            "1.28"]],
          widths=[Inches(0.55), Inches(0.75), Inches(0.8), Inches(0.65),
                  Inches(0.95), Inches(0.75), Inches(0.9), Inches(0.9)],
          font_pt=9)
    bullets(doc, [
        "Throughput is linear at about 10.0 readings per second per vehicle "
        "(9.93, 9.95, 10.00, 10.05 across the four steps), which is what one "
        "sample per second of ten metrics predicts.",
        "All 50 pods reached Running within about 50 seconds of the scale "
        "command, split exactly 25/25 across the two pipeline workers, each "
        "with its own certificate.",
        "No 503 responses occurred at any point in the ramp, measured from "
        "the server's own counters rather than from log text.",
        "`./fc.sh k8s-scale 51` refused with exit code 2. The seed migration "
        "defines sim-car-0 to sim-car-49 and readings.vehicle_id is a foreign "
        "key, so a 51st vehicle would be accepted by ingest and then dropped "
        "by the processor with nothing reporting the loss.",
    ])
    p(doc,
      "KEDA did not move the processor off one replica at any point in the "
      "ramp, and that is the system working rather than a misconfiguration. "
      "Peak queue depth at 50 vehicles was 51 messages against a scaling "
      "threshold of 500: one replica absorbed a sixteen-fold increase in "
      "fleet size.")

    # Two KEDA results, at two load levels. Both are real and the report
    # carries both: the organic one is the more interesting because nobody
    # arranged it, and the forced one is the only time the autoscaler was
    # pushed deliberately. Sources: docs/report/results/19-persist-timescaledb.txt
    # (organic, 1->2 at 700) and 25-keda-scaleup.txt (forced, 1->4 at 3,383).
    h(doc, "5.1 Making the autoscaler work", 2)
    p(doc,
      "The autoscaler was observed scaling out twice, at two different load "
      "levels. The first was not arranged. Restarting the database (section 6) "
      "stalled the writer, the queue reached 700, and KEDA added a second "
      "replica on the other pipeline node, returning to one after the "
      "cooldown.")
    p(doc,
      "The second was deliberate. To build a queue large enough to demand the "
      "full range, the consumer was stopped for about two minutes while 50 "
      "vehicles kept reporting. The queue grew almost perfectly linearly "
      "\u2014 300, 647, 997, 1,344, 1,694, 2,044, 2,394, 2,744 and 3,092 "
      "messages over 126 seconds, which is about 25 messages a second, exactly "
      "what 50 vehicles batching every two seconds should produce.")
    p(doc,
      "On restart the queue stood at 3,383 and KEDA scaled the writer to four "
      "replicas. It asked for six \u2014 the threshold is 500 messages per "
      "replica \u2014 but never got there, and the reason is a better result "
      "than reaching six would have been. A single replica cleared about 1,200 "
      "messages in nine seconds, and the queue was essentially empty by the "
      "time the fourth pod was running, so the next recomputation fifteen "
      "seconds later saw nothing left to scale for. The system cleared the "
      "backlog faster than its own autoscaler could finish reacting. The "
      "configured range is 1 to 6; the observed range is 1 to 4.")
    p(doc,
      "One note on method. The project's own runbook forces this condition by "
      "deleting the writer's NetworkPolicy. That was deliberately not done: it "
      "removes a live security control from a running cluster to produce a "
      "demonstration number. The queue was built by pausing the autoscaler "
      "instead, which changes no manifest and is undone by removing a single "
      "annotation. The NetworkPolicy was never touched, and the restore "
      "capture proves it \u2014 the policy still carries its original creation "
      "timestamp from the day before this work began.")

    h(doc, "5.2 Killing a pod under load", 2)
    p(doc,
      "Two pods were deleted while 50 vehicles were reporting at roughly 500 "
      "readings per second: the processor, and the ingest pod that was "
      "carrying about 62% of all traffic. Loss was checked by building a "
      "per-second histogram of reading timestamps across each outage, not by "
      "watching the row count rise.")
    table(doc,
          ["Pod killed", "Time to Ready", "Peak queue", "Redelivered",
           "Rows lost", "Seconds missing"],
          [["processor", "2 s [1]", "30", "0", "0", "0 of 174"],
           ["ingest", "11 s [2]", "20", "0", "0", "0 of 184"]],
          widths=[Inches(1.1), Inches(1.1), Inches(0.9), Inches(1.0),
                  Inches(0.8), Inches(1.4)])
    p(doc,
      "[1] The processor carries a liveness probe only, by design: its "
      "metrics server runs on a separate thread, so a readiness check would "
      "answer even with a stalled consumer loop. Ready therefore fires when "
      "the container starts, not when the pipeline resumes. The queue trace "
      "shows consumption resumed within about ten seconds.",
      size=Pt(9), color=MUTED, space_after=Pt(1))
    p(doc,
      "[2] A genuine two-container readiness figure \u2014 both containers "
      "passed their probes. The two numbers measure different things and are "
      "not comparable.",
      size=Pt(9), color=MUTED, space_after=Pt(8))

    # ---- 7. PERSISTENCE --------------------------------------------------
    h(doc, "6. Persistence design and verification", 1)
    table(doc,
          ["Claim", "Size", "StorageClass", "Node", "Holds"],
          [["data-timescaledb-0", "20Gi", "local-path", "state-1",
            "the hypertable and its aggregates"],
           ["data-nats-0", "5Gi", "local-path", "a pipeline worker",
            "the JetStream message buffer"],
           ["pg-backup", "20Gi", "local-path", "a pipeline worker",
            "nightly pg_dump output, 7-day retention"],
           ["prometheus-data", "8Gi", "none named", "unbound",
            "nothing \u2014 the claim never bound"]],
          widths=[Inches(1.5), Inches(0.6), Inches(1.1), Inches(1.3),
                  Inches(2.0)])
    p(doc,
      "The buffer and the backup were deliberately moved off the database's "
      "node. A buffer that shares a disk with the database it protects is not "
      "a buffer, and a backup stored on the node whose loss triggers the "
      "restore is not a backup.")

    h(doc, "6.1 The retention ladder", 2)
    table(doc,
          ["Table", "Granularity", "Chunking", "Retained"],
          [["readings", "every reading", "2-hour chunks, compressed after 24 h",
            "7 days"],
           ["readings_1m", "1-minute rollup", "continuous aggregate",
            "90 days"],
           ["readings_1h", "1-hour rollup", "built from readings_1m",
            "365 days"]],
          widths=[Inches(1.2), Inches(1.4), Inches(2.6), Inches(1.3)])
    p(doc,
      "The 2-hour chunk interval is set by migration 004 and supersedes the "
      "1-day value in migration 001. Raw readings are therefore cheap to "
      "query for a day, cheap to store for a week, and still answerable for a "
      "year through the rollups.",
      size=Pt(9), color=MUTED, space_after=Pt(8))

    h(doc, "6.2 Restarting the stateful pods under load", 2)
    p(doc,
      "Both stateful pods were deleted while 50 vehicles were reporting.")
    table(doc,
          ["Pod restarted", "Volume", "Ready", "Rows before \u2192 after",
           "Lost", "Peak queue", "503s", "Seconds missing"],
          [["timescaledb-0", "pvc-2379e364, unchanged", "10 s",
            "3,273,880 \u2192 3,301,720", "0", "700", "0", "0 of 115"],
           ["nats-0", "pvc-df4f6acc, unchanged", "8 s",
            "3,504,440 \u2192 3,533,440", "0", "19", "43", "0 of 117"]],
          widths=[Inches(0.9), Inches(1.3), Inches(0.5), Inches(1.3),
                  Inches(0.4), Inches(0.65), Inches(0.4), Inches(0.95)],
          font_pt=8)
    bullets(doc, [
        "The processor retried the database instead of dying. Its restart "
        "count stayed at zero and it was the same pod throughout.",
        "The migration ledger still held its four rows with timestamps from "
        "before the restart \u2014 the strongest evidence that the same "
        "volume came back, because a pod starting on an empty disk would have "
        "re-run the migrations and rewritten them.",
        "The message stream survived the broker restart intact: the first "
        "sequence number was still 1, so nothing was discarded; the last had "
        "advanced from 175,212 to 175,779; the durable consumer was recovered "
        "from disk; and the stream still carried one subject per vehicle.",
        "The 43 rejections during the broker restart were the contract "
        "working, not a failure. With no broker, ingest refused data it could "
        "not durably store and answered 503 with Retry-After. All 50 "
        "simulators buffered and resent. Not one simulator restarted and not "
        "one reading was lost.",
    ])
    p(doc,
      "That refusal is affordable because each vehicle holds 20,000 readings "
      "locally. At ten readings per second that is 33 minutes and 20 seconds "
      "of tolerance per device, and it does not shrink as the fleet grows "
      "because the buffer is per vehicle. The 8-second and 10-second outages "
      "measured here used roughly half a percent of that budget.")
    # THIS SECTION WAS REWRITTEN AND THE OLD VERSION WAS WRONG. It said replay
    # "is not demonstrated by these results", on the strength of the
    # num_redelivered gauge reading 0 at every sample. The gauge is
    # instantaneous and the three redeliveries were acknowledged between two
    # samples 8 s apart. The cumulative counters settle it; the full forensic
    # trail, including the value of that difference in every earlier capture,
    # is the addendum in docs/report/results/26-jetstream-replay.txt. Do not
    # revert this to the old wording on the strength of the gauge.
    h(doc, "6.3 Replay, and how it was nearly missed", 2)
    p(doc,
      "JetStream redelivers any message a consumer failed to acknowledge. "
      "That guarantee was observed, but not where it was looked for.")
    p(doc,
      "The obvious measurement says it never happened: the broker's redelivery "
      "count read zero at every sample of all five failure injections. That "
      "measurement is misleading. It is an instantaneous gauge \u2014 it counts "
      "messages that are redelivered and still unacknowledged at the moment "
      "you look \u2014 and the samples here are eight to fifteen seconds apart.")
    p(doc,
      "The durable consumer also keeps two counters that only ever increase: "
      "the number of deliveries it has made, and how far through the stream it "
      "has reached. On a consumer that has never redelivered anything, these "
      "are equal. On this one they differ by exactly three. Diffing every "
      "capture taken during this work locates when that gap opened: it is "
      "absent from every measurement up to and including the two pod kills, it "
      "appears in the capture taken immediately after the database restart, "
      "and it has not moved since \u2014 through the broker restart, through the "
      "autoscaler experiment, and through more than fifty thousand further "
      "messages.")
    p(doc,
      "So three messages were replayed, during the database restart, and the "
      "mechanism is the designed one. The writer was alive and holding "
      "delivered messages but could not commit their rows, so it could not "
      "acknowledge them. Three deliveries passed the 30-second deadline, the "
      "broker sent them again, and the writer inserted them a second time "
      "against the unique index, which discarded them. At-least-once delivery "
      "became effectively-once storage, and the duplicate count across four "
      "million rows is zero.")
    p(doc,
      "Two honest qualifications. Three messages is a small sample, and it was "
      "found by accounting after the fact rather than by a designed test.")
    p(doc,
      "And the designed test could not have found it. The two-minute outage in "
      "section 5.1 was expected to force replay, because it is four times the "
      "acknowledgement deadline. It did not, for a structural reason worth "
      "recording: pausing the consumer to zero replicas removes the consumer "
      "entirely, so nothing is in flight and nothing can miss a deadline. The "
      "count of unacknowledged deliveries was zero at every sample of that "
      "outage. The runbook method this project declined to use \u2014 severing the "
      "writer's path to the database while leaving it running \u2014 is precisely "
      "the condition that produces replay. The safer choice is the reason the "
      "experiment could not show it.")
    p(doc,
      "Recommendation for anyone measuring this again: compare the consumer's "
      "cumulative delivery count against its stream position. Do not sample "
      "the redelivery gauge.",
      size=Pt(9), color=MUTED, space_after=Pt(8))
    p(doc,
      "The data tier remains a deliberate single point of failure. The "
      "database runs on one node with one copy of its data. Losing that node "
      "means restoring from the nightly backup, which is why the backup was "
      "moved onto a different node than the database.")

    # ---- 8. LIMITATIONS --------------------------------------------------
    h(doc, "7. Known limitations and future work", 1)
    table(doc,
          ["Limitation", "Status and planned work"],
          [["No identity provider is deployed.",
            "Keycloak exists only in the Compose stack; the Kubernetes base "
            "states plainly that it is not included because the code does "
            "not exist. The read API's token checks and row-level security "
            "have no issuer in front of them yet."],
           ["Prometheus has never run on this cluster.",
            "Its claim names no StorageClass and RKE2 ships no default one, "
            "so the pod stayed Pending for 24 hours. The fix is already "
            "written into the FABRIC overlay but has not been applied to the "
            "live cluster."],
           # Both rows rewritten after the autoscaler experiment and the
           # redelivery forensics. The old text said 1->2 and "replay
           # untested"; both are now false. See
           # docs/report/results/25-keda-scaleup.txt and
           # 26-jetstream-replay.txt.
           ["The autoscaler was observed at 1\u21924 of a configured 1\u21926.",
            "Not a gap so much as a characterisation. A 3,383-message backlog "
            "drained faster than the fifteen-second polling interval could "
            "escalate, so the demand for six replicas had already fallen away "
            "before six existed. Reaching six would need a backlog that "
            "outlasts the writer's ability to clear it."],
           ["Replay is confirmed, but on three messages.",
            "Three redeliveries were observed during the database restart, "
            "with zero duplicate rows written as a result. A larger, designed "
            "test would need an outage that keeps the writer running while "
            "blocking its path to the database, rather than one that stops the "
            "writer altogether."],
           ["Ingest has no headroom above 50 vehicles.",
            "Its autoscaler is capped at four replicas and was already at "
            "four with three vehicles. The node was not the constraint; the "
            "cap was."],
           ["Two of four ingest pods served all the traffic.",
            "Kubernetes picks a backend once per connection, and the "
            "simulators hold long-lived TLS connections, so the assignment "
            "froze. Self-healing restored the replica count but not the "
            "distribution \u2014 the replacement pod received nothing. No "
            "data was lost."],
           ["The data tier is one node.",
            "Accepted by design. Recovery is the nightly backup, which now "
            "runs on a different node than the database."],
           ["About 0.14% of seconds carry 490 readings, not 500.",
            "Traced to the simulators' own sampling cadence, not to the "
            "pipeline: the pattern appears in quiet windows with no failure "
            "injected, and no second ever exceeds 500."],
           ["Sealed secrets are planned, not deployed.",
            "The manifest entry is commented out and nothing installs the "
            "controller; the database secret is created imperatively by the "
            "bring-up script."],
           ["The fleet cannot exceed 50 vehicles.",
            "The seed migration defines sim-car-0 to sim-car-49 and the "
            "scale command refuses anything higher. Raising it means "
            "extending that migration first."],
           ["Envoy does not reload its certificate.",
            "It reads the file once at startup, so a renewal is not picked "
            "up until the pod restarts. The planned fix is secret discovery "
            "with a watched directory."],
           ["The root certificate authority key lives in the application "
            "namespace.",
            "Anything that can read secrets in that namespace can mint a "
            "device identity. Moving it out is tracked work."]],
          widths=[Inches(2.0), Inches(4.4)], font_pt=9)

    # Heading 1, NOT Heading 2. As a Heading 2 this nested inside section 7 in
    # Word's navigation pane, so a closing note about the whole report read as
    # a subsection of "Known limitations and future work" -- which looks like a
    # filing error in an otherwise well-structured document.
    h(doc, "How to regenerate this report", 1)
    p(doc,
      "This document is built by docs/report/build_report.py; the two figures "
      "are drawn by docs/report/diagrams.py; and every number quoted above is "
      "traceable to the raw command output captured under "
      "docs/report/results/, which holds the verbatim stdout of each "
      "measurement together with the command, the UTC timestamp and the "
      "cluster it was taken from.",
      size=Pt(9), color=MUTED)
    return doc


# --------------------------------------------------------------------------- #
# Assertions. These re-open the SAVED FILE. See the docstring: a check that
# runs against the in-memory document proves nothing about what landed on disk.
# --------------------------------------------------------------------------- #
def verify(path: Path) -> bool:
    doc = Document(str(path))
    ok = True

    def report(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {detail}")

    # 1. Margins, all four, on EVERY section. Checking only section 0 misses a
    # second section added later with Word's defaults, which is exactly the
    # kind of drift that reaches a printer unnoticed. 1 inch == 1440 twips.
    for i, s in enumerate(doc.sections):
        got = {"top": s.top_margin.twips, "bottom": s.bottom_margin.twips,
               "left": s.left_margin.twips, "right": s.right_margin.twips}
        report(f"section {i} margins",
               all(v == 1440 for v in got.values()),
               f"{got} twips (expected 1440 each)")

    # 2. Body size, checked TWICE and deliberately so. The python-docx property
    # and the underlying w:sz can disagree -- the property can read as unset
    # while the XML carries a value, or a style can inherit a size the object
    # model reports as None. Both must say 10 pt / 20 half-points.
    normal = doc.styles["Normal"]
    sz = normal.element.rPr.find(qn("w:sz"))
    xml_val = sz.get(qn("w:val")) if sz is not None else None
    report("Normal style font size",
           normal.font.size == Pt(10) and xml_val == "20",
           f"property={normal.font.size.pt if normal.font.size else None} pt, "
           f"XML w:sz={xml_val} half-points (expected 10 pt / 20)")

    # 3. Real tables, not pictures of tables. Both the object model and the raw
    # XML are checked: the agreed scope says these must be genuine Word tables,
    # and the defect being guarded against is a previous version that shipped
    # its component inventory inside a PNG.
    xml = doc.element.xml
    report("real Word tables",
           len(doc.tables) > 0 and "<w:tbl" in xml,
           f"{len(doc.tables)} tables, <w:tbl> present in XML: "
           f"{'<w:tbl' in xml}")

    # 4. No inline image wider than the text column. The page is 8.5 in with
    # 1 in margins, so anything over 6.5 in overflows the right margin.
    widths = [sh.width.inches for sh in doc.inline_shapes]
    report("inline image widths",
           all(w <= 6.5 + 1e-6 for w in widths) and len(widths) > 0,
           f"{[round(w, 3) for w in widths]} in (limit 6.5)")
    return ok


if __name__ == "__main__":
    document = build()
    document.save(str(OUT))
    print(f"wrote {OUT}  ({OUT.stat().st_size:,} bytes)")
    print("verifying the written file:")
    if not verify(OUT):
        # Non-zero exit, deliberately. A report that silently fails its own
        # geometry checks is worse than no report: it looks finished.
        raise SystemExit("document verification FAILED -- see the lines above")
    print("all checks passed")
