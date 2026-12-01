"""금형 수정 의뢰 (W번호) — 의뢰서 접수 뒤 금형 수정 진행 · 일정 추적, 공장장용 작업 목록.

단계: 접수 → 검토 → 수정중 → 수정완료 → T/O확인 → 완료 (보류 · 취소)
- 수정 항목(부위 · 수정 내용)을 체크리스트로 관리한다. 항목을 문제점(L번호)과 연결하면 그 문제점의
  수정 전/후 사진(수정부위 표시)이 작업 목록 · 작업 지시서 · 엑셀에 같이 나온다.
- 일정: 의뢰일 · 요청 납기 · 착수일 · 완료 예정 · 완료일 · 확인 T/O 일. 지연 · 임박 · T/O 결과 대기를 표시한다.
- 연결 문제점과 맞추기: 수정완료 → 문제점 '대책적용', 확인 T/O OK → 문제점 T/O 결과 OK(효과확인),
  NG → 문제점 대책수립 + 의뢰는 다시 수정중(재수정).
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from datetime import date, timedelta
from pathlib import Path

from . import core as LM

STATUSES = ["접수", "검토", "수정중", "수정완료", "T/O확인", "완료", "보류", "취소"]
OPEN = ["접수", "검토", "수정중", "수정완료", "T/O확인"]
BEFORE_DONE = ["접수", "검토", "수정중"]
KINDS = ["품질개선", "설계변경(E.O)", "금형보수", "양산성개선", "기타"]
FIELDS = ["doc_no", "kind", "title", "priority", "requester", "shop", "worker", "req_date", "due", "start_date",
          "plan_end", "end_date", "to_date", "to_result", "cost", "status"]
DATES = {"req_date", "due", "start_date", "plan_end", "end_date", "to_date"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lm_wo (
    id          INTEGER PRIMARY KEY,
    mold_id     INTEGER,
    car         TEXT DEFAULT '',
    vendor      TEXT DEFAULT '',
    part_no     TEXT DEFAULT '',
    part_name   TEXT DEFAULT '',
    doc_no      TEXT DEFAULT '',   -- 의뢰서 번호
    kind        TEXT DEFAULT '',   -- 수정 구분 (품질개선 · 설계변경(E.O) · 금형보수 · 양산성개선 · 기타)
    title       TEXT DEFAULT '',   -- 한 줄 요약
    priority    TEXT DEFAULT '',   -- 상/중/하
    requester   TEXT DEFAULT '',   -- 의뢰자
    shop        TEXT DEFAULT '',   -- 수정처 (공장 · 금형업체)
    worker      TEXT DEFAULT '',   -- 담당 (공장장 · 작업자)
    req_date    TEXT DEFAULT '',   -- 의뢰일 (의뢰서 접수일)
    due         TEXT DEFAULT '',   -- 요청 납기
    start_date  TEXT DEFAULT '',   -- 착수일
    plan_end    TEXT DEFAULT '',   -- 완료 예정
    end_date    TEXT DEFAULT '',   -- 완료일
    to_date     TEXT DEFAULT '',   -- 확인 T/O 일
    to_result   TEXT DEFAULT '',   -- OK/NG
    cost        TEXT DEFAULT '',   -- 비용 · 공수
    status      TEXT DEFAULT '접수',
    note        TEXT DEFAULT '',
    created_at  TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_lm_wo_mold ON lm_wo(mold_id);
CREATE TABLE IF NOT EXISTS lm_wo_items (
    id INTEGER PRIMARY KEY, wo_id INTEGER, seq INTEGER DEFAULT 0, issue_id INTEGER,
    area TEXT DEFAULT '',      -- 수정 부위 · 문제
    method TEXT DEFAULT '',    -- 수정 내용 · 방법
    done INTEGER DEFAULT 0, done_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_lm_wo_items ON lm_wo_items(wo_id);
CREATE TABLE IF NOT EXISTS lm_wo_log (
    id INTEGER PRIMARY KEY, wo_id INTEGER, at TEXT, from_status TEXT, to_status TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS lm_wo_files (
    id INTEGER PRIMARY KEY, wo_id INTEGER,
    kind TEXT DEFAULT '지시서',   -- 대책서 (문제점 발생 · 개선 대책서) / 지시서 (금형 수정 지시서) / 수정사항 (수정 사항 캡처)
    name TEXT DEFAULT '', path TEXT, size INTEGER DEFAULT 0,
    is_image INTEGER DEFAULT 0, w INTEGER DEFAULT 0, h INTEGER DEFAULT 0,
    marks TEXT DEFAULT '', marked_path TEXT DEFAULT '',   -- 그림에 그린 표시 (비율 좌표) · 표시를 그려 넣은 사본
    sha1 TEXT DEFAULT '', sort INTEGER DEFAULT 0, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_lm_wo_files ON lm_wo_files(wo_id);
"""
FILE_KINDS = ["대책서", "지시서", "수정사항"]
FILE_LABEL = {"대책서": "문제점 발생 · 개선 대책서", "지시서": "금형 수정 지시서", "수정사항": "수정 사항 캡처"}
MAX_FILE = 40 * 1024 * 1024


def ensure(conn) -> None:
    conn.executescript(SCHEMA)


def _today(today: date | None) -> date:
    return today or date.today()


def _log(conn, wid: int, frm: str, to: str, note: str = "") -> None:
    conn.execute("INSERT INTO lm_wo_log (wo_id, at, from_status, to_status, note) VALUES (?,?,?,?,?)",
                 (wid, LM._now(), frm, to, note))


def _clean(kw: dict, today: date | None) -> dict:
    v = {}
    for f in FIELDS:
        if f not in kw or kw[f] is None:
            continue
        x = kw[f]
        if f in DATES:
            x = LM.parse_date(x, _today(today)) if str(x).strip() else ""
        elif f == "to_result":
            x = LM.ok_ng(x)
        elif f == "priority":
            x = LM.norm_importance(x)
        elif f == "status":
            x = str(x).strip().replace(" ", "")
            if x not in STATUSES:
                raise ValueError(f"단계는 {', '.join(STATUSES)} 중 하나")
        else:
            x = re.sub(r"[ \t]+", " ", str(x)).strip()
        v[f] = x
    return v


# ---------------- 등록 · 조회 ----------------
def get(conn, wid: int):
    return conn.execute("SELECT * FROM lm_wo WHERE id=?", (wid,)).fetchone()


def items(conn, wid: int) -> list:
    return conn.execute("SELECT * FROM lm_wo_items WHERE wo_id=? ORDER BY seq, id", (wid,)).fetchall()


def log(conn, wid: int) -> list:
    return conn.execute("SELECT * FROM lm_wo_log WHERE wo_id=? ORDER BY id", (wid,)).fetchall()


def _item_from_issue(conn, iid: int) -> dict:
    r = LM.get_issue(conn, iid)
    if not r:
        raise ValueError(f"L{iid} 문제점이 없습니다")
    return {"issue_id": iid, "area": r["problem"], "method": r["countermeasure"]}


def add(conn, mold_id: int, item_list: list[dict] | None = None, today: date | None = None, note: str = "", **kw) -> int:
    """수정 의뢰 등록. item_list: [{issue_id?, area, method}] (issue_id 만 주면 문제점 · 대책으로 채움)."""
    LM.ensure(conn)
    m = LM.get_mold(conn, mold_id)
    if not m:
        raise ValueError(f"금형 {mold_id} 이 없습니다")
    v = _clean(kw, today)
    its = []
    for it in item_list or []:
        it = dict(it)
        if it.get("issue_id") and not (it.get("area") or it.get("method")):
            it = _item_from_issue(conn, int(it["issue_id"])) | {k: x for k, x in it.items() if x}
        if (it.get("area") or it.get("method") or "").strip():
            its.append(it)
    v.setdefault("status", "접수")
    v.setdefault("req_date", _today(today).isoformat())
    if not v.get("title"):
        first = its[0] if its else {}
        v["title"] = re.sub(r"\s+", " ", str(first.get("method") or first.get("area") or "")).strip()[:80]
    if not v.get("priority"):   # 연결 문제점 중 가장 높은 중요도
        imps = [LM.get_issue(conn, int(i["issue_id"]))["importance"] for i in its if i.get("issue_id")]
        v["priority"] = next((x for x in ("상", "중", "하") if x in imps), "")
    cols = ["mold_id", "car", "vendor", "part_no", "part_name", *v.keys(), "created_at", "updated_at"]
    vals = [mold_id, m["car"], m["vendor"], m["part_no"], m["part_name"], *v.values(), LM._now(), LM._now()]
    wid = conn.execute(f"INSERT INTO lm_wo ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals).lastrowid
    for n, it in enumerate(its, 1):
        conn.execute("INSERT INTO lm_wo_items (wo_id, seq, issue_id, area, method) VALUES (?,?,?,?,?)",
                     (wid, n, int(it["issue_id"]) if it.get("issue_id") else None, str(it.get("area") or "").strip(),
                      str(it.get("method") or "").strip()))
    _log(conn, wid, "", v["status"], "등록" + (f" · {note}" if note else ""))
    if note:
        t = _today(today)
        conn.execute("UPDATE lm_wo SET note=? WHERE id=?", (f"[{t.month}/{t.day}] {note}", wid))
    conn.commit()
    return wid


def update(conn, wid: int, note: str | None = None, today: date | None = None, **kw) -> tuple[dict, list[int]]:
    """고치기. 단계를 안 적어도 날짜 · 결과로 단계를 맞춘다: 착수일 → 수정중, 완료일 → 수정완료,
    확인 T/O 일 → T/O확인, T/O OK → 완료, T/O NG → 수정중(재수정). → (의뢰, 함께 바뀐 문제점 L번호)"""
    LM.ensure(conn)
    t = _today(today)
    r = get(conn, wid)
    if not r:
        raise ValueError(f"W{wid} 수정 의뢰가 없습니다")
    v = {k: x for k, x in _clean(kw, today).items() if x != r[k]}
    new = lambda f: v.get(f, r[f])
    st = v.get("status")
    if not st:
        if "to_result" in v and v["to_result"] == "OK":
            st = "완료"
        elif "to_result" in v and v["to_result"] == "NG":
            st = "수정중"
        elif v.get("to_date") and r["status"] in BEFORE_DONE + ["수정완료"] and new("end_date"):
            st = "T/O확인"
        elif v.get("end_date") and r["status"] in BEFORE_DONE:
            st = "수정완료"
        elif v.get("start_date") and r["status"] in ("접수", "검토"):
            st = "수정중"
        if st and st != r["status"]:
            v["status"] = st
    if st == "완료" and new("to_result") == "NG":
        raise ValueError("확인 T/O 결과가 NG 입니다. 재수정 후 결과를 고친 뒤 완료하세요")
    if st == "수정중" and not new("start_date"):
        v["start_date"] = t.isoformat()
    if st in ("수정완료", "T/O확인", "완료") and not new("end_date"):
        v["end_date"] = t.isoformat()
    if st == "수정중" and new("to_result") == "NG" and r["status"] != "수정중":
        note = ((note or "") + " 확인 T/O NG → 재수정").strip()
    if note:
        v["note"] = (r["note"] + "\n" if r["note"] else "") + f"[{t.month}/{t.day}] {note.strip()}"
    changed: list[int] = []
    if v:
        v["updated_at"] = LM._now()
        conn.execute(f"UPDATE lm_wo SET {', '.join(f'{k}=?' for k in v)} WHERE id=?", (*v.values(), wid))
        if st and st != r["status"] or note:
            _log(conn, wid, r["status"], st or r["status"], (note or "").strip())
        if (st and st != r["status"]) or "to_result" in v:
            changed = sync_issues(conn, wid, today, result_changed="to_result" in v)
    conn.commit()
    return dict(get(conn, wid)), changed


def sync_issues(conn, wid: int, today: date | None = None, result_changed: bool = False) -> list[int]:
    """의뢰 단계 · 확인 T/O 결과를 연결 문제점에 반영. 수정완료 → 대책적용(앞 단계였을 때만),
    확인 T/O 결과가 방금 OK → 효과확인 + OK, 방금 NG → 대책수립 + NG (재수정)."""
    r = get(conn, wid)
    order = LM.STATUSES
    out = []
    for iid in {x["issue_id"] for x in items(conn, wid) if x["issue_id"]}:
        i = LM.get_issue(conn, iid)
        if not i or i["status"] in ("종결", "보류"):
            continue
        kw: dict = {}
        if result_changed and r["to_result"] == "OK":
            kw = {"to_after": "O", "to_result": "OK"}
            if order.index(i["status"]) < order.index("효과확인"):
                kw["status"] = "효과확인"
            msg = f"W{wid} 확인 T/O OK"
        elif result_changed and r["to_result"] == "NG":
            kw = {"to_after": "O", "to_result": "NG", "status": "대책수립"}
            msg = f"W{wid} 확인 T/O NG → 재수정"
        elif r["status"] in ("수정완료", "T/O확인", "완료") and order.index(i["status"]) < order.index("대책적용"):
            kw = {"status": "대책적용", "progress": f"금형 수정 완료 (W{wid})"}
            msg = f"W{wid} 금형 수정 완료"
        diff = {k: x for k, x in kw.items() if k == "progress" or str(i[k]) != str(x)}
        if any(k != "progress" for k in diff):              # 단계 · 결과가 실제로 바뀔 때만 (진행 메모는 같이)
            LM.update_issue(conn, iid, note=msg, today=today, **diff)
            out.append(iid)
    return out


def set_item(conn, wid: int, item_id: int | None = None, delete: bool = False, today: date | None = None, **f) -> list:
    """항목 하나 추가 · 고치기 · 지우기 · 완료 표시."""
    if not get(conn, wid):
        raise ValueError(f"W{wid} 수정 의뢰가 없습니다")
    if item_id:
        it = conn.execute("SELECT * FROM lm_wo_items WHERE id=? AND wo_id=?", (item_id, wid)).fetchone()
        if not it:
            raise ValueError("수정 항목이 없습니다")
        if delete:
            conn.execute("DELETE FROM lm_wo_items WHERE id=?", (item_id,))
        else:
            v = {k: f[k] for k in ("area", "method") if k in f and f[k] is not None}
            if "issue_id" in f:
                v["issue_id"] = int(f["issue_id"]) if f["issue_id"] else None
            if "done" in f and bool(f["done"]) != bool(it["done"]):
                v["done"], v["done_at"] = (1, _today(today).isoformat()) if f["done"] else (0, "")
                _log(conn, wid, "", "", f"{'완료' if f['done'] else '완료 취소'}: {it['area'] or it['method']}"[:120])
            if v:
                conn.execute(f"UPDATE lm_wo_items SET {', '.join(f'{k}=?' for k in v)} WHERE id=?", (*v.values(), item_id))
    elif not delete:
        it = dict(f)
        if it.get("issue_id") and not (it.get("area") or it.get("method")):
            it = _item_from_issue(conn, int(it["issue_id"])) | {k: x for k, x in it.items() if x}
        n = (conn.execute("SELECT COALESCE(MAX(seq), 0) FROM lm_wo_items WHERE wo_id=?", (wid,)).fetchone()[0] or 0) + 1
        conn.execute("INSERT INTO lm_wo_items (wo_id, seq, issue_id, area, method) VALUES (?,?,?,?,?)",
                     (wid, n, int(it["issue_id"]) if it.get("issue_id") else None, str(it.get("area") or "").strip(),
                      str(it.get("method") or "").strip()))
    conn.execute("UPDATE lm_wo SET updated_at=? WHERE id=?", (LM._now(), wid))
    conn.commit()
    return items(conn, wid)


def replace_items(conn, wid: int, new: list[dict], today: date | None = None) -> list:
    """화면에서 고친 항목 목록 그대로: id 있는 것은 고치고, 없는 것은 추가, 빠진 것은 지운다 (순서도 맞춤)."""
    have = {x["id"]: x for x in items(conn, wid)}
    keep = set()
    for n, it in enumerate(new, 1):
        iid = int(it["id"]) if it.get("id") else None
        if not (str(it.get("area") or "").strip() or str(it.get("method") or "").strip() or it.get("issue_id")):
            continue
        if iid in have:
            set_item(conn, wid, iid, today=today, area=str(it.get("area") or "").strip(),
                     method=str(it.get("method") or "").strip(), issue_id=it.get("issue_id") or None, done=bool(it.get("done")))
            conn.execute("UPDATE lm_wo_items SET seq=? WHERE id=?", (n, iid))
            keep.add(iid)
        else:
            set_item(conn, wid, today=today, area=it.get("area") or "", method=it.get("method") or "", issue_id=it.get("issue_id") or None)
            nid = conn.execute("SELECT MAX(id) FROM lm_wo_items WHERE wo_id=?", (wid,)).fetchone()[0]
            conn.execute("UPDATE lm_wo_items SET seq=? WHERE id=?", (n, nid))
            keep.add(nid)
    for iid in set(have) - keep:
        conn.execute("DELETE FROM lm_wo_items WHERE id=?", (iid,))
    conn.commit()
    return items(conn, wid)


def delete(conn, wid: int) -> None:
    for f in files(conn, wid):
        remove_file(conn, f["id"], commit=False, log=False)
    for t in ("lm_wo_items", "lm_wo_log"):
        conn.execute(f"DELETE FROM {t} WHERE wo_id=?", (wid,))
    conn.execute("DELETE FROM lm_wo WHERE id=?", (wid,))
    conn.commit()


# ---------------- 첨부: 개선 대책서 · 수정 지시서 · 수정 사항 캡처 ----------------
def _file_dir(cfg: dict, wid: int) -> Path:
    return Path(cfg["photo_dir"]) / f"W{wid}"


def _safe_name(name: str) -> str:
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", Path(str(name or "")).name).strip(" .")
    stem, ext = Path(t).stem[:60], Path(t).suffix[:10]
    return (stem + ext) if stem else ""


def _image(data: bytes):
    """그림이면 (내용, 확장자, 폭, 높이). 캡처(PNG)는 글자가 뭉개지지 않게 PNG 로, 사진은 JPEG. 긴 변 2400 까지."""
    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(data))
        fmt = (im.format or "").upper()
        im.load()
    except Exception:
        return None
    if fmt not in ("PNG", "JPEG", "GIF", "BMP", "WEBP", "TIFF"):
        return None
    im = ImageOps.exif_transpose(im)
    if max(im.size) > 2400:
        im.thumbnail((2400, 2400))
    b = io.BytesIO()
    if fmt in ("PNG", "GIF", "BMP") or im.mode in ("RGBA", "LA", "P"):
        if im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            im = im.convert("RGBA")
        im.save(b, "PNG", optimize=True)
        return b.getvalue(), ".png", im.width, im.height
    im.convert("RGB").save(b, "JPEG", quality=90)
    return b.getvalue(), ".jpg", im.width, im.height


def files(conn, wid: int, kind: str | None = None) -> list:
    sql, a = "SELECT * FROM lm_wo_files WHERE wo_id=?", [wid]
    if kind:
        sql += " AND kind=?"
        a.append(kind)
    return conn.execute(sql + " ORDER BY CASE kind WHEN '대책서' THEN 0 WHEN '지시서' THEN 1 ELSE 2 END, sort, id", a).fetchall()


def get_file(conn, fid: int):
    return conn.execute("SELECT * FROM lm_wo_files WHERE id=?", (fid,)).fetchone()


def file_counts(conn, wid: int) -> dict:
    c = {k: 0 for k in FILE_KINDS}
    for k, n in conn.execute("SELECT kind, COUNT(*) FROM lm_wo_files WHERE wo_id=? GROUP BY kind", (wid,)):
        c[k] = n
    return c


def add_file(conn, cfg: dict, wid: int, kind: str, name: str, data: bytes) -> int | None:
    """첨부 (대책서 · 지시서 · 수정사항). 그림은 줄여서 저장(캡처는 PNG), 문서(PPT · PDF · 엑셀 …)는 그대로. 같은 파일은 한 번만."""
    LM.ensure(conn)
    if not get(conn, wid):
        raise ValueError(f"W{wid} 수정 의뢰가 없습니다")
    kind = kind if kind in FILE_KINDS else "지시서"
    if not data:
        raise ValueError("파일 내용이 없습니다")
    if len(data) > MAX_FILE:
        raise ValueError(f"파일이 너무 큽니다 ({len(data) // 1048576}MB, 40MB 까지)")
    sha = hashlib.sha1(data).hexdigest()
    if conn.execute("SELECT 1 FROM lm_wo_files WHERE wo_id=? AND sha1=?", (wid, sha)).fetchone():
        return None
    name = _safe_name(name) or f"{kind}.bin"
    img = _image(data)
    d = _file_dir(cfg, wid)
    d.mkdir(parents=True, exist_ok=True)
    n = (conn.execute("SELECT COALESCE(MAX(sort), 0) FROM lm_wo_files WHERE wo_id=?", (wid,)).fetchone()[0] or 0) + 1
    if img:
        content, ext, w, h = img
        p = d / f"{n:02d}_{kind}_{Path(name).stem[:40]}{ext}"
    else:
        content, w, h = data, 0, 0
        p = d / f"{n:02d}_{kind}_{name}"
    p.write_bytes(content)
    fid = conn.execute("INSERT INTO lm_wo_files (wo_id, kind, name, path, size, is_image, w, h, sha1, sort, created_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (wid, kind, name, str(p.resolve()), len(content), 1 if img else 0, w, h, sha, n, LM._now())).lastrowid
    _log(conn, wid, "", "", f"첨부 · {FILE_LABEL[kind]}: {name}")
    conn.execute("UPDATE lm_wo SET updated_at=? WHERE id=?", (LM._now(), wid))
    conn.commit()
    return fid


def set_file_marks(conn, cfg: dict, fid: int, marks: list, flat: bytes | None = None) -> None:
    """캡처 그림에 표시 (수정부위 빨강 · 리워크부위 파랑). 원본은 그대로, 표시를 그려 넣은 사본은 인쇄 · 엑셀용."""
    f = get_file(conn, fid)
    if not f or not f["is_image"]:
        raise ValueError("그림 첨부가 아닙니다")
    marks = [m for m in (marks or []) if isinstance(m, dict) and m.get("t") in ("ellipse", "rect", "arrow", "pen")][:60]
    old, path = f["marked_path"], ""
    if marks and flat:
        jpg, _, _ = LM._to_jpeg(flat, 2400)
        p = Path(f["path"]).with_name(Path(f["path"]).stem + "_mark.jpg")
        p.write_bytes(jpg)
        path = str(p.resolve())
    elif marks and old:
        path = old
    if old and old != path:
        Path(old).unlink(missing_ok=True)
    conn.execute("UPDATE lm_wo_files SET marks=?, marked_path=? WHERE id=?",
                 (json.dumps(marks, ensure_ascii=False) if marks else "", path, fid))
    conn.commit()


def set_file_kind(conn, fid: int, kind: str) -> None:
    if kind not in FILE_KINDS:
        raise ValueError(f"첨부 종류는 {', '.join(FILE_KINDS)} 중 하나")
    conn.execute("UPDATE lm_wo_files SET kind=? WHERE id=?", (kind, fid))
    conn.commit()


def remove_file(conn, fid: int, commit: bool = True, log: bool = True) -> None:
    f = get_file(conn, fid)
    if not f:
        return
    for p in (f["path"], f["marked_path"]):
        if p:
            Path(p).unlink(missing_ok=True)
    conn.execute("DELETE FROM lm_wo_files WHERE id=?", (fid,))
    if log:
        _log(conn, f["wo_id"], "", "", f"첨부 삭제 · {FILE_LABEL.get(f['kind'], f['kind'])}: {f['name']}")
    if commit:
        conn.commit()


# ---------------- 일정 ----------------
def delay_of(r, today: date | None = None) -> str:
    t = _today(today)
    if r["status"] in BEFORE_DONE:
        target = r["plan_end"] or r["due"]
        if target and target < t.isoformat():
            return f"수정 {(t - date.fromisoformat(target)).days}일 지연"
    if r["status"] in ("수정완료", "T/O확인") and not r["to_result"] and r["to_date"] and r["to_date"] < t.isoformat():
        return f"T/O 결과 {(t - date.fromisoformat(r['to_date'])).days}일 대기"
    return ""


def soon_of(r, today: date | None = None) -> str:
    t = _today(today)
    if r["status"] in BEFORE_DONE:
        target = r["plan_end"] or r["due"]
        if target and target >= t.isoformat():
            n = (date.fromisoformat(target) - t).days
            if n <= 3:
                return "오늘 완료 예정" if n == 0 else f"완료 D-{n}"
        if r["status"] != "접수" and not (r["plan_end"] or r["due"]):
            return "완료 예정일 필요"
    if r["status"] == "수정완료" and not r["to_date"]:
        return "확인 T/O 일정 필요"
    if r["status"] == "T/O확인" and r["to_date"] and not r["to_result"]:
        n = (date.fromisoformat(r["to_date"]) - t).days
        if 0 <= n <= 3:
            return "오늘 확인 T/O" if n == 0 else f"T/O D-{n}"
    return ""


def _thumb(conn, its: list, wid: int | None = None) -> dict | None:
    """연결 문제점의 수정 전 사진 (표시 있는 것 먼저). 없으면 첨부한 지시서 · 수정 사항 캡처."""
    best = None
    for it in its:
        if not it["issue_id"]:
            continue
        for p in LM.photos(conn, it["issue_id"]):
            score = (p["grp"] == "before", bool(p["marks"]))
            if best is None or score > best[0]:
                best = (score, p)
    if best:
        return dict(best[1])
    if wid:
        f = conn.execute("SELECT * FROM lm_wo_files WHERE wo_id=? AND is_image=1 ORDER BY CASE kind WHEN '지시서' THEN 0 "
                         "WHEN '수정사항' THEN 1 ELSE 2 END, sort, id LIMIT 1", (wid,)).fetchone()
        if f:
            return dict(f) | {"grp": "before", "source": "W"}
    return None


def row_dict(conn, r, today: date | None = None, with_thumb: bool = True) -> dict:
    its = items(conn, r["id"])
    m = LM.get_mold(conn, r["mold_id"])
    keys = m.keys() if m else []
    md = {k: (m[k] if m and k in keys else "") for k in ("pn_label", "mold_no", "asset_no", "mold_maker", "item")}
    return dict(r) | md | {
        "items": [dict(x) for x in its], "done": sum(1 for x in its if x["done"]), "total": len(its),
        "delay": delay_of(r, today), "soon": soon_of(r, today),
        "issues": sorted({x["issue_id"] for x in its if x["issue_id"]}),
        "files": file_counts(conn, r["id"]),
        "thumb": _thumb(conn, its, r["id"]) if with_thumb else None}


def listing(conn, car: str | None = None, vendor: str | None = None, status: str = "open", q: str | None = None,
            mold_id: int | None = None, today: date | None = None) -> list[dict]:
    """목록: 지연 → 우선순위 상 → 완료 예정(가까운 순). status: open / late / all / 단계 이름."""
    LM.ensure(conn)
    sql, a = "SELECT * FROM lm_wo WHERE 1=1", []
    for col, val in (("car", car), ("vendor", vendor), ("mold_id", mold_id)):
        if val:
            sql += f" AND {col}=?"
            a.append(val)
    if status == "open" or status == "late":
        sql += f" AND status IN ({','.join('?' * len(OPEN))})"
        a += OPEN
    elif status == "summary":                 # 점검표: 진행 중 + 최근 2주 안에 끝난 것
        since = (_today(today) - timedelta(days=14)).isoformat()
        sql += f" AND (status IN ({','.join('?' * len(OPEN))}) OR (status IN ('완료', '취소') AND COALESCE(NULLIF(end_date, ''), substr(updated_at, 1, 10)) >= ?))"
        a += OPEN + [since]
    elif status and status != "all":
        sql += " AND status=?"
        a.append(status)
    if q:
        sql += (" AND (part_no LIKE ? OR part_name LIKE ? OR title LIKE ? OR doc_no LIKE ? OR vendor LIKE ? OR shop LIKE ? "
                "OR id IN (SELECT wo_id FROM lm_wo_items WHERE area LIKE ? OR method LIKE ?))")
        a += [f"%{q}%"] * 8
    out = [row_dict(conn, r, today) for r in conn.execute(sql, a).fetchall()]
    if status == "late":
        out = [x for x in out if x["delay"]]
    pri = {"상": 0, "중": 1, "하": 2}
    closed = lambda x: x["status"] not in OPEN
    out.sort(key=lambda x: (closed(x), not x["delay"], pri.get(x["priority"], 3), x["plan_end"] or x["due"] or "9999",
                            -x["id"]))
    return out


def counts(conn, car: str | None = None, today: date | None = None) -> dict:
    LM.ensure(conn)
    sql, a = "SELECT * FROM lm_wo", []
    if car:
        sql += " WHERE car=?"
        a.append(car)
    rows = conn.execute(sql, a).fetchall()
    c = {s: 0 for s in STATUSES}
    for r in rows:
        c[r["status"]] = c.get(r["status"], 0) + 1
    t = _today(today)
    week = [r for r in rows if r["status"] in BEFORE_DONE and (r["plan_end"] or r["due"]) and
            0 <= (date.fromisoformat(r["plan_end"] or r["due"]) - t).days <= 7]
    since = (t - timedelta(days=14)).isoformat()
    return {"stages": c, "open": sum(c[s] for s in OPEN), "late": sum(1 for r in rows if delay_of(r, today)),
            "soon": sum(1 for r in rows if soon_of(r, today)), "week": len(week), "total": len(rows),
            "to_wait": sum(1 for r in rows if r["status"] in ("수정완료", "T/O확인") and not r["to_result"]),
            "done_recent": sum(1 for r in rows if r["status"] == "완료" and (r["end_date"] or (r["updated_at"] or "")[:10]) >= since)}


def for_mold(conn, mid: int) -> list[dict]:
    LM.ensure(conn)
    return [row_dict(conn, r, with_thumb=False) for r in
            conn.execute("SELECT * FROM lm_wo WHERE mold_id=? ORDER BY id DESC", (mid,)).fetchall()]


def for_issue(conn, iid: int) -> list[dict]:
    LM.ensure(conn)
    return [row_dict(conn, r, with_thumb=False) for r in conn.execute(
        "SELECT * FROM lm_wo WHERE id IN (SELECT wo_id FROM lm_wo_items WHERE issue_id=?) ORDER BY id DESC", (iid,)).fetchall()]


# ---------------- 공장장용 엑셀 ----------------
NUM = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


def item_lines(its: list) -> str:
    out = []
    for n, x in enumerate(its):
        head = NUM[n] if n < len(NUM) else f"({n + 1})"
        body = " — ".join(re.sub(r"\s*\n\s*", " / ", y).strip() for y in (x["area"], x["method"]) if y)
        out.append(f"{head} {body}{' (L' + str(x['issue_id']) + ')' if x['issue_id'] else ''}{'  ✔ 완료' if x['done'] else ''}")
    return "\n".join(out)


def files_text(c: dict | None) -> str:
    c = c or {}
    return " · ".join(f"{FILE_LABEL[k].split(' ')[-1] if k != '수정사항' else '수정 캡처'} {c[k]}" for k in FILE_KINDS if c.get(k))


def summary_line(r: dict, n: int = 46) -> str:
    """점검표 한 줄 요약: 수정 요약(없으면 첫 항목) + 항목 수."""
    t = re.sub(r"\s+", " ", r.get("title") or "").strip()
    if not t and r.get("items"):
        x = r["items"][0]
        t = re.sub(r"\s+", " ", " — ".join(y for y in (x["area"], x["method"]) if y)).strip()
    t = t if len(t) <= n else t[:n - 1] + "…"
    return t + (f" 외 {r['total'] - 1}" if r.get("total", 0) > 1 else "")


def _summary_sheet(wb, conn, car: str | None, t: date, today: date | None) -> None:
    """맨 앞 '요약' 시트: 진행 점검표 한 장 (A4 가로 한 장에 맞춤). 진행 중 + 최근 2주 완료."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    rows = listing(conn, car, status="summary", today=today)
    c = counts(conn, car, today)
    ws = wb.create_sheet("요약", 0)
    ws["A1"] = f"금형 수정 진행 점검표 — {car or '전체 차종'} · {t.isoformat()} 기준"
    ws["A1"].font = Font(bold=True, size=14)
    st = " · ".join(f"{s} {c['stages'].get(s, 0)}" for s in OPEN)
    ws["A2"] = (f"진행 중 {c['open']} · 지연 {c['late']} · 이번 주 완료 예정 {c['week']} · 확인 T/O 대기 {c['to_wait']} · "
                f"최근 2주 완료 {c['done_recent']}   |   {st}")
    ws["A2"].font = Font(size=10, color="333333")
    hdr = ["No", "W", "우선", "단계", "진행", "외주처", "품번", "품명", "수정 내용 (요약)", "의뢰", "완료 예정", "일정", "확인 T/O", "수정처 · 담당", "첨부", "점검"]
    thin = Side(style="thin", color="9AA3AD")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(hdr, 1):
        x = ws.cell(4, i, h)
        x.font, x.fill = Font(bold=True, color="FFFFFF", size=9), PatternFill("solid", fgColor="1F3A68")
        x.alignment, x.border = Alignment(horizontal="center", vertical="center"), box
    red, orange, grey = PatternFill("solid", fgColor="FBE9E7"), PatternFill("solid", fgColor="FDF1DF"), PatternFill("solid", fgColor="ECEFF3")
    md = lambda d: f"{int(d[5:7])}/{int(d[8:10])}" if d else ""
    for n, r in enumerate(rows, 1):
        i = n + 4
        fc = r["files"]
        vals = [n, f"W{r['id']}", r["priority"], r["status"], f"{r['done']}/{r['total']}" if r["total"] else "-", r["vendor"],
                r["pn_label"] or r["part_no"], (r["part_name"] or "")[:28], summary_line(r), md(r["req_date"]),
                md(r["plan_end"] or r["due"]), r["delay"] or r["soon"] or "",
                (md(r["to_date"]) + (" " + r["to_result"] if r["to_result"] else "")).strip(),
                " · ".join(x for x in (r["shop"], r["worker"]) if x)[:22],
                ("대" if fc.get("대책서") else "") + ("지" if fc.get("지시서") else "") + ("캡" if fc.get("수정사항") else ""), "□"]
        for k, v in enumerate(vals, 1):
            x = ws.cell(i, k, v)
            x.font = Font(size=9, bold=k == 2)
            x.alignment = Alignment(vertical="center", horizontal="center" if k in (1, 2, 3, 4, 5, 10, 11, 13, 15, 16) else None,
                                    shrink_to_fit=k in (6, 7, 8, 9, 14))
            x.border = box
        if r["delay"]:
            ws.cell(i, 12).fill, ws.cell(i, 12).font = red, Font(size=9, bold=True, color="C4362B")
        elif r["soon"]:
            ws.cell(i, 12).fill = orange
        if r["status"] in ("완료", "취소"):
            for k in range(1, len(hdr) + 1):
                ws.cell(i, k).fill = grey
        ws.row_dimensions[i].height = 16
    for k, w in enumerate([4, 6, 4, 8, 5, 16, 15, 22, 46, 6, 8, 15, 9, 18, 5, 5], 1):
        ws.column_dimensions[get_column_letter(k)].width = w
    ws.cell(len(rows) + 6, 1, "일정: 지연 = 완료 예정(없으면 요청 납기) 지남 · 첨부: 대 = 개선 대책서, 지 = 수정 지시서, 캡 = 수정 사항 캡처 · "
            "점검칸은 회의 때 체크").font = Font(size=8, color="586477")
    ws.freeze_panes = "A5"
    ws.print_title_rows = "4:4"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.3
    ws.page_margins.top = ws.page_margins.bottom = 0.4
    wb.active = 0


def export(conn, cfg: dict, car: str | None = None, status: str = "open", path: Path | None = None,
           today: date | None = None) -> Path:
    """공장장에게 주는 '금형 수정 진행표': 진행 목록(수정 항목 · 수정부위 사진 · 일정 · 지연 표시) + 수정 항목 시트."""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    t = _today(today)
    rows = listing(conn, car, status=status, today=today)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "금형 수정 진행"
    hdr = ["W번호", "우선", "단계", "진행", "차종", "외주처", "품번", "품명", "금형번호 / 자산번호", "수정 구분", "수정 내용 (항목)",
           "수정 부위 사진", "의뢰일", "요청 납기", "착수", "완료 예정", "완료", "일정", "확인 T/O", "T/O 결과", "수정처 · 담당",
           "의뢰서 번호", "최근 메모", "첨부"]
    widths = [8, 6, 9, 7, 10, 14, 15, 26, 20, 11, 60, 34, 11, 11, 11, 11, 11, 16, 11, 8, 16, 12, 34, 22]
    ws["A1"] = f"금형 수정 진행표 — {car or '전체 차종'}"
    ws["A1"].font = Font(bold=True, size=16)
    ws["A2"] = (f"{t.isoformat()} 기준 · {len(rows)}건 · 빨강 = 지연 · 주황 = 3일 이내 · 수정 내용의 (L번호)는 문제점 번호, "
                "사진의 빨간 표시가 수정 부위")
    ws["A2"].font = Font(color="586477")
    thin = Side(style="thin", color="C8CED8")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c, h in enumerate(hdr, 1):
        x = ws.cell(4, c, h)
        x.font, x.fill = Font(bold=True, color="FFFFFF", size=11), PatternFill("solid", fgColor="1F3A68")
        x.alignment, x.border = Alignment(horizontal="center", vertical="center", wrap_text=True), box
    red, orange, grey = PatternFill("solid", fgColor="FBE9E7"), PatternFill("solid", fgColor="FDF1DF"), PatternFill("solid", fgColor="ECEFF3")
    keep: list = []
    for i, r in enumerate(rows, 5):
        its = items(conn, r["id"])
        last = (r["note"] or "").strip().splitlines()[-1:] or [""]
        sched = r["delay"] or r["soon"] or ""
        vals = [f"W{r['id']}", r["priority"], r["status"], f"{r['done']}/{r['total']}" if r["total"] else "-", r["car"], r["vendor"],
                r["pn_label"] or r["part_no"], r["part_name"], " / ".join(x for x in (r["mold_no"], r["asset_no"]) if x),
                r["kind"], (r["title"] + "\n" if r["title"] else "") + item_lines(its), "", r["req_date"], r["due"],
                r["start_date"], r["plan_end"], r["end_date"], sched, r["to_date"], r["to_result"],
                " · ".join(x for x in (r["shop"], r["worker"]) if x), r["doc_no"], last[0], files_text(r["files"])]
        for c, val in enumerate(vals, 1):
            x = ws.cell(i, c, val)
            x.alignment = Alignment(wrap_text=True, vertical="top", horizontal="center" if c in (1, 2, 3, 4, 13, 14, 15, 16, 17, 19, 20) else None)
            x.border = box
            x.font = Font(size=11, bold=c == 1)
        if r["delay"]:
            ws.cell(i, 18).fill = red
            ws.cell(i, 18).font = Font(bold=True, color="C4362B")
        elif r["soon"]:
            ws.cell(i, 18).fill = orange
        if r["status"] in ("완료", "취소"):
            for c in range(1, len(hdr) + 1):
                ws.cell(i, c).fill = grey
        if r["to_result"] == "NG":
            ws.cell(i, 20).font = Font(bold=True, color="C4362B")
        lines = (r["title"] and 1 or 0) + max(1, len(its)) + sum(len(x["method"] or "") // 45 for x in its)
        h = max(18 * lines + 6, 30)
        p = r["thumb"]
        if p:
            LM._place_image(ws, f"L{i}", p["marked_path"] or p["path"], keep)
            h = max(h, 132)
        ws.row_dimensions[i].height = h
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = "E5"
    ws.auto_filter.ref = f"A4:{get_column_letter(len(hdr))}{max(5, len(rows) + 4)}"
    ws.print_title_rows = "4:4"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3            # 열이 많아 A3 가로 한 장 폭에 맞춤
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    # 수정 항목 (한 줄에 한 항목, 공장에서 체크용)
    ws2 = wb.create_sheet("수정 항목")
    h2 = ["W번호", "단계", "외주처", "품번", "품명", "No", "수정 부위 · 문제", "수정 내용 · 방법", "문제점", "완료", "완료일", "완료 예정"]
    for c, h in enumerate(h2, 1):
        x = ws2.cell(1, c, h)
        x.font, x.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3A68")
        x.alignment = Alignment(horizontal="center", vertical="center")
    n = 2
    for r in rows:
        for k, x in enumerate(items(conn, r["id"]), 1):
            vals = [f"W{r['id']}", r["status"], r["vendor"], r["pn_label"] or r["part_no"], r["part_name"], k, x["area"], x["method"],
                    f"L{x['issue_id']}" if x["issue_id"] else "", "✔" if x["done"] else "", x["done_at"], r["plan_end"] or r["due"]]
            for c, val in enumerate(vals, 1):
                ws2.cell(n, c, val).alignment = Alignment(wrap_text=c in (5, 7, 8), vertical="top")
            n += 1
    for c, w in enumerate([8, 9, 14, 15, 26, 5, 40, 48, 8, 6, 11, 11], 1):
        ws2.column_dimensions[get_column_letter(c)].width = w
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:L{max(2, n - 1)}"
    _summary_sheet(wb, conn, car, t, today)
    out = Path(path) if path else LM.export_dir(cfg, car or "전체") / f"{car or '전체'}_금형수정진행_{t.strftime('%Y%m%d')}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out
