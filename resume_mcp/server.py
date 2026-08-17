"""FastMCP server exposing resume generation / optimisation as tools."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .engine import ResumeError, _extract_text, build_resume

logging.basicConfig(level=logging.INFO)

mcp = FastMCP("resume")


def _format_result(result: dict) -> str:
    """Render the pipeline output into a human-readable tool result."""
    resume = result["resume"]
    lines = [
        "✅ 简历生成完成",
        "",
        f"【优化/生成说明】{resume.get('optimization_summary', '')}",
        "",
        f"【姓名】{resume.get('name', '')}",
        f"【求职意向】{resume.get('target_position', '')}",
        "",
        f"📄 Word: {result['docx']}",
        f"📄 PDF:  {result['pdf']}",
        "",
        "结构化数据（JSON）：",
        json.dumps(resume, ensure_ascii=False, indent=2),
    ]
    return "\n".join(lines)


@mcp.tool()
async def optimize_resume(
    resume_file_path: str,
    job_position: str,
    requirements: str = "",
    output_dir: str = "",
) -> str:
    """根据目标岗位优化一份已有简历（PDF / .docx / .doc）。

    参数：
      resume_file_path: 简历文件的本地绝对路径（PDF、.docx 或 .doc）。
      job_position: 目标岗位，例如「高级前端工程师」。
      requirements: 可选的额外要求（如「突出项目管理经验」）。
      output_dir: 输出目录；留空则写到输入文件所在目录。

    返回：优化说明、结构化 JSON，以及生成的 .docx / .pdf 绝对路径。
    """
    src = Path(resume_file_path).expanduser()
    if not src.is_file():
        raise ResumeError(f"文件不存在：{resume_file_path}")

    text = await _extract_text(src)
    if not text.strip():
        raise ResumeError("未能从文件中提取到文本")

    out_dir = Path(output_dir).expanduser() if output_dir.strip() else src.parent
    result = await build_resume(
        source_text=text,
        job_position=job_position,
        requirements=requirements,
        mode="optimize",
        output_dir=out_dir,
        stem=src.stem,
    )
    return _format_result(result)


@mcp.tool()
async def generate_resume(
    background: str,
    job_position: str,
    requirements: str = "",
    output_dir: str = "",
) -> str:
    """根据零散背景信息，从零生成一份针对目标岗位的简历。

    参数：
      background: 用户背景信息（教育、工作/实习、项目、技能等自由文本）。
      job_position: 目标岗位，例如「后端开发工程师」。
      requirements: 可选的额外要求。
      output_dir: 输出目录；留空则写到当前工作目录。

    返回：生成说明、结构化 JSON，以及生成的 .docx / .pdf 绝对路径。
    """
    if not background.strip():
        raise ResumeError("generate 模式需要提供背景内容（background）")

    out_dir = Path(output_dir).expanduser() if output_dir.strip() else Path.cwd()
    result = await build_resume(
        source_text=background.strip(),
        job_position=job_position,
        requirements=requirements,
        mode="generate",
        output_dir=out_dir,
        stem="generated",
    )
    return _format_result(result)


def main() -> None:
    """MCP server entry point (stdio transport)."""
    mcp.run()


if __name__ == "__main__":
    main()
