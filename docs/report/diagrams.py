#!/usr/bin/env python3
"""Draw the two figures for the FleetController technical report.

    .venv-fabric/Scripts/python.exe docs/report/diagrams.py

Writes, beside this file:
    docs/report/fig1-data-flow.png     the telemetry pipeline, step by step
    docs/report/fig2-node-layout.png   the five-node FABRIC topology

FIGURE NUMBERING -- read this before renaming anything.
The ordinal in each FILENAME is the figure number used in FleetController.docx,
and the two must stay in step. fig1 is the data-flow diagram because section 2
of the report introduces the pipeline before it shows where the pieces run;
fig2 is the node layout. An earlier revision had this inverted -- the files
were named fig1-node-layout.png and fig2-data-flow.png while the document
captioned them the other way round -- which is exactly the trap a later agent
walks into. docs/report/build_report.py carries the same note beside its two
add_picture calls. If you change the order of the figures in the document,
change the filenames here in the same edit.

The exact interpreter this was developed and verified against is
C:\\Users\\Ryan\\Documents\\Workspace\\FleetController\\.venv-fabric\\Scripts\\python.exe
(matplotlib 3.11.2). Only matplotlib and the standard library are used --
deliberately NOT python-docx, which belongs to docs/report/build_report.py and
is not installed in that interpreter. Keep this script importing nothing the
venv lacks, or regenerating a figure turns into a dependency problem.

Regenerating is cheap, so EDIT THIS FILE rather than the PNGs -- a hand-edited
PNG is lost the next time anyone rebuilds. Same contract as
midpointpres/build_deck.py, whose conventions this file reuses on purpose:

  * a narrow named palette, because a status colour that also appears
    decoratively stops meaning anything;
  * SOLID = built and running, DASHED GREY = planned or not running. Status is
    part of the drawing, so a reader cannot mistake an aspiration for a
    deployment without reading a caption.

EVERY FACT IS CITED IN A COMMENT where it is drawn, naming the manifest, the
migration or the results file that proves it. That is not decoration. These
replace an earlier pair of figures that asserted things the cluster does not
do: a Keycloak box, nats and pg-backup on the state node, sim-car as a
Deployment, a reserved /auth route, and a 1-day chunk interval. A future agent
"tidying up" without the citations would restore the wrong version. If you
change a box, change its comment.

RULE FOR SCHEMA AND CONFIG NUMBERS: take the value from the LAST migration or
manifest that sets it, never the first. db/migrations/001_init.sql:41 creates
`readings` with a 1-day chunk interval and 004 overrides it to 2 hours; a
figure built from 001 alone is wrong, and 001:35 even says so.

--------------------------------------------------------------------------- #
WHY THERE IS A LAYOUT ENGINE IN HERE AND NOT A TABLE OF CONSTANTS
--------------------------------------------------------------------------- #
The first version of this file positioned every box with a hand-tuned constant
and every label was assumed to fit. It did not: nine separate collisions
shipped in the first render -- text printed across other text, labels crossing
box borders, a caption lying over two boxes, and a whole stage overlapping the
legend. All of them had the same root cause, which is that a constant encodes
what the author believed the text measured rather than what it actually
measures.

So text is MEASURED, not estimated. `Ruler` asks the live Agg renderer for the
pixel width of a string at its real font size and converts that to drawing
units; `Ruler.wrap` greedily breaks a paragraph to a given box width using
those measurements. Boxes then report the height their text actually needed,
and rows advance a y-cursor by that height plus a gap.

THE FAILURE THIS PREVENTS, stated plainly for whoever edits a label next: add
one word to a label laid out with constants and it silently overlaps its
neighbour, and nobody notices until a human opens the PNG. Add one word here
and the box simply grows, pushing what follows down. If the growth runs off the
bottom of the figure, `fits()` raises with the name of the figure and the
overflow in inches, so the failure is loud and specific instead of silent and
visual.

Two rules that go with it:
  * never draw text at a width greater than (box width - 2 * PAD). Pass the box
    width to the drawing helper and let it wrap.
  * never place a row at an absolute y. Take the y the previous row returned.

--------------------------------------------------------------------------- #
GEOMETRY IS A HARD CONSTRAINT, NOT A PREFERENCE
--------------------------------------------------------------------------- #
The report page is US Letter, 8.5 in wide, 1 in margins, so the text column is
EXACTLY 6.5 in. The figure these replace was 6.52 in and overflowed the right
margin -- the symptom is a document that looks broken rather than an image that
looks wide. Both figures are therefore drawn narrow, saved at 200 dpi, and then
the WRITTEN FILE is re-read and its pixel width asserted. See the FIG_W comment
for why the figure is 6.32 in and not 6.4 in; the short version is that
bbox_inches="tight" does not trim these figures at all, so the saved width is
always figsize plus twice the pad.

LEGIBILITY RULE: nothing below 7.5 pt. The report body is 10 pt and these are
placed at natural size, so the point sizes here are what a reader sees. Fewer
words beats smaller type -- if a fact does not fit, it belongs in the report
prose or in one of the real Word tables, not in 6 pt type in a picture.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

# Agg, set before pyplot is imported: this runs headless and must never try to
# open a window. A backend that wants a display fails at import time with "no
# display name and no $DISPLAY environment variable", which reads like a broken
# matplotlib installation rather than a backend choice.
matplotlib.use("Agg")

import matplotlib.image as mpimg  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch  # noqa: E402

HERE = Path(__file__).resolve().parent
DPI = 200
MAX_IN = 6.4   # the hard limit the saved file must not exceed
PAD_IN = 0.02  # savefig pad_inches

# WHY THE FIGURE IS 6.32 in WIDE AND NOT 6.4 in. Do not "simplify" this.
#
# bbox_inches="tight" DOES NOT TRIM THESE FIGURES AT ALL. The Axes is created
# as add_axes([0, 0, 1, 1]) so it spans the whole figure, and an Axes is
# included in the tight bounding box by its own extent -- set_axis_off() and
# hiding ax.patch do not change that. Measured directly:
#
#   fig = figure(figsize=(6.4, 2)); ax = fig.add_axes([0, 0, 1, 1])
#   ax.set_axis_off(); ax.patch.set_visible(False); ax.text(1, 1, "hi")
#   fig.get_tightbbox(renderer).width   ->  6.4     (not the width of "hi")
#
# So the saved width is always figsize + 2 * pad_inches. At figsize 6.4 that is
# 6.44 in, over the limit -- the first render failed the assertion at exactly
# 6.440 in, which is how this was found. Making the figure 6.32 in leaves the
# pad room inside the limit: 6.32 + 0.04 = 6.36 in saved.
#
# Authoring co-ordinates stay in a 6.4-unit space (W_UNITS). SCALE maps that
# onto the narrower figure and is applied to the HEIGHT as well -- that is the
# load-bearing part. A uniform scale keeps one unit square, which is what keeps
# the step badges (drawn with Circle in data co-ordinates) circular. Scaling x
# alone would quietly turn every badge into an ellipse.
W_UNITS = 6.4
FIG_W = 6.32
SCALE = FIG_W / W_UNITS

# --------------------------------------------------------------------------- #
# Palette. Deliberately narrow, same semantic split as
# midpointpres/build_deck.py: one ink, one accent meaning "built", one grey
# meaning "not built", one warn colour used for exactly two things (step badges
# and the multi-container pod outline). Everything decorative is a grey.
# --------------------------------------------------------------------------- #
INK = "#1A1D24"
MUTED = "#5B6372"
LINE = "#C8CED6"
ACCENT = "#1F4E79"
ACCENT_SOFT = "#E8EFF6"
NODE_FILL = "#F7F9FB"
BAND_FILL = "#EEF2F6"
TODO = "#8A929E"
TODO_SOFT = "#F1F2F4"
WARN = "#9C5A00"
WARN_SOFT = "#FDF4E7"

SANS = "DejaVu Sans"

# Type sizes and the vertical rhythm. LH values are the line advance for each
# size, in drawing units, and are the only place line spacing is decided.
SZ_TITLE = 8.5
SZ_BODY = 7.5
LH_TITLE = 0.225
LH_BODY = 0.168
PAD = 0.10      # horizontal padding inside every box
VPAD = 0.11     # vertical padding inside every box
GAP = 0.15      # default vertical gap between sibling rows


# --------------------------------------------------------------------------- #
# Measurement and layout primitives
# --------------------------------------------------------------------------- #
class Ruler:
    """Measures real rendered text width in drawing units.

    Uses the live Agg renderer rather than a characters-times-average-width
    estimate, because the estimate is what produced the overlapping labels this
    engine exists to prevent -- proportional fonts make "WWW" and "iii" differ
    by a factor of four at the same character count.

    Results are cached: wrapping measures the same prefix repeatedly and an
    uncached version renders thousands of throwaway artists per figure.
    """

    def __init__(self, fig, ax):
        self.fig, self.ax = fig, ax
        # draw() first: get_renderer() exists on Agg, but the transforms are
        # only correct once the figure has been laid out at its final size.
        fig.canvas.draw()
        self.r = fig.canvas.get_renderer()
        self.inv = ax.transData.inverted()
        self._cache: dict[tuple, float] = {}

    def width(self, s: str, size: float, weight: str = "normal") -> float:
        key = (s, size, weight)
        if key not in self._cache:
            t = self.ax.text(0, 0, s, fontsize=size, fontweight=weight,
                             fontfamily=SANS)
            px = t.get_window_extent(self.r).width
            t.remove()
            (x0, _), (x1, _) = self.inv.transform([(0, 0), (px, 0)])
            self._cache[key] = x1 - x0
        return self._cache[key]

    def wrap(self, s: str, max_w: float, size: float,
             weight: str = "normal") -> list[str]:
        """Greedy word wrap to a measured width.

        A single word longer than max_w is emitted on its own line rather than
        broken: every such word here is an identifier such as
        `tier=state:NoSchedule`, and hyphenating one would be worse than a
        slight overhang. If that ever overhangs visibly, shorten the label --
        that is the documented remedy, not a smaller font.
        """
        words, lines, cur = s.split(), [], ""
        for w in words:
            trial = f"{cur} {w}".strip()
            if cur and self.width(trial, size, weight) > max_w:
                lines.append(cur)
                cur = w
            else:
                cur = trial
        if cur:
            lines.append(cur)
        return lines


def canvas(height_units: float):
    """`height_units` is in the 6.4-unit authoring space, not inches."""
    fig = plt.figure(figsize=(FIG_W, height_units * SCALE), dpi=DPI)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W_UNITS)
    ax.set_ylim(0, height_units)
    ax.set_axis_off()
    # The axes background patch must be hidden explicitly: set_axis_off() hides
    # the frame, ticks and labels but leaves ax.patch as a live white rectangle
    # spanning the figure.
    ax.patch.set_visible(False)
    return fig, ax


def box(ax, x0, y0, x1, y1, *, fill, edge, dashed=False, lw=0.9, radius=0.045,
        z=2):
    """A rounded box -- the existing visual language of these figures, kept.

    mutation_aspect=1 matters: without it the corner radius is scaled by the
    axes aspect and the corners come out elliptical on a non-square figure.
    """
    ax.add_patch(FancyBboxPatch(
        (x0, y0), x1 - x0, y1 - y0,
        boxstyle=f"round,pad=0,rounding_size={radius}",
        linewidth=lw, edgecolor=edge, facecolor=fill,
        linestyle=(0, (3.2, 2.2)) if dashed else "solid",
        mutation_aspect=1, zorder=z,
    ))


def text(ax, x, y, s, *, size=SZ_BODY, weight="normal", color=INK, ha="left",
         va="center", z=5):
    ax.text(x, y, s, fontsize=size, fontweight=weight, color=color, ha=ha,
            va=va, fontfamily=SANS, zorder=z)


def para(ax, R, x, ytop, s, width, *, size=SZ_BODY, color=MUTED,
         lh=LH_BODY) -> float:
    """Draw a wrapped paragraph from `ytop` downwards. Returns the new y.

    Callers pass the available WIDTH and get back the height actually used, so
    a longer sentence pushes the next row down instead of printing over it.
    """
    y = ytop
    for ln in R.wrap(s, width, size):
        text(ax, x, y - lh / 2, ln, size=size, color=color)
        y -= lh
    return y


def card(ax, R, x0, x1, ytop, *, title=None, body=(), fill=ACCENT_SOFT,
         edge=ACCENT, dashed=False, lw=1.0, radius=0.05, z=2,
         title_color=None, body_color=MUTED, min_h=0.0) -> float:
    """A box that sizes itself to its own text. Returns the bottom y.

    The box is drawn AFTER its contents are measured, which is the whole point:
    its height is derived, never guessed.
    """
    inner = x1 - x0 - 2 * PAD
    y = ytop - VPAD
    laid: list[tuple] = []
    if title:
        for ln in R.wrap(title, inner, SZ_TITLE, "bold"):
            laid.append((y - LH_TITLE / 2, ln, SZ_TITLE, "bold",
                         title_color or (TODO if dashed else INK)))
            y -= LH_TITLE
        y -= 0.03
    for p in body:
        for ln in R.wrap(p, inner, SZ_BODY):
            laid.append((y - LH_BODY / 2, ln, SZ_BODY, "normal",
                         TODO if dashed else body_color))
            y -= LH_BODY
    y -= VPAD
    if ytop - y < min_h:
        y = ytop - min_h
    box(ax, x0, y, x1, ytop, fill=fill, edge=edge, dashed=dashed, lw=lw,
        radius=radius, z=z)
    for yy, s, size, weight, color in laid:
        text(ax, x0 + PAD, yy, s, size=size, weight=weight, color=color)
    return y


def chip(ax, R, x0, x1, ytop, label, sub=None, *, dashed=False, warn=False,
         z=3) -> float:
    """One component box inside a node or a stage. Returns the bottom y.

    `sub` is a separate argument rather than an embedded newline so the two
    lines get different colours: a volume size rendered in body ink reads as if
    it were part of the component's name.
    """
    if dashed:
        fill, edge = TODO_SOFT, TODO
    elif warn:
        fill, edge = WARN_SOFT, WARN
    else:
        fill, edge = ACCENT_SOFT, ACCENT
    return _chip(ax, R, x0, x1, ytop, label, sub, fill, edge, dashed, z)


def _chip(ax, R, x0, x1, ytop, label, sub, fill, edge, dashed, z) -> float:
    inner = x1 - x0 - 2 * PAD
    y = ytop - 0.075
    laid = []
    for ln in R.wrap(label, inner, SZ_BODY):
        laid.append((y - LH_BODY / 2, ln, TODO if dashed else INK))
        y -= LH_BODY
    if sub:
        for ln in R.wrap(sub, inner, SZ_BODY):
            laid.append((y - LH_BODY / 2, ln, TODO if dashed else MUTED))
            y -= LH_BODY
    y -= 0.075
    box(ax, x0, y, x1, ytop, fill=fill, edge=edge, dashed=dashed, lw=0.8,
        radius=0.035, z=z)
    for yy, s, color in laid:
        text(ax, x0 + PAD, yy, s, color=color)
    return y


def arrow(ax, x0, y0, x1, y1, *, dashed=False, lw=1.0):
    ax.add_patch(FancyArrowPatch(
        (x0, y0), (x1, y1), arrowstyle="-|>", mutation_scale=9, linewidth=lw,
        color=TODO if dashed else ACCENT,
        linestyle=(0, (3.0, 2.0)) if dashed else "solid",
        shrinkA=0, shrinkB=0, zorder=4,
    ))


def badge(ax, x, y, n):
    """Orange circular numbered step badge, kept from the earlier figures."""
    ax.add_patch(Circle((x, y), 0.105, facecolor=WARN, edgecolor="none",
                        zorder=6))
    text(ax, x, y - 0.004, str(n), weight="bold", color="white", ha="center",
         z=7)


def fits(name: str, y: float) -> None:
    """Loud, specific failure instead of a silent overlap off the bottom.

    Called with the y-cursor once a figure is fully laid out. A negative value
    means the content ran off the bottom edge, which on the page looks like a
    clipped figure.
    """
    if y < 0:
        raise SystemExit(
            f"{name}: content overflows the bottom of the figure by "
            f"{abs(y) * SCALE:.3f} in. Either raise this figure's H, or -- "
            f"preferably -- shorten a label. Do not reduce the font size; the "
            f"7.5 pt floor is what keeps the figure readable at 10 pt body "
            f"text."
        )


def save(fig, path: Path) -> tuple[int, int, float, float]:
    """Save, then VERIFY the written file's physical width.

    Re-reads the PNG rather than trusting figsize. Raising here is the point: a
    figure 0.1 in too wide is not cosmetic, it pushes past the report's 6.5 in
    text column.
    """
    fig.savefig(path, dpi=DPI, bbox_inches="tight", pad_inches=PAD_IN,
                facecolor="white")
    plt.close(fig)
    px_h, px_w = mpimg.imread(path).shape[:2]
    in_w, in_h = px_w / DPI, px_h / DPI
    if in_w > MAX_IN:
        raise SystemExit(
            f"{path.name} is {in_w:.3f} in wide, over the {MAX_IN} in limit "
            f"({px_w} px at {DPI} dpi). The report text column is 6.5 in. "
            f"Narrow the content -- do NOT raise MAX_IN."
        )
    print(f"{path.name}: {px_w} x {px_h} px = {in_w:.3f} x {in_h:.3f} in "
          f"at {DPI} dpi  (limit {MAX_IN} in)")
    return px_w, px_h, in_w, in_h


# --------------------------------------------------------------------------- #
# FIGURE 1 -- the five-node FABRIC topology.
#
# SCOPE: topology ONLY. The earlier figure fused a component inventory table
# into the same image, which is why it was 6.52 in wide and why its type was
# too small. That inventory is now a real Word table in
# docs/report/build_report.py, where it can be read and searched. Do not
# re-fuse them.
#
# Placement is the OBSERVED baseline from
# docs/report/results/02-baseline-pods.txt (2026-12-12T03:14Z), with tier
# labels from 01-baseline-nodes.txt. What makes it reproducible is
# deploy/k8s/overlays/fabric/placement.yaml.
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# THE AUTOMATED LAYOUT AUDIT. This is the check that would have caught every
# defect reported against the first version of these figures, and it is the
# reason hand-tuned co-ordinates are not acceptable here.
#
# WHAT WENT WRONG WITHOUT IT. Twelve separate collisions shipped, all invisible
# to a script that merely exited 0, and all obvious the moment a human opened
# the PNG:
#   fig2: the two containers inside the ingest pod printed on top of each other
#         and rendered as "terminates mutual TLS . require_cliFastAPRtbinds
#         atk27.0.0.1 only"; the pod's footer ran under the Prometheus panel;
#         that panel's text printed through the NATS box and the TimescaleDB
#         box; the dead-letter box overlapped the text beside it; and the last
#         stage was overprinted by the legend and clipped by the canvas.
#   fig1: the sealed-secrets label crossed its own dashed box and cp-1's
#         border; two edge-1 labels ran off the right edge; a finding ID was
#         clipped; the caption lay across the state-1 panel; and three separate
#         runs printed on top of one another inside state-1.
# Every one has the same cause: text placed at a co-ordinate the author
# believed it would fit at, never measured.
#
# WHAT THIS PREVENTS. Add one word to any label and you get a loud, named
# failure naming the two strings that collide or the box the text escaped --
# not a silently broken picture that reaches a human.
#
# TWO CHECKS, because they catch different mistakes:
#   CONTAINMENT -- every text must lie inside the smallest rounded box that
#     contains its anchor. Catches a label outgrowing its own chip.
#   NON-OVERLAP -- no two text bounding boxes may intersect. Catches the
#     overprinting above, including text that is not inside any box, such as a
#     caption lying across a panel, which containment alone would miss.
#
# Both measure the RENDERED extents through the Agg renderer, in display
# pixels, after a draw. Anything else is another estimate.
# --------------------------------------------------------------------------- #
def audit(fig, ax, name: str) -> None:
    fig.canvas.draw()
    r = fig.canvas.get_renderer()
    # 1 px of slack: box edges are stroked with a finite line width and an
    # anti-aliased glyph can report a bounding box a fraction of a pixel wider
    # than the ink a reader actually sees.
    SLACK = 1.0

    boxes = [(pp, pp.get_window_extent(r)) for pp in ax.patches
             if isinstance(pp, FancyBboxPatch)]
    texts = [(t, t.get_window_extent(r)) for t in ax.texts if t.get_text()]
    problems: list[str] = []

    # --- containment ---
    for t, bb in texts:
        ax_, ay = t.get_transform().transform(t.get_position())
        holding = [(bp.width * bp.height, bp) for _, bp in boxes
                   if bp.x0 <= ax_ <= bp.x1 and bp.y0 <= ay <= bp.y1]
        if not holding:
            continue  # legend labels and captions sit outside every box
        _, c = min(holding, key=lambda kv: kv[0])
        if (bb.x0 < c.x0 - SLACK or bb.x1 > c.x1 + SLACK
                or bb.y0 < c.y0 - SLACK or bb.y1 > c.y1 + SLACK):
            problems.append(
                f"  text {t.get_text()!r} escapes its container by "
                f"{max(c.x0 - bb.x0, bb.x1 - c.x1, c.y0 - bb.y0, bb.y1 - c.y1):.1f} px"
            )

    # --- non-overlap ---
    for i in range(len(texts)):
        ti, bi = texts[i]
        for j in range(i + 1, len(texts)):
            tj, bj = texts[j]
            ox = min(bi.x1, bj.x1) - max(bi.x0, bj.x0)
            oy = min(bi.y1, bj.y1) - max(bi.y0, bj.y0)
            if ox > SLACK and oy > SLACK:
                problems.append(
                    f"  text {ti.get_text()!r} overlaps {tj.get_text()!r} "
                    f"({ox:.1f} x {oy:.1f} px)"
                )

    if problems:
        raise SystemExit(
            f"{name}: layout audit FAILED with {len(problems)} problem(s).\n"
            + "\n".join(problems[:25])
            + "\n\nShorten the offending label, or give its row more width. Do "
              "NOT silence this check and do not reduce the font size below "
              "the 7.5 pt floor."
        )
    print(f"{name}: layout audit passed "
          f"({len(texts)} text runs, {len(boxes)} boxes, no overlaps)")


def figure_node_layout() -> None:
    H = 6.85
    fig, ax = canvas(H)
    R = Ruler(fig, ax)

    L0, L1 = 0.05, 3.08    # left column
    R0, R1 = 3.32, 6.35    # right column
    y = H - 0.08

    # ingress-nginx is a DaemonSet and therefore on ALL FIVE nodes. The earlier
    # figure put it inside one node box, which was wrong. Evidence: the Ingress
    # ADDRESS field lists every node IP, 10.130.133.2/.3/.4/.5/.6, in
    # docs/report/results/06-baseline-services.txt. It is also finding B-112 --
    # a DaemonSet with no nodeSelector lands on state-1 too, which is the
    # counter-example the timescaledb taint argument uses
    # (placement.yaml:161-187). A band spanning the width says "everywhere"
    # structurally rather than in a caption.
    y = card(ax, R, L0, R1, y, fill=BAND_FILL, edge=LINE, lw=0.8, radius=0.035,
             z=1, body=["ingress-nginx DaemonSet — runs on all five nodes "
                        "(kube-system); routes / , /api and /grafana"])
    y -= GAP

    # ---------------- cp-1 and edge-1 ----------------
    # Node chrome is drawn LAST, behind its children (z=1), so its height is
    # derived from where the children actually ended rather than guessed.
    #
    # EVERY CHIP HERE IS ONE LINE. The two-line label+sub form was what pushed
    # this figure to 8 in tall and what made four of the six reported overflows
    # possible. Where a qualifier matters it is folded into the single label
    # with an em dash and kept short enough to measure inside the box; where it
    # did not fit, it moved into the report prose, which is the documented
    # remedy. Finding IDs (B-101, B-105, B-111, B-112) live in the comments
    # here rather than in the drawing for the same reason.
    top = y
    ya = top - 0.42
    # kube-apiserver and etcd: the ROLES column reads "control-plane,etcd" in
    # 01-baseline-nodes.txt.
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya, "kube-apiserver · etcd") - 0.06
    # cert-manager is real and load-bearing: it is the certificate authority
    # issuing Envoy's server certificate and every per-pod device certificate
    # (deploy/k8s/base/certs.yaml). Installed by the bring-up.
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya,
              "cert-manager — the certificate authority") - 0.06
    # KEDA is real: the ScaledObject it owns is READY=True and it actually
    # scaled the processor during this run (19-persist-timescaledb.txt).
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya,
              "KEDA — owns the processor ScaledObject") - 0.06
    # sealed-secrets is PLANNED ONLY -- this is the distinction the dashed grey
    # convention exists for. The SealedSecret resource entry is COMMENTED OUT
    # at deploy/k8s/overlays/fabric/kustomization.yaml:178-179, the other
    # mentions are prose (base/kustomization.yaml:126, overlay:160-177), and
    # nothing installs the controller -- fleetctl.py:2082 says the Secret is
    # "created imperatively rather than sealed".
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya,
              "sealed-secrets — planned, not installed", dashed=True)

    yb = top - 0.42
    # All four ingest replicas were on edge-1 at every sample: placement.yaml
    # :20-21 pins the Deployment with nodeSelector tier: edge. Each pod is two
    # containers, which the orange outline marks.
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "ingest × 4 — Envoy + ingest-api", warn=True) - 0.06
    # The ONLY externally published port in the system: 8443:30443/TCP on
    # service/ingest (06-baseline-services.txt); every other Service is
    # ClusterIP. Nothing may terminate TLS in front of it or the client
    # certificate is stripped (deploy/k8s/README.md:138-142).
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "NodePort 30443 — the only published port") - 0.06
    # Live but permanently at its ceiling: 4/4 with CPU over the 70% target at
    # every fleet size, ScalingLimited=TooManyReplicas (14-scale-summary.txt
    # finding 5).
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "autoscaler 2 → 4 on CPU, observed at 4/4") - 0.06

    bottom = min(ya, yb) - 0.04
    for (x0, x1, name, tier) in ((L0, L1, "cp-1", "tier=control"),
                                 (R0, R1, "edge-1", "tier=edge")):
        box(ax, x0, bottom, x1, top, fill=NODE_FILL, edge=LINE, lw=1.0,
            radius=0.06, z=1)
        text(ax, x0 + 0.11, top - 0.19, name, size=SZ_TITLE, weight="bold")
        text(ax, x1 - 0.11, top - 0.19, tier, color=MUTED, ha="right")
    y = bottom - GAP

    # ---------------- worker-1 and worker-2 ----------------
    top = y
    ya = top - 0.42
    # nats-0 is HERE, not on state-1: placement.yaml:136-145 moved it to
    # tier: pipeline, and placement.yaml:94-134 is the argument -- a buffer
    # sharing a disk with the database it protects is not a buffer (B-105).
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya,
              "nats-0 — JetStream broker, 5Gi") - 0.06
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya, "sim-car-1, sim-car-2") - 0.06
    ya = chip(ax, R, L0 + 0.11, L1 - 0.11, ya, "fleet-api · web-ui")

    yb = top - 0.42
    # The processor is tier: pipeline (placement.yaml:24-33). KEDA's configured
    # range is 1->6 (processor.yaml:174-175); the MEASURED range on FABRIC is
    # 1->4, reached by pausing the ScaledObject to build a 3,383-message backlog
    # (25-keda-scaleup.txt); an earlier organic 1->2 happened during the
    # timescaledb-0 restart (19-persist-timescaledb.txt). Both
    # numbers are shown because the upper half was never exercised.
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "processor — KEDA 1→6 set, 1→4 seen") - 0.06
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb, "sim-car-0") - 0.06
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "fleet-api · web-ui · grafana") - 0.06
    # pg-backup is tier: pipeline too, NOT state-1. placement.yaml:195-218: the
    # backup used to run beside the database it dumps, which put it on the node
    # whose loss is the restore trigger (B-101, CRITICAL). Its claim was
    # Pending at baseline and Bound by the end of the run, because the CronJob
    # fired at 03:17Z mid-measurement (22-restore-and-final-state.txt item 5).
    yb = chip(ax, R, R0 + 0.11, R1 - 0.11, yb,
              "pg-backup CronJob — 20Gi")

    bottom = min(ya, yb) - 0.04
    for (x0, x1, name) in ((L0, L1, "worker-1"), (R0, R1, "worker-2")):
        box(ax, x0, bottom, x1, top, fill=NODE_FILL, edge=LINE, lw=1.0,
            radius=0.06, z=1)
        text(ax, x0 + 0.11, top - 0.19, name, size=SZ_TITLE, weight="bold")
        text(ax, x1 - 0.11, top - 0.19, "tier=pipeline", color=MUTED,
             ha="right")
    y = bottom - GAP

    # The caption gets its own full-width row with clearance above and below.
    # In the first render it was a floating text block at a fixed y and it
    # collided with the state-1 panel's border AND its title at the same time.
    y = para(ax, R, L0 + 0.02, y,
             "The two pipeline workers are interchangeable: placement.yaml "
             "names the TIER, not the node, so this split is what the "
             "scheduler chose at the baseline capture and is not pinned per "
             "pod.", R1 - L0 - 0.04)
    y -= GAP

    # ---------------- state-1, and the unscheduled Prometheus ----------------
    # THE SINGLE-RESIDENT FACT, and in the first render this was the figure's
    # worst defect: the timescaledb-0 chip, the words "and nothing else." and
    # "taint tier=state:NoSchedule" were three separate text artists placed at
    # hand-chosen co-ordinates in the same region, and they printed on top of
    # one another. It is now one chip plus one wrapped sentence, both laid out
    # from the y-cursor, which is also the clearest way to say it.
    #
    # The fact itself: timescaledb-0 is the only deliberate resident and the
    # node carries taint tier=state:NoSchedule so nothing else can land there
    # by accident (placement.yaml:148-192, B-111). The accepted single point of
    # failure is docs/TECHNICAL_PLAN.md:659-666.
    top = y
    S1 = 3.86
    ys = chip(ax, R, L0 + 0.11, S1 - 0.11, top - 0.42, "timescaledb-0",
              "timescaledb + postgres-exporter · 20Gi") - 0.06
    ys = para(ax, R, L0 + 0.11, ys,
              "The only resident. The node taint keeps everything else off.",
              S1 - L0 - 0.22) - 0.04

    # Prometheus is drawn OUTSIDE every node box because it genuinely has no
    # node: "0/5 nodes are available: pod has unbound immediate
    # PersistentVolumeClaims", Pending for 24 h
    # (07-baseline-prometheus-pending.txt). The cause is that prometheus-data
    # names no StorageClass and RKE2 ships no default one. This is the report's
    # Known Limitation and the figure states it rather than hiding it.
    P0 = 4.06
    yp = card(ax, R, P0, R1, top, title="prometheus — no node",
              fill=TODO_SOFT, edge=TODO, dashed=True, lw=1.0, radius=0.06, z=1,
              body=["Pending for 24 h. Its 8Gi claim names no StorageClass "
                    "and RKE2 ships no default one."])

    bottom = min(ys, yp)
    box(ax, L0, bottom, S1, top, fill=NODE_FILL, edge=LINE, lw=1.0,
        radius=0.06, z=1)
    text(ax, L0 + 0.11, top - 0.19, "state-1", size=SZ_TITLE, weight="bold")
    text(ax, S1 - 0.11, top - 0.19, "tier=state", color=MUTED, ha="right")
    y = bottom - GAP - 0.02

    # ---------------- legend ----------------
    lg = y - 0.09
    for x0, kind, label in ((L0 + 0.02, "ok", "running"),
                            (1.30, "warn", "multi-container pod"),
                            (2.95, "todo", "planned or unscheduled")):
        box(ax, x0, lg - 0.085, x0 + 0.26, lg + 0.085,
            fill={"ok": ACCENT_SOFT, "warn": WARN_SOFT, "todo": TODO_SOFT}[kind],
            edge={"ok": ACCENT, "warn": WARN, "todo": TODO}[kind],
            dashed=(kind == "todo"), lw=0.8, radius=0.035, z=3)
        text(ax, x0 + 0.34, lg, label, color=MUTED)
    # Right-aligned, so its LEFT edge moves as the string changes. The audit
    # caught this colliding with the legend label to its left when it read
    # "observed 2026-12-12T03:14Z"; the capture time lives in the results
    # files, so the date alone is enough here.
    text(ax, R1, lg, "observed 2026-12-12", color=MUTED, ha="right")
    fits("fig2-node-layout", lg - 0.12)

    audit(fig, ax, "fig2-node-layout")
    save(fig, HERE / "fig2-node-layout.png")


# --------------------------------------------------------------------------- #
# FIGURE 2 -- the telemetry pipeline.
#
# A corrected redraw. Five things the earlier version got wrong, each fixed
# here with its citation:
#   * a Keycloak box. KEYCLOAK IS NOT DEPLOYED. Verbatim, from
#     deploy/k8s/base/kustomization.yaml:8-10: "Not included yet, because the
#     code does not exist: keycloak, and the device provisioning half of
#     fleet-api (P3)." It exists only in deploy/compose/docker-compose.yml. The
#     box is deleted rather than dashed, because a dashed box in the request
#     path still implies a request path that does not exist.
#   * "/auth is reserved in the Ingress". IT IS NOT, and a reviewer defended
#     this sentence, so read the evidence before restoring it:
#     deploy/k8s/base/ingress.yaml defines exactly three paths -- /api at :72,
#     /grafana at :84 and / at :96 -- and only those three are live in
#     docs/report/results/06-baseline-services.txt. Line 95 is a COMMENT,
#     "# /auth joins these when Keycloak exists (P3)". A commented intention is
#     not a reserved route. The figure does not mention /auth at all.
#   * sim-car as a Deployment. It is a StatefulSet, for a load-bearing reason.
#   * Prometheus as a live scraper. It is Pending.
#   * "1-day chunks". The live chunk interval is 2 HOURS:
#     db/migrations/001_init.sql:41 creates the hypertable with INTERVAL
#     '1 day' and db/migrations/004_retention_rollup_state_and_roles.sql:135
#     overrides it with set_chunk_time_interval('readings', INTERVAL '2
#     hours'). 001:35 carries a "Superseded:" note pointing at 004. READ BOTH
#     before changing this label back.
#
# WHY PROMETHEUS IS NOT DRAWN IN THIS FIGURE AT ALL.
# It was, as a dashed side panel with dashed scrape arrows. It caused two of
# the six reported collisions on its own -- its wrapped body text printed
# straight through the NATS box and through the TimescaleDB box -- because a
# side column alongside a full-height chain leaves neither enough width. Giving
# it a real column made the chain too narrow for its own labels; giving it its
# own row made the figure taller than the page. It is dropped here because the
# same fact is already stated twice: Prometheus appears as an unscheduled,
# dashed box in fig1-node-layout.png, and as a row in the report's Known
# Limitations table. DO NOT re-add it to this figure without re-checking the
# height budget below.
#
# HEIGHT BUDGET: this figure is the central one and is allowed to be close to a
# full page, but it must not grow. The chain now uses the FULL figure width,
# which is what paid for dropping the side panel: most stage bodies collapse to
# a single measured line at 6.0 units of width instead of wrapping to three.
#
# EFFECTIVE TYPE SIZE: the PNG is placed in FleetController.docx at 6.4 in,
# and it is drawn 6.32 in wide, so it is scaled UP by about 1.3% in the
# document. Body labels specified at 7.5 pt therefore render at roughly 7.6 pt
# and titles at roughly 8.6 pt -- at or above the 7.5 pt floor that keeps a
# figure readable beside 10 pt body text. Any change that would push a label
# below that floor should shorten the label instead.
# --------------------------------------------------------------------------- #
def figure_data_flow() -> None:
    # H is set from the measured layout: the audit below and fits() above
    # both fail loudly if content outgrows it, so this number is a budget,
    # not a guess. Raising it past about 7.6 units makes the figure taller
    # than the page once the caption is added -- shorten a label instead.
    H = 7.42
    fig, ax = canvas(H)
    R = Ruler(fig, ax)

    CX0, CX1 = 0.33, 6.35
    AX = 1.00          # the arrow's x
    ALX = AX + 0.16    # where an arrow's label starts
    y = H - 0.08

    def hop(label: str, y: float) -> float:
        """Arrow plus its label. The label is wrapped to the space between the
        arrow and the end of the chain, so it cannot run outside the figure."""
        lines = R.wrap(label, CX1 - ALX, SZ_BODY)
        h = max(0.28, len(lines) * LH_BODY + 0.08)
        arrow(ax, AX, y, AX, y - h)
        yy = y - (h - len(lines) * LH_BODY) / 2
        for ln in lines:
            text(ax, ALX, yy - LH_BODY / 2, ln, color=MUTED)
            yy -= LH_BODY
        return y - h

    # ---- 1. sim-car -------------------------------------------------------
    # StatefulSet, NOT a Deployment, and the reason is the identity model: the
    # stable ordinal IS the vehicle identity, so pod name == certificate Common
    # Name == vehicle_id. Random Deployment pod names could not carry that.
    # deploy/k8s/base/vehicle-sim.yaml (kind: StatefulSet, serviceName sim-car)
    # and docs/TECHNICAL_PLAN.md:626-657. Rates: SIM_SAMPLE_HZ=1 and
    # SIM_BATCH_SECONDS=2 (vehicle-sim.yaml:114, :119-120) with ten metrics per
    # sample, which is why every accepted batch logs "readings": 20 and why
    # throughput is 10.0 rows/sec per vehicle (14-scale-summary.txt finding 1).
    y0 = card(ax, R, CX0, CX1, y,
              title="sim-car — StatefulSet, 3 → 50",
              body=["A StatefulSet because the ordinal is the identity: pod "
                    "name = certificate Common Name = vehicle_id.",
                    "1 Hz · 10 metrics · batched every 2 s · "
                    "20,000-reading store-and-forward buffer per vehicle."])
    badge(ax, CX0 - 0.17, y - 0.20, 1)
    y = hop("mutual TLS · NodePort 30443 · 202 / 403 / 413 / 503",
            y0)

    # ---- 2. the ingest pod ------------------------------------------------
    # The dashed enclosure is the pod boundary, and it carries the single most
    # important fact in the security model: ingest-api binds 127.0.0.1 only, so
    # Envoy -- sharing the pod's network namespace -- is the ONLY possible path
    # to it, enforced by the namespace rather than by a NetworkPolicy anyone
    # has to maintain (docs/TECHNICAL_PLAN.md:296-300,
    # deploy/k8s/base/README.md:59-66).
    #
    # The two inner boxes are measured and laid out from the midpoint with a
    # real gutter. In the first render they were fixed-width with unmeasured
    # labels and printed on top of one another -- the output literally read
    # "terminates mutual TLS . require_cliFastAPRtbindsatk27.0.0.1 only".
    ytop = y
    mid = (CX0 + CX1) / 2
    yi1 = _chip(ax, R, CX0 + 0.13, mid - 0.11, ytop - 0.44,
                "Envoy — terminates mutual TLS", None, "white", ACCENT,
                False, 3)
    yi2 = _chip(ax, R, mid + 0.11, CX1 - 0.13, ytop - 0.44,
                "ingest-api — binds 127.0.0.1 only", None, "white",
                ACCENT, False, 3)
    yin = min(yi1, yi2)
    ymid = (ytop - 0.44 + yin) / 2
    arrow(ax, mid - 0.11, ymid, mid + 0.11, ymid)
    ycap = para(ax, R, CX0 + 0.13, yin - 0.05,
                "Envoy is the only path to the API — enforced by the "
                "shared network namespace, not by a policy. The client "
                "certificate's Common Name must match the vehicle in the "
                "body.", CX1 - CX0 - 0.26)
    y0 = ycap - 0.08
    box(ax, CX0, y0, CX1, ytop, fill="white", edge=WARN, dashed=True, lw=1.1,
        z=2)
    text(ax, CX0 + PAD, ytop - 0.20,
         "ingest pod — two containers, one network namespace",
         size=SZ_TITLE, weight="bold")
    badge(ax, CX0 - 0.17, ytop - 0.20, 2)
    y = hop("publish · Nats-Msg-Id = batch_id", y0)

    # ---- 3. NATS JetStream ------------------------------------------------
    # Stream TELEMETRY, one subject per vehicle, file storage, 5Gi claim; all
    # from 09-baseline-nats-stream.txt (subjects ["TELEMETRY.*"], storage
    # "file", max_bytes 4 GiB, max_age 24 h, discard "new", num_replicas 1).
    # num_subjects tracked the fleet exactly: 3 -> 10 -> 50. TELEMETRY_DLQ is
    # real and was observed empty throughout; it is a body line rather than an
    # inner box because an inner box here cost 0.2 units of height and, in the
    # first render, overlapped the text beside it.
    y0 = card(ax, R, CX0, CX1, y, title="NATS JetStream — stream TELEMETRY",
              body=["One subject per vehicle · file storage on a 5Gi "
                    "volume · 24 h retention · single replica.",
                    "A second stream, TELEMETRY_DLQ, holds anything the "
                    "processor rejects — observed empty."])
    badge(ax, CX0 - 0.17, y - 0.20, 3)
    y = hop("durable pull consumer · ack_wait 30 s", y0)

    # ---- 4. stream-processor ---------------------------------------------
    # Acknowledges only AFTER the rows commit: await msg.ack() at
    # services/stream-processor/app/main.py:403 runs after the INSERT, which is
    # what makes a crash safe. Redelivery is absorbed by readings_pk, a UNIQUE
    # index, with ON CONFLICT DO NOTHING (db/migrations/001_init.sql:45-47,
    # main.py:118). KEDA: configured 1->6 (processor.yaml:174-175), measured
    # 1->4 on FABRIC, forced by pausing the ScaledObject (25-keda-scaleup.txt).
    # It stopped at 4 rather than 6 because the backlog drained faster than the
    # 15 s pollingInterval could escalate. Both numbers shown.
    y0 = card(ax, R, CX0, CX1, y,
              title="stream-processor — KEDA 1 → 6 configured, "
                    "1 → 4 measured",
              body=["Acknowledges a message only after its rows commit, so a "
                    "crash cannot lose data; a unique index absorbs any "
                    "redelivery."])
    badge(ax, CX0 - 0.17, y - 0.20, 4)
    y = hop("batched INSERT · role fleet_writer", y0)

    # ---- 5. TimescaleDB ---------------------------------------------------
    # 2-HOUR chunks -- see the "Superseded" note in the function comment above
    # before changing this. Continuous aggregates readings_1m and readings_1h
    # exist as tables in the live database (table listing taken for
    # 19-persist-timescaledb.txt). postgres-exporter is the second container in
    # the same pod (02-baseline-pods.txt shows timescaledb-0 as 2/2). Rate and
    # lag are from 14-scale-summary.txt.
    y0 = card(ax, R, CX0, CX1, y,
              title="TimescaleDB — hypertable readings",
              body=["2-hour chunks · continuous aggregates readings_1m "
                    "and readings_1h · postgres-exporter sidecar.",
                    "Measured 502.7 readings/sec at 50 vehicles, 1.3–2.2 "
                    "s behind real time."])
    badge(ax, CX0 - 0.17, y - 0.20, 5)
    y = hop("read-only roles · scope enforced in SQL", y0)

    # ---- 6. the read path -------------------------------------------------
    # One Ingress, three backends -- /api, / and /grafana, from
    # 06-baseline-services.txt. No identity provider: see the function comment.
    # In the first render this stage ran off the bottom of the canvas and its
    # title was overprinted by the legend; it is now laid out from the cursor
    # like every other stage and the legend follows it.
    ytop = y
    w = (CX1 - CX0 - 0.26 - 0.18) / 3
    ys = []
    for i, lbl in enumerate(("fleet-api  /api", "web-ui  /",
                             "grafana  /grafana")):
        x0 = CX0 + 0.13 + i * (w + 0.09)
        ys.append(_chip(ax, R, x0, x0 + w, ytop - 0.44, lbl, None,
                        ACCENT_SOFT, ACCENT, False, 3))
    ycap = para(ax, R, CX0 + 0.13, min(ys) - 0.05,
                "No identity provider is deployed — Keycloak is future "
                "work.", CX1 - CX0 - 0.26)
    y0 = ycap - 0.08
    box(ax, CX0, y0, CX1, ytop, fill=ACCENT_SOFT, edge=ACCENT, lw=1.0, z=2)
    text(ax, CX0 + PAD, ytop - 0.20,
         "the read path — one Ingress, three backends", size=SZ_TITLE,
         weight="bold")
    badge(ax, CX0 - 0.17, ytop - 0.20, 6)
    y = y0

    # ---- legend -----------------------------------------------------------
    lg = y - GAP - 0.09
    box(ax, CX0, lg - 0.085, CX0 + 0.26, lg + 0.085, fill=ACCENT_SOFT,
        edge=ACCENT, lw=0.8, radius=0.035, z=3)
    text(ax, CX0 + 0.34, lg, "running", color=MUTED)
    box(ax, 1.30, lg - 0.085, 1.56, lg + 0.085, fill="white", edge=WARN,
        dashed=True, lw=1.0, radius=0.035, z=3)
    text(ax, 1.64, lg, "pod boundary", color=MUTED)
    text(ax, CX1, lg, "measured on FABRIC, 2026-12-12", color=MUTED,
         ha="right")
    fits("fig1-data-flow", lg - 0.12)

    audit(fig, ax, "fig1-data-flow")
    save(fig, HERE / "fig1-data-flow.png")


if __name__ == "__main__":
    # Data flow FIRST, because it is Figure 1 in the document: section 2 of
    # FleetController.docx introduces the pipeline before it shows where the
    # pieces run. See the FIGURE NUMBERING note at the top of this file.
    figure_data_flow()
    figure_node_layout()
