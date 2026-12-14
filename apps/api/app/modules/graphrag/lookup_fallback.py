"""Format a lookup answer using the records already returned by Neo4j."""

import math
import re
import unicodedata
from urllib.parse import urlsplit

from app.core.admissions_catalog import CATALOG_YEAR, load_catalog


FILTER_LINK = "[Bộ lọc tuyển sinh](https://foryourfuture.vercel.app/#huong-nghiep)"


class AdmissionsLookupUnavailable(Exception):
    def __init__(self, intent: dict):
        super().__init__("Admissions graph is unavailable")
        self.intent = intent


def _search_key(value: str) -> str:
    value = unicodedata.normalize("NFD", value.casefold()).replace("đ", "d")
    return re.sub(r"[^a-z0-9]", "", value)


def _city_key(value: str) -> str:
    key = _search_key(value).removeprefix("thanhpho").removeprefix("tp")
    return "hochiminh" if key in {"hcm", "saigon"} else key


def build_admissions_reference(intent: dict, target_year: int) -> str:
    score = intent.get("student_score")
    city = intent.get("preferred_city") or ""
    group = intent.get("student_group_code")
    points = f"{score:g}".replace(".", ",")
    location = f" tại {_text(city)}" if city else ""
    combination = f" · Tổ hợp **{_text(group)}**" if group else ""
    sections = [
        f"**{points} điểm{location}**{combination}",
        "Kho tra cứu tổ hợp của trường đang tạm gián đoạn.",
    ]

    if target_year != CATALOG_YEAR:
        sections.append(f"Bảng điểm tham khảo đang có là năm {CATALOG_YEAR}. "
                        f"Bạn chọn năm {target_year}, nên mình chưa thể xác nhận điểm của năm đó.")
    else:
        try:
            schools, _ = load_catalog()
        except (OSError, ValueError):
            schools = []

        city_key = _city_key(city)
        school_key = _search_key(intent.get("target_university_code") or intent.get("target_university") or "")
        majors = [_search_key(value) for value in intent.get("target_career_keywords") or []]
        candidates = []
        for school in schools:
            if city_key and _city_key(school["provinceNew"]) != city_key:
                continue
            if school_key and school_key not in _search_key(school["name"]) and school_key != _search_key(school["shortName"]):
                continue
            programs = (
                (admission["value"], program)
                for program in school["programs"]
                if not majors or any(major in _search_key(program["name"]) for major in majors)
                for admission in program["admissions"]
                if admission["method"] == f"Điểm THPT {CATALOG_YEAR}"
                and admission["scale"] == 30
                and admission["value"] is not None
                and 0 < admission["value"] <= min(score, 30)
            )
            best = max(programs, key=lambda item: item[0], default=None)
            if best:
                candidates.append((*best, school))

        lines = []
        for cutoff, program, school in sorted(candidates, key=lambda item: item[0], reverse=True)[:5]:
            cutoff_text = f"{cutoff:g}".replace(".", ",")
            school_name = _text(school["name"])
            program_name = _text(program["name"])
            source = school["scoreSource"] or school["admissionsUrl"]
            source_link = f" · [Xem nguồn]({source})" if source and urlsplit(source).scheme in {"http", "https"} else ""
            lines.append(f"- **{school_name}** · {program_name} · **{cutoff_text} điểm**{source_link}")
        if lines:
            sections.extend([
                f"**Điểm THPT {CATALOG_YEAR} để đối chiếu**\n\n" + "\n".join(lines),
                "Đây là điểm tham khảo theo phương thức thi THPT. Hãy kiểm tra tổ hợp "
                f"{_text(group) if group else 'xét tuyển'} và điều kiện trong đề án của từng trường.",
            ])
        else:
            sections.append("Mình chưa tìm được mốc điểm THPT phù hợp trong bảng điểm tham khảo.")

    sections.append(f"Bạn có thể xem thêm tại {FILTER_LINK}.")
    return "\n\n".join(sections)


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", " ".join(value.split()))


def _records(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _job_titles(value: object) -> str:
    titles = (_text(job.get("title")) for job in _records(value))
    return ", ".join(list(dict.fromkeys(title for title in titles if title))[:4])


def _cutoffs(value: object) -> list[str]:
    cutoffs = []
    for row in _records(value):
        year = row.get("year")
        score = row.get("score")
        method = _text(row.get("method"))
        if type(year) is not int or not 2000 <= year <= 2100 or not method:
            continue
        if type(score) not in (int, float) or not 0 < score or not math.isfinite(score):
            continue
        formatted_score = str(score).removesuffix(".0").replace(".", ",")
        cutoffs.append(f"- Năm {year} · {method} · {formatted_score} điểm")
    return list(dict.fromkeys(cutoffs))


def build_lookup_fallback(
    lookup_data: dict, *, university_requested: bool, major_requested: bool
) -> str:
    school = lookup_data.get("target_university")
    school_name = _text(school.get("name")) if isinstance(school, dict) else ""
    sections = ["Trợ lý AI đang gián đoạn."]

    programs = []
    for row in _records(lookup_data.get("specific_program_analysis")):
        program_name = _text(row.get("program_name"))
        university_name = _text(row.get("university_name"))
        if not program_name or not university_name:
            continue
        if school_name and university_name.casefold() != school_name.casefold():
            continue

        details = [f"**{program_name}** tại **{university_name}**"]
        cutoffs = _cutoffs(row.get("admission_criteria"))
        if cutoffs:
            details.append("Mốc điểm đã lưu theo năm và phương thức\n\n" + "\n".join(cutoffs))
        else:
            details.append("Dữ liệu tra cứu chưa có mốc điểm kèm năm và phương thức cho chương trình này.")
        jobs = _job_titles(row.get("sample_jobs"))
        if jobs:
            details.append(f"Vị trí việc làm tham khảo liên quan đến chương trình gồm {jobs}.")
        programs.append("\n\n".join(details))

    if programs:
        sections.extend(["**Chương trình tra được**", *dict.fromkeys(programs)])
    elif university_requested and major_requested:
        target = f"**{school_name}**" if school_name else "trường bạn hỏi"
        sections.append(f"Dữ liệu tra cứu chưa xác nhận được ngành bạn hỏi tại {target}.")
    elif university_requested and school_name:
        sections.append(f"Trường tra được là **{school_name}**.")
    else:
        sections.append("Dữ liệu tra cứu hiện chưa đủ để xác nhận thông tin bạn hỏi.")

    career = lookup_data.get("career_insight")
    if isinstance(career, dict):
        career_name = _text(career.get("title"))
        jobs = _job_titles(career.get("positions"))
        if career_name and jobs and not programs:
            sections.append(f"Tham khảo việc làm chung trong lĩnh vực **{career_name}**, gồm {jobs}.")

    sections.append(f"Bạn có thể xem thêm trường, ngành và phương thức xét tuyển tại {FILTER_LINK}.")
    return "\n\n".join(sections)
