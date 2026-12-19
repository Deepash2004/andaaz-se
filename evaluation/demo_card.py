"""Render a redacted, standalone comparison card from a saved evaluator report."""

import argparse
from html import escape
from pathlib import Path

from evaluation.protocol import read

ARMS = {"baseline": "Single prompt", "no_agent": "No-agent", "relook": "With re-look"}
ROWS = (
    ("Link recall", "metrics", "link_recall"),
    ("Link precision", "metrics", "link_precision"),
    ("Wrong or duplicate links", "counts", "wrong_or_duplicate_links"),
    ("Explicit abstentions", "counts", "abstentions"),
    ("Cue timing coverage", "metrics", "cue_timing_coverage"),
    ("Invalid responses", "counts", "invalid_outputs"),
    ("Reviewed step recall", "human.metrics", "step_recall"),
    ("Useful cues", "human.metrics", "useful_cue_coverage"),
    ("Stated quantity recall", "human.metrics", "stated_quantity_recall"),
    ("Unsupported exact quantities", "human.counts", "unsupported_exact_quantities"),
    ("Unsupported relative estimates", "human.counts", "unsupported_relative_estimates"),
    ("Model calls", "usage", "model_calls"),
    ("Elapsed time (ms)", "usage", "elapsed_ms"),
)


def format_value(value):
    if value is None:
        return "Pending / unavailable"
    if isinstance(value, dict):
        numerator, denominator = value["numerator"], value["denominator"]
        return f"{numerator}/{denominator}" if denominator else "N/A (zero denominator)"
    return str(value)


def lookup(arm, branch, key):
    for part in branch.split("."):
        arm = arm.get(part, {})
    return arm.get(key)


def render(report):
    origin = report.get("origin")
    if origin not in {"fixture", "recording"}:
        raise ValueError("report must identify its data origin")
    arms = report.get("pooled", report.get("arms", {}))
    names = [name for name in ARMS if name in arms]
    if not names:
        raise ValueError("report has no recognized evaluation arms")
    synthetic = origin == "fixture"
    banner = ("Synthetic rehearsal · authored observations and scripted model responses"
              if synthetic else "Recorded-source evaluation · see the accompanying scoring record")
    note = ("The counts and model calls shown here come from the synthetic regression exercise."
            if synthetic else "Counts describe the supplied evaluation recordings. Missing human reviews are shown as pending.")
    header = "".join(f"<th scope='col'>{ARMS[name]}</th>" for name in names)
    rows = []
    for label, branch, key in ROWS:
        cells = "".join(f"<td>{escape(format_value(lookup(arms[name], branch, key)))}</td>"
                        for name in names)
        rows.append(f"<tr><th scope='row'>{escape(label)}</th>{cells}</tr>")
    gain = report.get("relook_gain")
    detail = ""
    if gain:
        outcomes = gain["outcomes"]
        delta = gain["count_delta"]
        usage = gain.get("added_usage", {})
        detail = (
            "<h2>Additional re-look work</h2><p>"
            f"{escape(str(outcomes['reviewed']))} reviewed · {escape(str(outcomes['resolved']))} resolved · "
            f"{escape(str(outcomes['abstained']))} abstained · "
            f"{escape(str(delta['correct_links']))} net change in correct links · "
            f"{escape(str(delta['wrong_or_duplicate_links']))} net change in wrong or duplicate links · "
            f"{escape(format_value(usage.get('model_calls', gain.get('added_model_calls'))))} added model calls · "
            f"{escape(format_value(usage.get('elapsed_ms', gain.get('added_elapsed_ms'))))} ms added time"
            "</p>"
        )
    split = escape(str(report.get("split", "unreported")))
    count = escape(str(report.get("recordings", 1)))
    sample_label = "Fixture cases" if synthetic else "Recordings"
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Andaaz Se • Evidence comparison</title>
<style>
*{{box-sizing:border-box}}body{{background:#fff8ec;color:#302118;font:16px/1.5 system-ui,sans-serif;margin:0;padding:clamp(1rem,4vw,3rem)}}main{{max-width:1100px;margin:auto}}h1,h2{{font:700 2rem/1.2 Georgia,serif}}h1{{font-size:clamp(2rem,4vw,3rem);margin:0}}h2{{font-size:1.5rem;margin:1.4rem 0 .4rem}}.banner{{color:#7d3521;border-left:4px solid #b94f32;padding:.6rem 1rem;background:#fff0dd;font-weight:650}}.table{{overflow:auto}}table{{border-collapse:collapse;background:#fffdf8;width:100%;min-width:580px}}th,td{{padding:.62rem .9rem;border-bottom:1px solid #e7d8c5;text-align:left}}thead{{background:#432c20;color:#fff}}th[scope=row]{{font-weight:600;width:38%}}td{{font-variant-numeric:tabular-nums}}p{{margin:.6rem 0}}@media print{{body{{padding:0}}.table{{overflow:visible}}table{{min-width:0}}}}
</style></head><body><main><h1>Andaaz Se · Evidence comparison</h1>
<p class="banner">{banner}</p><p>{note}</p><p>Split: {split} · {sample_label}: {count}</p>
<div class="table" role="region" aria-label="Comparison metrics" tabindex="0"><table><thead><tr><th scope="col">Measure</th>{header}</tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>{detail}
</main></body></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        html = render(read(args.report))
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write(html)
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(1, f"Could not render comparison: {error}\n")


if __name__ == "__main__":
    main()
