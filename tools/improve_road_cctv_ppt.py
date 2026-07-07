#!/usr/bin/env python3
import copy
import re
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET


EMU_PER_PT = 12700
DESIGN_TO_PT = 0.72
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

ET.register_namespace("p", P_NS)
ET.register_namespace("a", A_NS)
ET.register_namespace("r", R_NS)

NS = {"p": P_NS, "a": A_NS, "r": R_NS}


def qn(ns, tag):
    return f"{{{ns}}}{tag}"


def emu(pt):
    # Coordinates below are written in a 2000 x 1125 design grid.
    # The source deck is 16:9 PowerPoint widescreen, 1440 x 810 pt.
    return str(int(round(pt * DESIGN_TO_PT * EMU_PER_PT)))


def add(parent, ns, tag, attrs=None):
    el = ET.SubElement(parent, qn(ns, tag), attrs or {})
    return el


def max_shape_id(root):
    ids = []
    for node in root.findall(".//p:cNvPr", NS):
        try:
            ids.append(int(node.get("id", "0")))
        except ValueError:
            pass
    return max(ids or [1])


def solid_fill(parent, color):
    fill = add(parent, A_NS, "solidFill")
    add(fill, A_NS, "srgbClr", {"val": color})
    return fill


def line_style(parent, color="D9E2EF", width_pt=1.0):
    ln = add(parent, A_NS, "ln", {"w": str(int(width_pt * 12700))})
    solid_fill(ln, color)
    return ln


def text_body(sp, paragraphs, font_size=18, color="1F2937", bold=False,
              bullet=False, align=None, margin_pt=12):
    tx = add(sp, P_NS, "txBody")
    body = add(
        tx,
        A_NS,
        "bodyPr",
        {
            "wrap": "square",
            "lIns": emu(margin_pt),
            "rIns": emu(margin_pt),
            "tIns": emu(7),
            "bIns": emu(7),
        },
    )
    add(body, A_NS, "normAutofit", {"fontScale": "90000", "lnSpcReduction": "20000"})
    add(tx, A_NS, "lstStyle")
    for paragraph in paragraphs:
        p = add(tx, A_NS, "p")
        ppr_attrs = {}
        if align:
            ppr_attrs["algn"] = align
        ppr = add(p, A_NS, "pPr", ppr_attrs)
        if bullet:
            ppr.set("marL", emu(16))
            ppr.set("indent", emu(-10))
            add(ppr, A_NS, "buChar", {"char": "•"})
        r = add(p, A_NS, "r")
        rpr = add(r, A_NS, "rPr", {"lang": "ko-KR", "sz": str(font_size * 100)})
        if bold:
            rpr.set("b", "1")
        solid_fill(rpr, color)
        add(rpr, A_NS, "latin", {"typeface": "Malgun Gothic"})
        add(rpr, A_NS, "ea", {"typeface": "Malgun Gothic"})
        add(r, A_NS, "t").text = paragraph
        add(p, A_NS, "endParaRPr", {"lang": "ko-KR", "sz": str(font_size * 100)})


def textbox(root, sp_tree, shape_id, name, x, y, w, h, paragraphs,
            font_size=18, color="1F2937", bold=False, bullet=False,
            fill=None, border=None, radius="rect", align=None, margin_pt=12):
    sp = ET.Element(qn(P_NS, "sp"))
    nv = add(sp, P_NS, "nvSpPr")
    add(nv, P_NS, "cNvPr", {"id": str(shape_id), "name": name})
    add(nv, P_NS, "cNvSpPr", {"txBox": "1"})
    add(nv, P_NS, "nvPr")
    sppr = add(sp, P_NS, "spPr")
    xfrm = add(sppr, A_NS, "xfrm")
    add(xfrm, A_NS, "off", {"x": emu(x), "y": emu(y)})
    add(xfrm, A_NS, "ext", {"cx": emu(w), "cy": emu(h)})
    prst = "roundRect" if radius == "round" else "rect"
    add(add(sppr, A_NS, "prstGeom", {"prst": prst}), A_NS, "avLst")
    if fill:
        solid_fill(sppr, fill)
    else:
        add(sppr, A_NS, "noFill")
    if border:
        line_style(sppr, border, 1.2)
    else:
        add(sppr, A_NS, "ln").append(ET.Element(qn(A_NS, "noFill")))
    text_body(sp, paragraphs, font_size, color, bold, bullet, align, margin_pt)
    sp_tree.append(sp)


def connector(sp_tree, shape_id, name, x1, y1, x2, y2, color="8BA4C4"):
    cxn = ET.Element(qn(P_NS, "cxnSp"))
    nv = add(cxn, P_NS, "nvCxnSpPr")
    add(nv, P_NS, "cNvPr", {"id": str(shape_id), "name": name})
    add(nv, P_NS, "cNvCxnSpPr")
    add(nv, P_NS, "nvPr")
    sppr = add(cxn, P_NS, "spPr")
    xfrm = add(sppr, A_NS, "xfrm")
    add(xfrm, A_NS, "off", {"x": emu(min(x1, x2)), "y": emu(min(y1, y2))})
    add(xfrm, A_NS, "ext", {"cx": emu(abs(x2 - x1)), "cy": emu(abs(y2 - y1))})
    add(add(sppr, A_NS, "prstGeom", {"prst": "line"}), A_NS, "avLst")
    ln = line_style(sppr, color, 2.2)
    add(ln, A_NS, "tailEnd", {"type": "triangle"})
    sp_tree.append(cxn)


def clear_generated(root):
    sp_tree = root.find(".//p:spTree", NS)
    for child in list(sp_tree):
        c_nv_pr = child.find(".//p:cNvPr", NS)
        if c_nv_pr is not None and c_nv_pr.get("name", "").startswith("codex_"):
            sp_tree.remove(child)


def set_existing_text(root, old_prefix, new_lines):
    for sp in root.findall(".//p:sp", NS):
        texts = sp.findall(".//a:t", NS)
        joined = " ".join((t.text or "").strip() for t in texts).strip()
        if joined.startswith(old_prefix) and texts:
            texts[0].text = new_lines[0]
            for t in texts[1:]:
                t.text = ""
            return


def add_slide_content(root, slide_no, spec):
    clear_generated(root)
    sp_tree = root.find(".//p:spTree", NS)
    sid = max_shape_id(root) + 1

    def box(name, x, y, w, h, text, **kwargs):
        nonlocal sid
        paragraphs = text if isinstance(text, list) else [text]
        textbox(root, sp_tree, sid, f"codex_{slide_no}_{name}", x, y, w, h, paragraphs, **kwargs)
        sid += 1

    def arrow(name, x1, y1, x2, y2):
        nonlocal sid
        connector(sp_tree, sid, f"codex_{slide_no}_{name}", x1, y1, x2, y2)
        sid += 1

    if slide_no == 4:
        cards = [
            ("input", 190, 330, "현장 입력", ["관제사가 등록한 CCTV", "JPEG-over-HTTP 수신", "원본 영상 저장 없음"]),
            ("ai", 760, 330, "AI 이벤트 감지", ["장애물·정지차·위험 상황 후보", "신뢰도와 위치를 함께 표시", "AI는 추천, 최종 판단은 관제사"]),
            ("ops", 1330, 330, "관제 조치", ["지도·영상·이벤트 통합 화면", "관할/연락처·조치 로그", "운영 데이터는 DB에 기록"]),
        ]
        for name, x, y, title, bullets in cards:
            box(name + "_title", x, y, 430, 62, title, font_size=22, bold=True, color="0B3A67", fill="EAF3FB", border="9CB7D6", align="ctr")
            box(name + "_body", x, y + 70, 430, 165, bullets, font_size=16, bullet=True, fill="FFFFFF", border="D6E0EC")
        arrow("a1", 625, 450, 750, 450)
        arrow("a2", 1195, 450, 1320, 450)
        box("summary", 260, 690, 1480, 135, ["핵심: 영상은 실시간 확인용으로만 사용하고, 제품 DB에는 관제사가 다룬 CCTV·이벤트·조치 기록만 남긴다."], font_size=24, bold=True, color="15324A", fill="F7FAFC", border="CAD7E5", align="ctr")

    elif slide_no == 5:
        items = [
            ("탐지 지연", "도로 위 낙하물·정지차·위험 상황은 발견이 늦을수록 2차 사고 위험이 커진다."),
            ("정보 분산", "영상, 지도, 관할 연락처, 조치 기록이 분리되면 관제사의 판단 시간이 길어진다."),
            ("운영 보안", "공개 접근·원본 영상 저장·가짜 운영 데이터는 실제 서비스 신뢰도를 떨어뜨린다."),
            ("확장성", "실시간 관제, GPU 분석, Supabase 전환을 단계적으로 붙일 수 있는 구조가 필요하다."),
        ]
        for idx, (title, body) in enumerate(items):
            x = 210 + (idx % 2) * 820
            y = 330 + (idx // 2) * 245
            box(f"need_{idx}_title", x, y, 700, 52, title, font_size=22, bold=True, color="FFFFFF", fill="174A7C", align="ctr")
            box(f"need_{idx}_body", x, y + 58, 700, 128, body, font_size=17, color="263445", fill="FFFFFF", border="D6E0EC")
        box("principle", 240, 825, 1440, 80, "설계 원칙: 관제사가 직접 등록한 데이터만 운영 화면에 노출하고, AI 결과는 자동 결정보다 검토 가능한 추천으로 제공", font_size=20, bold=True, color="15324A", fill="EEF6F1", border="B8D4C2", align="ctr")

    elif slide_no == 6:
        steps = [
            ("1", "요구사항 확정", "보안·DB·영상 저장 금지·GPU 승인 게이트 정리"),
            ("2", "데이터/계정", "사원 로그인, CCTV/관할/이벤트 CRUD, 제품 DB 정책 구현"),
            ("3", "영상 수신", "노트북 sender → 서버 수신, 실시간 보기 fallback 구성"),
            ("4", "AI 분석", "CPU fallback 우선, GPU는 사용자 승인 후 단기 파일럿"),
            ("5", "관제 UI", "지도·영상·이벤트·조치 로그를 한 화면에서 운영"),
            ("6", "검증/배포", "테스트·문서·GitHub push 후 서버 pull 방식 유지"),
        ]
        for i, (num, title, body) in enumerate(steps):
            x = 180 + i * 295
            box(f"num_{i}", x, 360, 74, 74, num, font_size=28, bold=True, color="FFFFFF", fill="174A7C", align="ctr")
            box(f"step_{i}", x - 35, 455, 245, 155, [title, body], font_size=15, color="263445", fill="FFFFFF", border="D6E0EC", align="ctr")
            if i < len(steps) - 1:
                arrow(f"line_{i}", x + 85, 397, x + 250, 397)
        box("status", 250, 745, 1400, 115, "현재 구현은 로컬 SQLite 기반 운영 화면과 JPEG-over-HTTP 수신을 중심으로 진행 중이며, WebRTC·RunPod GPU·Supabase 실시간 관리는 다음 단계 목표로 분리", font_size=20, bold=True, color="15324A", fill="F7FAFC", border="CAD7E5", align="ctr")

    elif slide_no == 7:
        cols = [
            ("수집", ["공개 CCTV/USB 카메라 sender", "관제사가 등록한 카메라만 사용", "원본 영상 파일 저장 금지"]),
            ("정제", ["프레임 단위 분석 입력", "이벤트 후보와 메타데이터 분리", "테스트 fixture와 제품 DB 분리"]),
            ("저장", ["현재: 로컬 SQLite product.db", "목표: Supabase PostgreSQL/PostGIS", "위치·관할·이벤트 정규화"]),
        ]
        for i, (title, bullets) in enumerate(cols):
            x = 190 + i * 575
            box(f"col_title_{i}", x, 330, 450, 60, title, font_size=22, bold=True, color="FFFFFF", fill="174A7C", align="ctr")
            box(f"col_body_{i}", x, 400, 450, 245, bullets, font_size=17, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("warning", 250, 750, 1400, 95, "주의: 발표·데모에서도 가짜 제품 DB 행을 넣지 않고, 운영 데이터와 테스트 데이터의 경계를 명확히 유지", font_size=22, bold=True, color="7A301D", fill="FFF5ED", border="E6C1AE", align="ctr")

    elif slide_no == 8:
        box("model", 170, 330, 470, 260, ["탐지 대상", "도로 장애물", "정지 차량", "보행자/위험 움직임", "상황별 신뢰도"], font_size=18, bullet=False, fill="FFFFFF", border="D6E0EC", align="ctr")
        box("flow", 765, 315, 520, 290, ["분석 흐름", "프레임 수신 → 객체 탐지 → 이벤트 후보 생성 → 관제 화면 표시 → 관제사 확인"], font_size=20, bold=False, fill="EAF3FB", border="9CB7D6", align="ctr")
        box("policy", 1410, 330, 420, 260, ["운영 정책", "AI는 추천 역할", "GPU는 승인 후 사용", "비용·외부 공개는 하드 게이트"], font_size=18, fill="FFFFFF", border="D6E0EC", align="ctr")
        arrow("left", 650, 460, 755, 460)
        arrow("right", 1295, 460, 1400, 460)
        box("note", 260, 735, 1480, 105, "현재 CPU fallback으로 end-to-end 흐름을 먼저 확인하고, RunPod GPU는 한국 근접 리전 승인 후 제한 시간 파일럿으로 검증", font_size=22, bold=True, color="15324A", fill="F7FAFC", border="CAD7E5", align="ctr")

    elif slide_no == 9:
        box("left", 170, 325, 520, 420, ["실시간 관제", "카메라 영상 확인", "위험 이벤트 목록", "지도 기반 위치 확인", "선택 이벤트 상세"], font_size=18, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("mid", 735, 325, 520, 420, ["운영자 행동", "이벤트 상태 변경", "관할 기관/연락처 확인", "조치 로그 작성", "완료·보류 이력 관리"], font_size=18, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("right", 1300, 325, 520, 420, ["관리 기능", "CCTV 등록·수정", "관할/규칙 관리", "사원 계정 기반 접근", "대시보드/상태 확인"], font_size=18, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("caption", 250, 805, 1400, 70, "목표 화면: 관제사가 영상·지도·이벤트·조치 이력을 화면 전환 없이 빠르게 확인하는 작업 중심 UI", font_size=20, bold=True, color="15324A", fill="EEF6F1", border="B8D4C2", align="ctr")

    elif slide_no == 10:
        wins = [
            ("보안 게이트", "로그인 전 공개 접근 차단, secret·원본 영상·가짜 DB 데이터 금지 원칙 유지"),
            ("운영 DB", "CCTV/관할/이벤트/조치 흐름을 CRUD 단위로 분리해 실제 운영 화면 기반 마련"),
            ("영상 파이프라인", "실시간 수신 fallback을 먼저 구현해 WebRTC 이전에도 검증 가능한 구조 확보"),
            ("배포 방식", "노트북 코드 작성 → GitHub push → 서버 pull 방식으로 제어권을 단순화"),
        ]
        for i, (title, body) in enumerate(wins):
            x = 185 + (i % 2) * 825
            y = 325 + (i // 2) * 245
            box(f"win_{i}", x, y, 700, 175, [title, body], font_size=18, fill="FFFFFF", border="D6E0EC", align="ctr")

    elif slide_no == 11:
        metrics = [
            ("15", "발표 슬라이드", "개요·구현·성과·향후 과제 구성"),
            ("827", "이벤트 행", "CPU fallback 과정에서 생성된 이벤트 보유"),
            ("0", "원본 영상 저장", "초기 운영 원칙상 raw video 저장 안 함"),
            ("5", "하드 게이트", "GPU·공개·영상저장·가짜데이터·secret 관리"),
        ]
        for i, (num, title, body) in enumerate(metrics):
            x = 170 + i * 455
            box(f"metric_num_{i}", x, 330, 360, 105, num, font_size=42, bold=True, color="174A7C", fill="EAF3FB", border="9CB7D6", align="ctr")
            box(f"metric_body_{i}", x, 445, 360, 190, [title, body], font_size=17, color="263445", fill="FFFFFF", border="D6E0EC", align="ctr")
        box("note", 240, 770, 1440, 90, "수치는 2026-07-03 기준 프로젝트 문서의 현재 구현 상태를 기준으로 정리", font_size=20, bold=True, color="15324A", fill="F7FAFC", border="CAD7E5", align="ctr")

    elif slide_no == 12:
        impacts = [
            ("관제 효율", "영상·위치·이벤트·조치 기록을 한 화면에서 확인해 판단 시간을 줄인다."),
            ("안전성", "위험 후보를 빠르게 띄워 2차 사고 예방 가능성을 높인다."),
            ("책임성", "AI 자동 처리 대신 관제사 확인·로그 기반으로 운영 근거를 남긴다."),
            ("확장성", "GPU 분석, WebRTC, Supabase 실시간 관리로 단계적 확장이 가능하다."),
        ]
        for i, (title, body) in enumerate(impacts):
            x = 220 + (i % 2) * 790
            y = 320 + (i // 2) * 240
            box(f"impact_{i}", x, y, 680, 160, [title, body], font_size=18, fill="FFFFFF", border="D6E0EC", align="ctr")

    elif slide_no == 13:
        box("use", 190, 330, 760, 360, ["활용 방안", "지자체·도로공사 관제센터 보조 시스템", "공개 CCTV 기반 위험상황 모니터링", "관제사 조치 이력 기반 운영 리포트", "장애물·정지차 등 도로 위험 이벤트 관리"], font_size=18, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("next", 1050, 330, 760, 360, ["향후 과제", "Supabase/PostGIS 정규화 스키마 이관", "WebRTC 기반 저지연 영상 전송", "RunPod GPU 파일럿 후 탐지 성능 검증", "실제 관제 시나리오별 사용자 테스트"], font_size=18, bullet=True, fill="FFFFFF", border="D6E0EC")
        box("gate", 270, 775, 1360, 85, "GPU·실카메라·외부 공개·비용 발생 작업은 사용자 승인 후 진행", font_size=22, bold=True, color="7A301D", fill="FFF5ED", border="E6C1AE", align="ctr")

    elif slide_no == 14:
        set_existing_text(
            root,
            "· 세종특별자치시",
            [
                "· 세종특별자치시 스마트시티 통합플랫폼 공개 CCTV HLS\n"
                "· 국가교통정보센터(ITS) OpenAPI — CCTV 영상\n"
                "· Ultralytics YOLO 계열 객체 탐지 모델\n"
                "· Supabase PostgreSQL/PostGIS·Realtime 문서\n"
                "· RunPod GPU 운영 검토 자료\n"
                "· ABC ROAD CCTV PROJECT ver 0.4 통합 계획서(2026-07-03 기준)"
            ],
        )


SLIDE_SPECS = {i: True for i in range(4, 15)}


def improve_pptx(src, dst):
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            m = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", item.filename)
            if m and int(m.group(1)) in SLIDE_SPECS:
                root = ET.fromstring(data)
                add_slide_content(root, int(m.group(1)), SLIDE_SPECS[int(m.group(1))])
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            zout.writestr(item, data)


if __name__ == "__main__":
    source = "/mnt/c/Users/wjswp/Downloads/신경망기사단_도로CCTV_발표.pptx"
    output = "outputs/신경망기사단_도로CCTV_발표_개선본.pptx"
    improve_pptx(source, output)
    print(output)
