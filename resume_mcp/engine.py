"""简历生成核心逻辑（无框架依赖的纯引擎）。

从 resume-generator 后端 `backend/app/routers/resume.py` 抽取，去掉了
FastAPI / JWT 鉴权 / 数据库等依赖，只保留：

    提取文本（PDF/docx/doc）→ LLM 优化或生成 → 渲染 .docx + .pdf

LLM 通过 litellm 调用（DeepSeek 等 OpenAI 兼容端点），配置来自 `config.py`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import tempfile
from pathlib import Path

from .config import get_llm_config

logger = logging.getLogger(__name__)


class ResumeError(Exception):
    """简历生成过程中的可预期错误，message 会直接回传给调用方。"""


# ── LLM prompt ──────────────────────────────────────────────────────────────

RESUME_SYSTEM_PROMPT = """\
你是一个专业的中文简历优化专家。你的任务是根据目标岗位要求优化用户的简历。

## 输出格式（严格遵守JSON）

你必须输出以下JSON格式，不要输出其他任何内容：

```json
{
  "optimization_summary": "优化说明（2-4句话，说明本次优化改写了哪些经历、补强了哪些关键词、如何匹配目标岗位）",
  "name": "姓名",
  "phone": "手机号",
  "email": "邮箱",
  "target_position": "求职意向",
  "summary": "个人总结（2-3句，突出与目标岗位匹配的核心优势）",
  "education": [
    {"school": "学校名", "degree": "学历", "major": "专业", "start": "起始时间", "end": "结束时间", "highlights": ["亮点1", "亮点2"]}
  ],
  "work_experience": [
    {"company": "公司名", "position": "职位", "start": "起始时间", "end": "结束时间", "responsibilities": ["用STAR法则描述，包含量化数据"]}
  ],
  "projects": [
    {"name": "项目名", "role": "角色", "description": "项目描述", "highlights": ["用STAR法则描述，包含量化数据"]}
  ],
  "skills": ["技能1", "技能2"],
  "certificates": ["证书1"],
  "languages": ["语言1 - 水平"]
}
```

## 优化原则

1. 所有工作经历和项目经验必须使用STAR法则（情境-任务-行动-结果）+ 量化数据
2. 根据目标岗位的JD关键词，确保ATS筛选通过率
3. 保留原文中的关键数据（百分比、金额、团队规模等），不可编造
4. 中文简历，语言精炼专业
5. 教育背景如果原文有GPA/排名等亮点要保留
6. "optimization_summary" 字段要具体、真实地说明本次优化做了什么（例如：将某段经历改写为STAR法则、补充了与目标岗位匹配的关键词、突出了某项核心能力），不要写空话套话
"""


RESUME_GENERATE_SYSTEM_PROMPT = """\
你是一个专业的中文简历撰写专家。你的任务是根据用户提供的零散背景信息（教育背景、工作/实习经历、项目经验、技能等），生成一份结构完整、排版规范、针对目标岗位的简历。

## 输出格式（严格遵守JSON）

你必须输出以下JSON格式，不要输出其他任何内容：

```json
{
  "optimization_summary": "生成说明（2-4句话，说明本次简历的结构安排与亮点，例如：将实习经历整理为STAR法则、补充了专业技能板块、突出了与目标岗位匹配的关键词）",
  "name": "姓名",
  "phone": "手机号",
  "email": "邮箱",
  "target_position": "求职意向",
  "summary": "个人总结（2-3句，突出与目标岗位匹配的核心优势）",
  "education": [
    {"school": "学校名", "degree": "学历", "major": "专业", "start": "起始时间", "end": "结束时间", "highlights": ["亮点1", "亮点2"]}
  ],
  "work_experience": [
    {"company": "公司名", "position": "职位", "start": "起始时间", "end": "结束时间", "responsibilities": ["用STAR法则描述，包含量化数据"]}
  ],
  "projects": [
    {"name": "项目名", "role": "角色", "description": "项目描述", "highlights": ["用STAR法则描述，包含量化数据"]}
  ],
  "skills": ["技能1", "技能2"],
  "certificates": ["证书1"],
  "languages": ["语言1 - 水平"]
}
```

## 生成原则

1. 所有工作经历和项目经验必须使用STAR法则（情境-任务-行动-结果）+ 量化数据
2. 根据目标岗位的JD关键词，确保ATS筛选通过率
3. 用户明确提供的信息（学校、公司、时间、百分比、金额等）要如实使用；用户没提供的细节可以合理补全，但不要编造关键事实
4. 用户完全没提供的信息（如姓名、手机号、邮箱），使用占位符「姓名」「手机号」「邮箱」，方便用户后续自行替换
5. 中文简历，语言精炼专业
6. 教育背景、工作经历、项目经验、技能等板块尽量完整；确实没有的板块输出空数组
7. "optimization_summary" 字段要具体、真实地说明本次生成的简历结构与亮点，不要写空话套话
"""


def build_user_prompt(
    resume_text: str, job_position: str, requirements: str = ""
) -> str:
    requirements_section = ""
    if requirements and requirements.strip():
        requirements_section = (
            f"\n\n## 用户的额外要求\n{requirements.strip()}\n"
        )

    return f"""请根据以下原始简历内容和目标岗位，生成优化后的简历JSON。

## 目标岗位
{job_position}
{requirements_section}
## 原始简历内容
{resume_text}

请输出优化后的JSON。只输出JSON，不要输出任何其他文字。"""


def build_generate_prompt(
    content: str, job_position: str, requirements: str = ""
) -> str:
    requirements_section = ""
    if requirements and requirements.strip():
        requirements_section = (
            f"\n\n## 用户的额外要求\n{requirements.strip()}\n"
        )

    return f"""请根据以下用户提供的背景信息和目标岗位，生成一份完整、专业的简历JSON。

## 目标岗位
{job_position}
{requirements_section}
## 用户提供的背景信息
{content}

请输出生成的JSON。只输出JSON，不要输出任何其他文字。"""


# ── text extraction ─────────────────────────────────────────────────────────


def _extract_text_from_pdf(file_path: Path) -> str:
    """Return the plain-text content of a PDF file."""
    from PyPDF2 import PdfReader

    reader = PdfReader(str(file_path))
    pages: list[str] = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            pages.append(text)
    return "\n\n".join(pages)


def _extract_text_from_docx(file_path: Path) -> str:
    """Return the plain-text content of a .docx file."""
    from docx import Document

    doc = Document(str(file_path))
    paragraphs: list[str] = []
    for para in doc.paragraphs:
        if para.text.strip():
            paragraphs.append(para.text)
    return "\n".join(paragraphs)


def _extract_text_from_doc(file_path: Path) -> str:
    """Best-effort plain-text extraction from legacy .doc files via antiword."""
    try:
        result = subprocess.run(
            ["antiword", str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    # Fallback: try catdoc
    try:
        result = subprocess.run(
            ["catdoc", str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    raise ResumeError("Cannot extract text from .doc file — install antiword or catdoc")


async def _extract_text(file_path: Path) -> str:
    """Dispatch to the right extractor based on file extension."""
    suffix = file_path.suffix.lower()

    if suffix == ".pdf":
        return await asyncio.to_thread(_extract_text_from_pdf, file_path)
    if suffix == ".docx":
        return await asyncio.to_thread(_extract_text_from_docx, file_path)
    if suffix == ".doc":
        return await asyncio.to_thread(_extract_text_from_doc, file_path)

    raise ResumeError(f"Unsupported file type: {suffix or file_path.name}")


# ── .docx generation ────────────────────────────────────────────────────────


def _generate_docx(resume_data: dict, output_path: Path) -> None:
    """Render the structured resume data into a .docx file."""
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    doc = Document()

    # Page setup
    section = doc.sections[0]
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)
    section.left_margin = Cm(2.5)
    section.right_margin = Cm(2.5)

    style = doc.styles["Normal"]
    style.font.name = "微软雅黑"
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    # ── Header / Personal Info ──
    name = resume_data.get("name", "")
    name_para = doc.add_paragraph()
    name_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = name_para.add_run(name)
    run.bold = True
    run.font.size = Pt(22)

    contact_items = [
        item
        for item in [
            resume_data.get("phone", ""),
            resume_data.get("email", ""),
        ]
        if item
    ]
    if contact_items:
        contact_para = doc.add_paragraph()
        contact_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        contact_run = contact_para.add_run("  |  ".join(contact_items))
        contact_run.font.size = Pt(10)
        contact_run.font.color.rgb = RGBColor(100, 100, 100)

    # ── Target Position ──
    target = resume_data.get("target_position", "")
    if target:
        doc.add_paragraph()  # spacer
        target_para = doc.add_paragraph()
        target_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        target_run = target_para.add_run(f"求职意向：{target}")
        target_run.bold = True
        target_run.font.size = Pt(12)

    # ── Helper: section heading ──
    def add_section_heading(text: str) -> None:
        doc.add_paragraph()  # spacer
        heading = doc.add_paragraph()
        heading.paragraph_format.space_before = Pt(12)
        heading.paragraph_format.space_after = Pt(6)
        run = heading.add_run(text)
        run.bold = True
        run.font.size = Pt(14)
        # Add bottom border
        from docx.oxml import OxmlElement
        pPr = heading._element.get_or_add_pPr()
        pBdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "8")
        bottom.set(qn("w:space"), "4")
        bottom.set(qn("w:color"), "333333")
        pBdr.append(bottom)
        pPr.append(pBdr)

    # ── Summary ──
    summary = resume_data.get("summary", "")
    if summary:
        add_section_heading("个人总结")
        sp = doc.add_paragraph()
        sp.paragraph_format.first_line_indent = Cm(0.7)
        sp.add_run(summary).font.size = Pt(10.5)

    # ── Education ──
    edu = resume_data.get("education", [])
    if edu:
        add_section_heading("教育背景")
        for e in edu:
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(2)
            left = f"{e.get('school', '')}  |  {e.get('degree', '')} · {e.get('major', '')}"
            right = f"{e.get('start', '')} ~ {e.get('end', '')}"
            run_l = para.add_run(left)
            run_l.bold = True
            run_l.font.size = Pt(10.5)
            para.add_run(f"    {right}").font.size = Pt(10)
            for h in e.get("highlights", []):
                bp = doc.add_paragraph(style="List Bullet")
                bp.add_run(h).font.size = Pt(10)

    # ── Work Experience ──
    work = resume_data.get("work_experience", [])
    if work:
        add_section_heading("工作经历")
        for w in work:
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(2)
            left = f"{w.get('company', '')}  |  {w.get('position', '')}"
            right = f"{w.get('start', '')} ~ {w.get('end', '')}"
            run_l = para.add_run(left)
            run_l.bold = True
            run_l.font.size = Pt(11)
            para.add_run(f"    {right}").font.size = Pt(10)
            for r_text in w.get("responsibilities", []):
                bp = doc.add_paragraph(style="List Bullet")
                bp.add_run(r_text).font.size = Pt(10)

    # ── Projects ──
    projects = resume_data.get("projects", [])
    if projects:
        add_section_heading("项目经验")
        for p in projects:
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(2)
            left = f"{p.get('name', '')}  |  {p.get('role', '')}"
            run_l = para.add_run(left)
            run_l.bold = True
            run_l.font.size = Pt(11)
            for h in p.get("highlights", []):
                bp = doc.add_paragraph(style="List Bullet")
                bp.add_run(h).font.size = Pt(10)

    # ── Skills ──
    skills = resume_data.get("skills", [])
    if skills:
        add_section_heading("专业技能")
        sp = doc.add_paragraph()
        sp.add_run(" · ".join(skills)).font.size = Pt(10)

    # ── Certificates ──
    certs = resume_data.get("certificates", [])
    if certs:
        add_section_heading("证书与资质")
        sp = doc.add_paragraph()
        sp.add_run(" · ".join(certs)).font.size = Pt(10)

    # ── Languages ──
    langs = resume_data.get("languages", [])
    if langs:
        add_section_heading("语言能力")
        sp = doc.add_paragraph()
        sp.add_run(" · ".join(langs)).font.size = Pt(10)

    doc.save(str(output_path))
    logger.info("Generated resume .docx → %s", output_path)


def _generate_pdf(resume_data: dict, output_path: Path) -> None:
    """Render the structured resume data into a .pdf file (reportlab)."""
    import html as _html

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate

    # Built-in CJK font — no external .ttf needed, renders simplified Chinese.
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    FONT = "STSong-Light"

    def esc(value) -> str:
        return _html.escape(str(value))

    base = getSampleStyleSheet()["Normal"]
    name_style = ParagraphStyle(
        "ResumeName", parent=base, fontName=FONT, fontSize=20, leading=26,
        alignment=TA_CENTER, spaceAfter=2,
    )
    contact_style = ParagraphStyle(
        "ResumeContact", parent=base, fontName=FONT, fontSize=9, leading=13,
        alignment=TA_CENTER, textColor=colors.HexColor("#555555"), spaceAfter=8,
    )
    target_style = ParagraphStyle(
        "ResumeTarget", parent=base, fontName=FONT, fontSize=12, leading=16,
        alignment=TA_CENTER, spaceAfter=2,
    )
    heading_style = ParagraphStyle(
        "ResumeHeading", parent=base, fontName=FONT, fontSize=13, leading=18,
        textColor=colors.HexColor("#111111"),
    )
    subhead_style = ParagraphStyle(
        "ResumeSubHead", parent=base, fontName=FONT, fontSize=10.5, leading=15,
        textColor=colors.HexColor("#111111"), spaceBefore=4, spaceAfter=2,
    )
    body_style = ParagraphStyle(
        "ResumeBody", parent=base, fontName=FONT, fontSize=10, leading=15,
        spaceAfter=2,
    )
    bullet_style = ParagraphStyle(
        "ResumeBullet", parent=base, fontName=FONT, fontSize=10, leading=15,
        leftIndent=14, spaceAfter=1,
    )

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        topMargin=1.6 * cm,
        bottomMargin=1.6 * cm,
        leftMargin=2.0 * cm,
        rightMargin=2.0 * cm,
        title="优化简历",
    )
    story: list = []

    def heading(text: str) -> None:
        story.append(
            HRFlowable(
                width="100%",
                thickness=0.7,
                color=colors.HexColor("#333333"),
                spaceBefore=8,
                spaceAfter=5,
            )
        )
        story.append(Paragraph(esc(text), heading_style))

    def bullets(items) -> None:
        for item in items or []:
            if item:
                story.append(Paragraph(esc(f"• {item}"), bullet_style))

    # Personal info
    if resume_data.get("name"):
        story.append(Paragraph(esc(resume_data.get("name", "")), name_style))
    contacts = [
        c for c in [resume_data.get("phone", ""), resume_data.get("email", "")] if c
    ]
    if contacts:
        story.append(Paragraph(esc("  |  ".join(contacts)), contact_style))
    if resume_data.get("target_position"):
        story.append(
            Paragraph(
                esc(f"求职意向：{resume_data.get('target_position', '')}"),
                target_style,
            )
        )

    # Summary
    if resume_data.get("summary"):
        heading("个人总结")
        story.append(Paragraph(esc(resume_data.get("summary", "")), body_style))

    # Education
    edu = resume_data.get("education", []) or []
    if edu:
        heading("教育背景")
        for e in edu:
            left = f"{e.get('school', '')}  |  {e.get('degree', '')} · {e.get('major', '')}"
            right = f"{e.get('start', '')} ~ {e.get('end', '')}"
            story.append(Paragraph(esc(f"{left}　　{right}"), subhead_style))
            bullets(e.get("highlights", []))

    # Work experience
    work = resume_data.get("work_experience", []) or []
    if work:
        heading("工作经历")
        for w in work:
            left = f"{w.get('company', '')}  |  {w.get('position', '')}"
            right = f"{w.get('start', '')} ~ {w.get('end', '')}"
            story.append(Paragraph(esc(f"{left}　　{right}"), subhead_style))
            bullets(w.get("responsibilities", []))

    # Projects
    projects = resume_data.get("projects", []) or []
    if projects:
        heading("项目经验")
        for p in projects:
            left = f"{p.get('name', '')}  |  {p.get('role', '')}"
            story.append(Paragraph(esc(left), subhead_style))
            if p.get("description"):
                story.append(Paragraph(esc(p.get("description", "")), body_style))
            bullets(p.get("highlights", []))

    # Skills
    skills = resume_data.get("skills", []) or []
    if skills:
        heading("专业技能")
        story.append(Paragraph(esc(" · ".join(skills)), body_style))

    # Certificates
    certs = resume_data.get("certificates", []) or []
    if certs:
        heading("证书与资质")
        story.append(Paragraph(esc(" · ".join(certs)), body_style))

    # Languages
    langs = resume_data.get("languages", []) or []
    if langs:
        heading("语言能力")
        story.append(Paragraph(esc(" · ".join(langs)), body_style))

    doc.build(story)
    logger.info("Generated resume .pdf → %s", output_path)


# ── LLM call ────────────────────────────────────────────────────────────────

def _extract_json_object(text: str) -> str | None:
    """Extract the outermost JSON object from an LLM response.

    Handles markdown code fences (```json ... ```), a leading reasoning
    preamble, and trailing prose. Returns the raw JSON substring, or None
    when no balanced object is found.
    """
    import re

    text = text.strip()

    # Strip markdown code fences.
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n", text)
    if fence:
        text = text[fence.end():]
    if text.rstrip().endswith("```"):
        text = text.rstrip()[:-3].rstrip()

    start = text.find("{")
    if start == -1:
        return None

    # Walk the string to find the brace that closes the outermost object,
    # skipping braces that appear inside JSON strings.
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


async def _call_llm(
    source_text: str,
    job_position: str,
    llm_model: str,
    llm_api_key: str | None,
    llm_base_url: str | None,
    requirements: str = "",
    mode: str = "optimize",
) -> dict:
    """Call the LLM with the resume prompt; return parsed JSON."""
    import litellm

    if mode == "generate":
        system_prompt = RESUME_GENERATE_SYSTEM_PROMPT
        user_prompt = build_generate_prompt(source_text, job_position, requirements)
    else:
        system_prompt = RESUME_SYSTEM_PROMPT
        user_prompt = build_user_prompt(source_text, job_position, requirements)

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    kwargs: dict = {
        "model": llm_model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 8192,
        "timeout": 180,
    }
    if llm_api_key:
        kwargs["api_key"] = llm_api_key
    if llm_base_url:
        kwargs["base_url"] = llm_base_url
    # Ask for strict JSON output; not every provider honours this flag, so a
    # rejection is retried without it below.
    kwargs["response_format"] = {"type": "json_object"}

    if not llm_api_key:
        raise ResumeError(
            "LLM API key not configured. Set LLM_API_KEY (and LLM_MODEL / "
            "LLM_BASE_URL) in the environment or .env file."
        )

    logger.info(
        "Calling LLM for resume %s — model=%s",
        "generation" if mode == "generate" else "optimisation",
        llm_model,
    )

    try:
        response = await litellm.acompletion(**kwargs)
    except Exception as exc:
        if "response_format" in kwargs:
            logger.warning(
                "response_format rejected, retrying without it: %s", exc,
            )
            kwargs.pop("response_format", None)
            try:
                response = await litellm.acompletion(**kwargs)
            except Exception as exc2:
                logger.error("LLM call failed: %s", exc2)
                raise ResumeError(f"LLM call failed: {exc2}") from exc2
        else:
            logger.error("LLM call failed: %s", exc)
            raise ResumeError(f"LLM call failed: {exc}") from exc

    choice = response.choices[0] if response.choices else None
    if choice is None:
        raise ResumeError("LLM returned no choices")

    content = getattr(choice.message, "content", None)
    if not content:
        raise ResumeError(f"LLM returned empty response (model={llm_model})")

    json_str = _extract_json_object(content)
    if json_str is None:
        logger.error("No JSON object found in LLM response: %s", content[:500])
        raise ResumeError("LLM response contained no JSON object")

    try:
        return json.loads(json_str)
    except json.JSONDecodeError as exc:
        logger.error(
            "Failed to parse LLM response as JSON: %s\n%s", exc, json_str[:500],
        )
        raise ResumeError(f"Failed to parse LLM response as JSON: {exc}") from exc


# ── orchestration ───────────────────────────────────────────────────────────


async def build_resume(
    *,
    source_text: str,
    job_position: str,
    requirements: str = "",
    mode: str = "optimize",
    output_dir: Path,
    stem: str = "resume",
) -> dict:
    """Run the full pipeline and return {"resume", "docx", "pdf"}.

    ``source_text`` is either extracted resume text (optimize) or free-form
    background info (generate). Files are written into ``output_dir`` as
    ``optimized_resume_<stem>.docx`` / ``.pdf``.
    """
    llm_model, llm_api_key, llm_base_url = get_llm_config()

    resume_data = await _call_llm(
        source_text=source_text,
        job_position=job_position,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        requirements=requirements,
        mode=mode,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    docx_path = output_dir / f"optimized_resume_{stem}.docx"
    pdf_path = output_dir / f"optimized_resume_{stem}.pdf"

    await asyncio.to_thread(_generate_docx, resume_data, docx_path)
    await asyncio.to_thread(_generate_pdf, resume_data, pdf_path)

    return {
        "resume": resume_data,
        "docx": docx_path,
        "pdf": pdf_path,
    }
