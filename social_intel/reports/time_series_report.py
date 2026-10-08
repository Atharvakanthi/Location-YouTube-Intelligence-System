"""
Opt-in "timeseries" report: every metric shown yearly AND monthly,
side by side, in one Excel workbook and one HTML dashboard. No sentiment
and no LLM output beyond the already-stored entity category.

Separate from excel_report.py/html_report.py on purpose -- those back the
finished reports and must stay byte-for-byte unchanged. See
time_series.py for metric definitions.
"""

import json
from datetime import datetime, timezone

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from social_intel.reports.data_loader import load_report_meta
from social_intel.reports.time_series import DEFAULT_MONTHLY_FROM, aggregate_periods

COLUMNS = [
    ("period", "Period"), ("videos", "Videos uploaded"), ("views", "Views"), ("likes", "Likes"),
    ("video_comments", "Comments on videos"), ("engagement_rate", "Engagement rate %"),
    ("avg_views", "Avg views / video"), ("active_channels", "Active channels"),
    ("new_channels", "New channels"), ("top_channel", "Top channel (by views)"),
    ("comments_posted", "Comments posted (fetched only)"), ("top_level_comments_posted", "Top-level comments posted (fetched only)"),
]

NOTES = [
    "Videos, views, likes and 'comments on videos' are grouped by the video's PUBLISH period and use each "
    "video's latest stats snapshot: they are current totals of videos uploaded in that period, not growth over time.",
    "'Comments posted' is grouped by when each comment itself was posted, from the comments fetched for these videos.",
    "Engagement rate % = (likes + comments on videos) / views * 100.",
    "'New channels' = channels whose first upload in this dataset falls in that period.",
    "The final period is partial (still in progress) and is marked as such.",
    "Monthly series starts at the configured year; earlier years appear in the yearly series only.",
]


def load_timeseries_dataset(db, location: str, platform: str) -> dict:
    """Lighter than data_loader.load_dataset(): no comment sentiment."""
    entities = {e["platform_id"]: e for e in db["si_entities"].find(
        {"location_tags": location, "platform": platform})}
    channels = {c["_id"]: c for c in db["si_channels"].find(
        {"location_tags": location, "platform": platform})}
    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entities]
    entity_analysis = {a["target_id"]: a for a in db["si_analysis"].find({"analysis_target": "entity"})
                       if a["target_id"] in entities}
    snapshots = {}
    for s in db["si_stat_snapshots"].find({}):
        pid = s["platform_id"]
        if pid in entities and (pid not in snapshots or str(s.get("scraped_at")) > str(snapshots[pid].get("scraped_at"))):
            snapshots[pid] = s
    return {"entities": entities, "channels": channels, "comments": comments,
            "entity_analysis": entity_analysis, "snapshots": snapshots}


def _category_order(*row_sets) -> list[str]:
    totals = {}
    for rows in row_sets:
        for r in rows:
            for cat, n in r["categories"].items():
                totals[cat] = totals.get(cat, 0) + n
    return [c for c, _ in sorted(totals.items(), key=lambda kv: -kv[1])]


def _label(row) -> str:
    return row["period"] + (" (partial)" if row["is_partial"] else "")


def _write_table(ws, rows):
    ws.append([h for _, h in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    for r in rows:
        ws.append([_label(r) if k == "period" else r[k] for k, _ in COLUMNS])
    for i, (k, h) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = 30 if k == "top_channel" else max(14, len(h) + 2)
    ws.freeze_panes = "B2"


def _write_category_sheet(ws, rows, cats):
    ws.append(["Period"] + cats)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    for r in rows:
        ws.append([_label(r)] + [r["categories"].get(c, 0) for c in cats])
    ws.freeze_panes = "B2"
    ws.column_dimensions["A"].width = 18


def generate_timeseries_excel(yearly, monthly, location_display: str, output_path: str,
                              monthly_from: int, generated_at: datetime, partial_notice: str | list | None = None) -> dict:
    notes = [n for n in (partial_notice if isinstance(partial_notice, list) else [partial_notice]) if n] + NOTES
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    full_years = [r for r in yearly if not r["is_partial"]]
    ws.append([f"{location_display} -- YouTube monthly + yearly time series"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Generated {generated_at:%Y-%m-%d %H:%M} UTC. Monthly series starts {monthly_from}."])
    ws.append([])
    ws.append(["Videos (total)", sum(r["videos"] for r in yearly)])
    ws.append(["Views (total)", sum(r["views"] for r in yearly)])
    ws.append(["Comments posted (fetched only, dated)", sum(r["comments_posted"] for r in yearly)])
    if full_years:
        best = max(full_years, key=lambda r: r["videos"])
        ws.append(["Busiest full year (uploads)", f"{best['period']} ({best['videos']} videos)"])
    ws.append([])
    ws.append(["How to read this report"])
    ws[f"A{ws.max_row}"].font = Font(bold=True)
    for n in notes:
        ws.append([n])
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 28

    _write_table(wb.create_sheet("Yearly"), yearly)
    _write_table(wb.create_sheet("Monthly"), monthly)
    cats = _category_order(yearly, monthly)
    _write_category_sheet(wb.create_sheet("Category by Year"), yearly, cats)
    _write_category_sheet(wb.create_sheet("Category by Month"), monthly, cats)
    wb.save(output_path)
    return {"sheets_written": wb.sheetnames, "row_counts": {
        "Yearly": len(yearly), "Monthly": len(monthly)}}


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ - monthly + yearly</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--muted:#5d6877;--line:#dde2e8;--a:#1f4e78;--b:#c0703a}
@media (prefers-color-scheme:dark){:root{--bg:#12161c;--card:#1b2129;--ink:#e6eaf0;--muted:#9aa5b4;--line:#2b3440;--a:#6fa8dc;--b:#e0955e}}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:1.5rem;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.kpi b{display:block;font-size:1.5rem}.kpi span{color:var(--muted);font-size:.85rem}
.toggle{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden;margin-bottom:14px}
.toggle button{background:var(--card);color:var(--ink);border:0;padding:8px 18px;cursor:pointer;font:inherit}
.toggle button.on{background:var(--a);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(440px,1fr));gap:14px}
@media (max-width:520px){.grid{grid-template-columns:1fr}}
.card h2{font-size:1rem;margin:0 0 8px}.card canvas{max-height:300px}
.tw{overflow-x:auto;max-height:420px;overflow-y:auto}
table{border-collapse:collapse;width:100%;font-size:.85rem}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child,th:nth-child(10),td:nth-child(10){text-align:left}
th{position:sticky;top:0;background:var(--card)}
.notes{color:var(--muted);font-size:.85rem}
</style></head><body><main>
<h1>__TITLE__</h1>
<p class="sub">YouTube - monthly and yearly side by side. Generated __GEN__ UTC.</p>
<div class="kpis" id="kpis"></div>
<div class="toggle"><button id="bY" class="on">Yearly</button><button id="bM">Monthly (from __MFROM__)</button></div>
<div class="grid">
<div class="card"><h2>Videos uploaded</h2><canvas id="c1"></canvas></div>
<div class="card"><h2>Views (of videos uploaded in period)</h2><canvas id="c2"></canvas></div>
<div class="card"><h2>Engagement rate %</h2><canvas id="c3"></canvas></div>
<div class="card"><h2>Comments posted</h2><canvas id="c4"></canvas></div>
<div class="card"><h2>Active vs new channels</h2><canvas id="c5"></canvas></div>
<div class="card"><h2>Category mix (videos)</h2><canvas id="c6"></canvas></div>
</div>
<div class="card" style="margin-top:14px"><h2 id="tt">Table</h2><div class="tw"><table id="tbl"></table></div></div>
<div class="card notes" style="margin-top:14px"><b>How to read this report</b><ul>__NOTES__</ul></div>
</main>
<script>
const D=__DATA__;let mode='yearly',charts=[];
const fmt=n=>n==null?'-':n.toLocaleString();
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const PAL=['#1f4e78','#c0703a','#4a9d6f','#8e5ea2','#c9a227','#3a8fb7','#b34a4a','#6b7b8c','#7fb069','#a5673f'];
function label(r){return r.period+(r.is_partial?'*':'')}
function kpis(){const y=D.yearly,full=y.filter(r=>!r.is_partial);
 const best=full.length?full.reduce((a,b)=>b.videos>a.videos?b:a):null;
 const el=document.getElementById('kpis');
 const items=[['Videos',y.reduce((s,r)=>s+r.videos,0)],['Views',y.reduce((s,r)=>s+r.views,0)],
 ['Comments posted',y.reduce((s,r)=>s+r.comments_posted,0)],['Busiest full year',best?best.period+' ('+best.videos+')':'-']];
 el.innerHTML=items.map(([k,v])=>'<div class="kpi"><b>'+(typeof v==='number'?fmt(v):v)+'</b><span>'+k+'</span></div>').join('')}
function mk(id,type,labels,datasets,extra){const c=new Chart(document.getElementById(id),{type,data:{labels,datasets},
 options:Object.assign({responsive:true,maintainAspectRatio:true,plugins:{legend:{display:datasets.length>1,labels:{color:css('--ink')}}},
 scales:{x:{ticks:{color:css('--muted'),maxTicksLimit:14},stacked:!!(extra&&extra.stacked)},y:{ticks:{color:css('--muted')},beginAtZero:true,stacked:!!(extra&&extra.stacked)}}},{})});charts.push(c)}
function render(){charts.forEach(c=>c.destroy());charts=[];
 const rows=D[mode],L=rows.map(label);
 mk('c1','bar',L,[{label:'Videos',data:rows.map(r=>r.videos),backgroundColor:PAL[0]}]);
 mk('c2','bar',L,[{label:'Views',data:rows.map(r=>r.views),backgroundColor:PAL[1]}]);
 mk('c3','line',L,[{label:'Engagement %',data:rows.map(r=>r.engagement_rate),borderColor:PAL[2],spanGaps:true,tension:.2}]);
 mk('c4','bar',L,[{label:'Top-level',data:rows.map(r=>r.top_level_comments_posted),backgroundColor:PAL[0]},
  {label:'Replies',data:rows.map(r=>r.comments_posted-r.top_level_comments_posted),backgroundColor:PAL[3]}],{stacked:true});
 mk('c5','line',L,[{label:'Active',data:rows.map(r=>r.active_channels),borderColor:PAL[0]},
  {label:'New',data:rows.map(r=>r.new_channels),borderColor:PAL[1]}]);
 mk('c6','bar',L,D.cats.map((c,i)=>({label:c,data:rows.map(r=>r.categories[c]||0),backgroundColor:PAL[i%PAL.length]})),{stacked:true});
 document.getElementById('tt').textContent=(mode==='yearly'?'Yearly':'Monthly')+' table (* = partial period)';
 const hd=D.cols.map(c=>'<th>'+c[1]+'</th>').join('');
 const body=rows.slice().reverse().map(r=>'<tr>'+D.cols.map(c=>'<td>'+(c[0]==='period'?label(r):(typeof r[c[0]]==='number'?fmt(r[c[0]]):(r[c[0]]==null?'-':r[c[0]])))+'</td>').join('')+'</tr>').join('');
 document.getElementById('tbl').innerHTML='<thead><tr>'+hd+'</tr></thead><tbody>'+body+'</tbody>'}
document.getElementById('bY').onclick=()=>{mode='yearly';bY.className='on';bM.className='';render()};
document.getElementById('bM').onclick=()=>{mode='monthly';bM.className='on';bY.className='';render()};
kpis();render();
</script></body></html>
"""


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def generate_timeseries_html(yearly, monthly, location_display: str, output_path: str,
                             monthly_from: int, generated_at: datetime, partial_notice: str | list | None = None) -> dict:
    notes = [n for n in (partial_notice if isinstance(partial_notice, list) else [partial_notice]) if n] + NOTES
    payload = {"yearly": yearly, "monthly": monthly, "cols": COLUMNS,
               "cats": _category_order(yearly, monthly)}
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = (HTML_TEMPLATE
            .replace("__TITLE__", _esc(location_display))
            .replace("__GEN__", f"{generated_at:%Y-%m-%d %H:%M}")
            .replace("__MFROM__", str(monthly_from))
            .replace("__NOTES__", "".join(f"<li>{_esc(n)}</li>" for n in notes))
            .replace("__DATA__", data_json))
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    return {"row_counts": {"yearly": len(yearly), "monthly": len(monthly)}}


def generate_timeseries_reports(db, location: str, platform: str, excel_path: str | None,
                                html_path: str | None, monthly_from: int = DEFAULT_MONTHLY_FROM,
                                partial_notice: str | list | None = None) -> dict:
    data = load_timeseries_dataset(db, location, platform)
    now = datetime.now(timezone.utc)
    yearly = aggregate_periods(data, "yearly", as_of=now)
    monthly = aggregate_periods(data, "monthly", monthly_from=monthly_from, as_of=now)
    display = load_report_meta(location, platform)["display_name"]
    n_videos = len(data["entities"])
    with_comments = len({c["platform_id"] for c in data["comments"]})
    reported = sum((data["snapshots"].get(p) or {}).get("comment_count") or 0 for p in data["entities"])
    coverage_note = (
        f"COMMENT COVERAGE: comment timestamps were fetched for only {with_comments:,} of {n_videos:,} videos "
        f"({len(data['comments']):,} comments fetched vs ~{reported:,} reported by YouTube across all videos), "
        "so 'Comments posted (fetched only)' undercounts, especially for later years. "
        "'Comments on videos' is complete (YouTube's own count per video) and is the reliable comment-volume metric."
    ) if reported and len(data["comments"]) < 0.9 * reported else None
    notices = [n for n in ([partial_notice] if isinstance(partial_notice, str) else (partial_notice or [])) if n]
    if coverage_note:
        notices.append(coverage_note)
    partial_notice = notices or None
    result = {"yearly_periods": len(yearly), "monthly_periods": len(monthly),
              "videos_without_stats_snapshot": sum(1 for p in data["entities"] if p not in data["snapshots"]),
              "entities_without_category": sum(
                  1 for p in data["entities"] if not (data["entity_analysis"].get(p) or {}).get("category"))}
    if excel_path:
        result["excel"] = generate_timeseries_excel(yearly, monthly, display, excel_path, monthly_from, now, partial_notice)
    if html_path:
        result["html"] = generate_timeseries_html(yearly, monthly, display, html_path, monthly_from, now, partial_notice)
    return result
