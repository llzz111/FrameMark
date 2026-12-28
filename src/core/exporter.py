"""返修包导出：Excel（内嵌截图）、HTML 清单、Premiere XML / EDL 标记与 ZIP 打包。"""
from __future__ import annotations

import base64
import html
import json
import mimetypes
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage

from .config import EVIDENCE_DIR, OUTPUT_DIR
from .timecode import frame_to_timecode

HEADERS = [
    "问题编号", "帧号", "时间码", "结束帧号", "结束时间码", "持续时长",
    "问题类型", "穿帮描述", "状态", "画面坐标(x,y)", "问题帧截图", "返回修改说明",
]
def _video_name(video: dict) -> str:
    """面向人的源文件展示名：优先原始本地文件名，回退工作副本名。"""
    return video.get("display_name") or video.get("original_name") or video["filename"]


STATUS_CN = {"pending": "待修", "fixed": "已修改", "approved": "复核通过"}
REVIEW_NOTES = (
    "1. 按「问题编号」逐条修改，每条含帧号、时间码与问题帧原图。\n"
    "2. 标注「区间」的问题表示整段持续存在，清单已给出起止时间码、持续时长与区间证据条，请按整段范围修改，而非仅起点一帧。"
)


def _range_text(issue: dict, fps: float) -> str:
    if not issue.get("is_range"):
        return "单帧"
    duration = (int(issue["end_frame_no"]) - int(issue["frame_no"]) + 1) / fps
    return f"区间 {issue['timecode']} → {issue.get('end_timecode') or ''}（{duration:.2f}s / {issue['duration_frames']} 帧）"


def _abs_evidence(rel: str | None) -> Path | None:
    if not rel:
        return None
    p = Path(rel)
    if p.is_absolute():
        return p if p.is_file() else None
    full = EVIDENCE_DIR.parent / p
    return full if full.is_file() else None


def _copy_images(issues: list[dict], img_dir: Path) -> dict[int, dict[str, str]]:
    img_dir.mkdir(parents=True, exist_ok=True)
    mapping: dict[int, dict[str, str]] = {}
    for issue in issues:
        label = issue["issue_label"]
        entry: dict[str, str] = {}
        for key in ("img_main", "img_prev", "img_next", "img_triptych"):
            src = _abs_evidence(issue.get(key))
            if src:
                dst = img_dir / f"{label}_{key.split('_')[-1]}.{src.suffix.lstrip('.')}"
                shutil.copy2(src, dst)
                entry[key] = f"images/{dst.name}"
        mapping[issue["issue_id"]] = entry
    return mapping


def _export_excel(
    issues: list[dict], video: dict, image_map: dict[int, dict[str, str]], out_path: Path
) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "穿帮返修清单"
    ws.append(HEADERS)
    head_fill = PatternFill("solid", fgColor="1F3864")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF", size=11)
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
    widths = [12, 10, 15, 10, 15, 16, 16, 48, 10, 16, 44, 24]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 28

    fps = video["fps"]
    for row_idx, issue in enumerate(issues, start=2):
        coords = f"({issue['norm_x']:.3f}, {issue['norm_y']:.3f})"
        is_range = bool(issue.get("is_range"))
        duration = (int(issue["end_frame_no"]) - int(issue["frame_no"]) + 1) / fps if is_range else 0
        desc = ("【区间】" if is_range else "") + issue["description"]
        ws.cell(row_idx, 1, issue["issue_label"])
        ws.cell(row_idx, 2, issue["frame_no"])
        ws.cell(row_idx, 3, issue["timecode"])
        ws.cell(row_idx, 4, issue.get("end_frame_no") if is_range else "")
        ws.cell(row_idx, 5, issue.get("end_timecode") if is_range else "")
        ws.cell(row_idx, 6, f"{duration:.2f}s" if is_range else "单帧")
        ws.cell(row_idx, 7, issue["category"])
        ws.cell(row_idx, 8, desc)
        ws.cell(row_idx, 9, STATUS_CN.get(issue["status"], issue["status"]))
        ws.cell(row_idx, 10, coords)
        ws.cell(row_idx, 12, "")
        for c in ws[row_idx]:
            c.alignment = Alignment(vertical="center", wrap_text=True)
        imgs = image_map.get(issue["issue_id"], {})
        rel = (imgs.get("img_triptych") if is_range else None) or imgs.get("img_main")
        if rel:
            src = out_path.parent / rel
            with PILImage.open(src) as im:
                w, h = im.size
                scale = min(1.0, (480 if is_range else 240) / max(1, w))
                disp_w, disp_h = int(w * scale), int(h * scale)
            xl_img = XLImage(str(src))
            xl_img.width, xl_img.height = disp_w, disp_h
            ws.add_image(xl_img, f"K{row_idx}")
            ws.row_dimensions[row_idx].height = max(36, disp_h + 6)
        else:
            ws.row_dimensions[row_idx].height = 32
    ws.freeze_panes = "A2"
    meta = wb.create_sheet("返修信息")
    meta.append(["源文件", _video_name(video), "帧率", video["fps"], "总帧数", video["frame_count"]])
    meta.append(["问题总数", len(issues), "导出时间", datetime.now().isoformat(timespec="seconds")])
    wb.save(out_path)


def _data_uri(path: Path | None) -> str:
    """将图片内嵌为 data URI，使 HTML 清单脱离 images 目录也能独立显示。"""
    if not path or not path.is_file():
        return ""
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


HTML_STYLE = """
*{box-sizing:border-box}
body{font-family:"Microsoft YaHei",sans-serif;margin:0;background:#f5f6f8;color:#1f2430;line-height:1.6}
.top{background:#1f3864;color:#fff;padding:20px 0}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px}
h1{margin:0;font-size:21px;font-weight:700}
.sub{opacity:.88;font-size:13px;margin-top:6px;word-break:break-all}
.content{max-width:1180px;margin:24px auto;padding:0 20px}
.panel{background:#fff;border:1px solid #e4e7ec;border-radius:10px;padding:16px 20px;margin-bottom:18px}
.notes{border-left:4px solid #3538cd}
.notes h2{margin:0 0 8px;font-size:14px;color:#3538cd}
.notes ol{margin:0;padding-left:20px;font-size:13px;color:#475467}
.legend{margin-top:10px;padding-top:10px;border-top:1px solid #e4e7ec;font-size:12px;color:#667085}
.index h2{margin:0 0 12px;font-size:14px}
.index-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:8px}
.index-list a{display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid #e4e7ec;border-radius:7px;text-decoration:none;color:#1f2430;font-size:13px;background:#fff}
.index-list a:hover{border-color:#3538cd;background:#f8f9ff}
.index-list a.visited{background:#f2f4f7;color:#667085}
.idx-id{font-weight:700;color:#d92d20}
.index-list code{font-family:Consolas,monospace;font-size:12px;color:#475467;margin-left:auto}
.index-list .range{background:#fff4e5;color:#b54708;border:1px solid #f7c98c;padding:1px 6px;border-radius:4px;font-size:11px}
.issue{background:#fff;border:1px solid #e4e7ec;border-radius:10px;padding:18px 20px;margin-bottom:16px;scroll-margin-top:16px}
.issue.ranged{border-left:4px solid #f79009}
.issue:target{outline:2px solid #3538cd;outline-offset:2px}
.head{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.badge{background:#d92d20;color:#fff;padding:3px 9px;border-radius:6px;font-size:13px;font-weight:700}
.cat{font-size:14px;font-weight:700}
.range{background:#fff4e5;color:#b54708;border:1px solid #f7c98c;padding:2px 7px;border-radius:5px;font-size:12px;font-weight:700}
.status{margin-left:auto;padding:3px 10px;border-radius:6px;font-size:12px;font-weight:700}
.status.pending{background:#fff4e5;color:#b54708}
.status.fixed{background:#ecfdf3;color:#067647}
.status.approved{background:#eef2ff;color:#3538cd}
.tc-row{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-top:10px;padding:8px 12px;background:#f8f9fb;border-radius:7px}
.tc-main{font-family:Consolas,monospace;font-size:20px;font-weight:700;letter-spacing:.5px}
.tc-frame{font-family:Consolas,monospace;font-size:12px;color:#667085}
.tc-range{font-family:Consolas,monospace;font-size:14px;color:#b54708;font-weight:700}
.tc-dur{font-size:12px;color:#667085;margin-left:auto}
.desc{font-size:16px;font-weight:600;margin:12px 0}
.imgs{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-start}
.figure{flex:1 1 320px;max-width:620px;min-width:0;padding:0;border:1px solid #d0d5dd;border-radius:7px;background:#fafbfc;overflow:hidden;cursor:zoom-in;font:inherit;color:inherit;text-align:left;display:block}
.figure.wide{flex:1 1 100%;max-width:none}
.figure:focus-visible{outline:2px solid #3538cd;outline-offset:2px}
.figure img{display:block;width:100%;height:auto;max-height:340px;object-fit:contain;background:#fafbfc}
.figure.wide img{max-height:280px}
.figcap{display:block;font-size:12px;color:#667085;padding:6px 10px;border-top:1px solid #e4e7ec;background:#fff}
.meta{font-size:12px;color:#667085;margin-top:12px}
.to-top{display:inline-block;margin-top:8px;font-size:12px;color:#3538cd;text-decoration:none}
.lightbox{position:fixed;inset:0;background:rgba(15,23,42,.86);display:flex;align-items:center;justify-content:center;z-index:99;padding:24px}
.lightbox.hidden{display:none}
.lightbox img{max-width:92vw;max-height:84vh;object-fit:contain;border-radius:6px}
.lb-cap{position:absolute;bottom:20px;left:0;right:0;text-align:center;color:#fff;font-size:13px}
.lb-btn{position:absolute;background:rgba(255,255,255,.16);border:0;color:#fff;font-size:26px;width:44px;height:44px;border-radius:50%;cursor:pointer;line-height:1}
.lb-close{top:18px;right:20px}.lb-prev{left:20px;top:50%;transform:translateY(-50%)}.lb-next{right:20px;top:50%;transform:translateY(-50%)}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap}
@media print{body{background:#fff}.top{background:#1f3864;color:#fff;-webkit-print-color-adjust:exact;print-color-adjust:exact}.index,.to-top,.lightbox{display:none!important}.issue,.panel{box-shadow:none;border:1px solid #d0d5dd;break-inside:avoid}.figure img{max-height:none}.figure,.figure.wide{max-width:none}}
"""

HTML_SCRIPT = """
(function(){
  var box=document.getElementById('lightbox'), img=document.getElementById('lbImg'), cap=document.getElementById('lbCap');
  var figs=Array.prototype.slice.call(document.querySelectorAll('.figure'));
  var group=[], cur=-1;
  function show(i){cur=i;var f=group[i];if(!f)return;var im=f.querySelector('img');img.src=im.src;img.alt=im.alt;cap.textContent=f.getAttribute('data-cap');box.classList.remove('hidden');}
  function close(){box.classList.add('hidden');img.removeAttribute('src');}
  figs.forEach(function(f){
    f.addEventListener('click',function(){
      var g=f.getAttribute('data-group');
      group=figs.filter(function(x){return x.getAttribute('data-group')===g;});
      show(group.indexOf(f));
    });
  });
  document.getElementById('lbClose').onclick=close;
  document.getElementById('lbPrev').onclick=function(){if(group.length)show((cur-1+group.length)%group.length);};
  document.getElementById('lbNext').onclick=function(){if(group.length)show((cur+1)%group.length);};
  box.addEventListener('click',function(e){if(e.target===box)close();});
  document.addEventListener('keydown',function(e){
    if(box.classList.contains('hidden'))return;
    if(e.key==='Escape')close();
    else if(e.key==='ArrowLeft'){e.preventDefault();document.getElementById('lbPrev').click();}
    else if(e.key==='ArrowRight'){e.preventDefault();document.getElementById('lbNext').click();}
  });
  Array.prototype.forEach.call(document.querySelectorAll('.index-list a'),function(a){
    a.addEventListener('click',function(){a.classList.add('visited');});
  });
})();
"""


def _export_html(
    issues: list[dict], video: dict, out_path: Path
) -> None:
    """生成完全自包含的单文件 HTML：样式、图片、索引、说明与放大脚本全部内嵌。"""
    cards = []
    index_items = []
    fps = video["fps"]
    for issue in issues:
        main = _data_uri(_abs_evidence(issue.get("img_main")))
        tri = _data_uri(_abs_evidence(issue.get("img_triptych")))
        is_range = bool(issue.get("is_range"))
        label = html.escape(issue["issue_label"])
        cat = html.escape(issue["category"])
        desc = html.escape(issue["description"])
        status = issue["status"]
        status_cn = STATUS_CN.get(status, status)
        status_cls = status if status in STATUS_CN else "pending"
        duration = (int(issue["end_frame_no"]) - int(issue["frame_no"]) + 1) / fps if is_range else 0

        if is_range:
            tc_row = (
                f'<div class="tc-row"><span class="tc-main">{html.escape(issue["timecode"])}</span>'
                f'<span class="tc-frame">起点帧 #{issue["frame_no"]}</span>'
                f'<span class="tc-range">→ {html.escape(issue.get("end_timecode") or "")}</span>'
                f'<span class="tc-frame">终点帧 #{issue["end_frame_no"]}</span>'
                f'<span class="tc-dur">区间 {duration:.2f}s / {issue["duration_frames"]} 帧</span></div>'
            )
            range_tag = '<span class="range">区间</span>'
            idx_range = '<span class="range">区间</span>'
        else:
            tc_row = (
                f'<div class="tc-row"><span class="tc-main">{html.escape(issue["timecode"])}</span>'
                f'<span class="tc-frame">帧 #{issue["frame_no"]}</span>'
                '<span class="tc-dur">单帧</span></div>'
            )
            range_tag = ''
            idx_range = ''

        figures = []
        if is_range and tri:
            tri_cap = f"{label} 区间证据条（按起止/中点抽样）"
            figures.append(
                f'<button type="button" class="figure wide" data-group="{label}" data-cap="{html.escape(tri_cap, quote=True)}" '
                f'aria-label="放大查看 {html.escape(tri_cap, quote=True)}">'
                f'<img src="{tri}" alt="{html.escape(tri_cap, quote=True)}" />'
                f'<span class="figcap">{html.escape(tri_cap)}</span></button>'
            )
        if main:
            main_cap = f"{label} 起点帧（原始帧）" if is_range else f"{label} 问题帧（原始帧）"
            figures.append(
                f'<button type="button" class="figure" data-group="{label}" data-cap="{html.escape(main_cap, quote=True)}" '
                f'aria-label="放大查看 {html.escape(main_cap, quote=True)}">'
                f'<img src="{main}" alt="{html.escape(main_cap, quote=True)}" />'
                f'<span class="figcap">{html.escape(main_cap)}</span></button>'
            )
        fig_html = "".join(figures) or '<p class="meta">暂无证据图</p>'
        block = f"""
        <article class="issue{' ranged' if is_range else ''}" id="{label}">
          <div class="head"><span class="badge">{label}</span>
            {range_tag}<span class="cat">{cat}</span>
            <span class="status {status_cls}">{status_cn}</span>
          </div>
          {tc_row}
          <p class="desc">{desc}</p>
          <div class="imgs">{fig_html}</div>
        </article>"""
        cards.append(block)
        index_items.append(
            f'<a href="#{label}" title="{desc}"><span class="idx-id">{label}</span>'
            f'<span>{cat}</span>{idx_range}<code>{html.escape(issue["timecode"])}</code></a>'
        )
    note_lines = [line.split(". ", 1)[-1] for line in REVIEW_NOTES.splitlines()]
    export_time = datetime.now().strftime("%Y-%m-%d %H:%M")
    doc = (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>穿帮返修清单 - {html.escape(_video_name(video))}</title>"
        f"<style>{HTML_STYLE}</style></head><body>"
        '<h2 class="sr-only">穿帮返修清单，含问题索引、时间码、描述与可放大的证据图</h2>'
        '<header class="top"><div class="wrap">'
        "<h1>穿帮返修清单</h1>"
        f'<div class="sub">源文件：{html.escape(_video_name(video))} ｜ 帧率：{fps} fps ｜ 总帧数：{video.get("frame_count", "—")}'
        f' ｜ 问题数：{len(issues)} ｜ 导出时间：{export_time} ｜ 修改后请按问题编号逐条复核</div>'
        "</div></header>"
        '<div class="content">'
        '<section class="panel notes"><h2>返修说明</h2><ol>'
        + "".join(f"<li>{html.escape(line)}</li>" for line in note_lines)
        + '</ol><div class="legend">图例：单帧问题仅附问题帧原图；区间问题附区间证据条与起点帧，证据条中的文字标签为帧号与时间码。所有证据图均由源视频按帧号精确抽取，未叠加任何标注；点击任意证据图可放大核对，支持 Esc 关闭、← / → 切换本条多图。</div></section>'
        + (
            '<nav class="panel index" id="top"><h2>问题索引（点击跳转）</h2><div class="index-list">'
            + "".join(index_items) + "</div></nav>" if index_items else ""
        )
        + f"<main>{''.join(cards) if cards else '<p>暂无问题记录</p>'}</main>"
        + ('<a class="to-top" href="#top">↑ 返回问题索引</a>' if index_items else "")
        + "</div>"
        '<div id="lightbox" class="lightbox hidden" role="dialog" aria-modal="true" aria-label="证据图放大">'
        '<button id="lbClose" class="lb-btn lb-close" type="button" aria-label="关闭">×</button>'
        '<button id="lbPrev" class="lb-btn lb-prev" type="button" aria-label="上一张">‹</button>'
        '<img id="lbImg" alt="" />'
        '<button id="lbNext" class="lb-btn lb-next" type="button" aria-label="下一张">›</button>'
        '<div id="lbCap" class="lb-cap"></div></div>'
        f"<script>{HTML_SCRIPT}</script></body></html>"
    )
    out_path.write_text(doc, encoding="utf-8")


def export_html_only(video: dict, issues: list[dict]) -> Path:
    """仅生成可直接发送给制作者的单文件 HTML 清单。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = OUTPUT_DIR / f"穿帮返修清单_{video['fingerprint'][:10]}_{stamp}.html"
    _export_html(issues, video, out)
    return out


def _export_premiere_xml(issues: list[dict], video: dict, out_path: Path) -> None:
    fps = int(round(video["fps"])) or 25
    dur = max(1, int(video["frame_count"] or 0))
    markers = []
    for i, issue in enumerate(issues, 1):
        range_note = f" {_range_text(issue, video['fps'])}" if issue.get("is_range") else ""
        comment = html.escape(
            f"{issue['issue_label']} [{issue['category']}]{range_note} {issue['description']}",
            quote=False,
        ).replace("--", "—")
        markers.append(
            f"    <marker>\n      <id>marker-{i}</id>\n      <start>{issue['frame_no']}</start>\n"
            f"      <comment>{comment}</comment>\n    </marker>"
        )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="4">
  <sequence id="sequence-review">
    <name>{html.escape(_video_name(video))} - 审片标记</name>
    <duration>{dur}</duration>
    <timecode>
      <base>{fps}</base>
      <string>00:00:00:00</string>
      <frame>0</frame>
      <displayformat>NDF</displayformat>
    </timecode>
{chr(10).join(markers)}
  </sequence>
</xmeml>
"""
    out_path.write_text(xml, encoding="utf-8")


def _edl_note(text: str, limit: int = 100) -> str:
    """EDL 注释必须为单行：归一换行/空白并限制长度，避免破坏行结构。"""
    clean = " ".join(str(text or "").split())
    return clean[:limit] + ("…" if len(clean) > limit else "")


def _export_edl(issues: list[dict], video: dict, out_path: Path) -> None:
    lines = ["TITLE: REVIEW NOTES", "FCM: NON-DROP FRAME", ""]
    for idx, issue in enumerate(issues, 1):
        tc = issue["timecode"]
        lines.append(
            f"{idx:03d}  AX       V     C        {tc} {tc} {tc} {tc}"
        )
        lines.append(f"* FROM CLIP NAME: {_edl_note(_video_name(video), 120)}")
        range_note = f" {_range_text(issue, video['fps'])}" if issue.get("is_range") else ""
        note = _edl_note(
            f"{issue['issue_label']} [{issue['category']}]{range_note} "
            f"{issue['description']} (frame {issue['frame_no']})"
        )
        lines.append(f"* {note}")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def export_package(video: dict, issues: list[dict]) -> dict:
    """生成完整返修包目录并打包为 ZIP。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = OUTPUT_DIR / f"review_{video['fingerprint']}_{stamp}"
    folder.mkdir(parents=True, exist_ok=True)
    image_map = _copy_images(issues, folder / "images")
    xlsx = folder / "穿帮返修清单.xlsx"
    html_file = folder / "穿帮返修清单.html"
    xml_file = folder / "标记_Premiere.xml"
    edl_file = folder / "标记_CMX3600.edl"
    _export_excel(issues, video, image_map, xlsx)
    _export_html(issues, video, html_file)
    _export_premiere_xml(issues, video, xml_file)
    _export_edl(issues, video, edl_file)
    (folder / "issues.json").write_text(
        json.dumps({"video": video, "issues": issues}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (folder / "返修说明.txt").write_text(
        "返修说明\n"
        + REVIEW_NOTES
        + "\n4. 建议将「标记_Premiere.xml」导入剪辑软件，按时间线标记定位起点；区间范围以清单中的起止时间码为准。\n",
        encoding="utf-8",
    )
    zip_path = OUTPUT_DIR / f"{folder.name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(folder))
    return {
        "folder": str(folder),
        "zip": str(zip_path),
        "xlsx": str(xlsx),
        "html": str(html_file),
        "xml": str(xml_file),
        "edl": str(edl_file),
        "issue_count": len(issues),
    }
