import base64
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import date
from http.server import ThreadingHTTPServer
from pathlib import Path

from localmold import core as L
from localmold.config import load_config
from localmold.webapp import Data, make_handler

TODAY = date(2026, 11, 12)

V4_ROWS = [
    ["외주처", "품번", "품명", "금형 제작 업체", "카테고리", "발생 문제점(Problem)", "수리/개선 계획(Improvement)", "발생일정",
     "수정 진행 일정", "작업자 이름", "중요도", "\n수정 후 \nT/O 현황", "T/O 결과", "현재 상태(STATUS)", "금형수정대상"],
    ["ASHA-9", "86511-BN000", "COVER ASSY-FR BUMPER UPR", "A금형", "습합", "측면 BURR", "재습합", "07월 03일", "8/30",
     "금형 수정 완료 (T/O 요청필요)", "상", "", "", "개선 중", "O"],
    ["ASHA-9", "86511-BN000", "COVER ASSY-FR BUMPER UPR", "A금형", "습합", "측면 BURR 재발", "파팅 보강", "08월 14일", "8/30",
     "", "중", "O", "NG", "개선 중", "-"],
    ["ASHA-9", "847D2-BN200", "GARNISH-C/PAD CTR", "B금형", "기타", "금형 내 스크래치", "", "2026. 7. 18", "", "", "하", "", "",
     "관망", "-"],
    ["ASHA-9", "84611-BN000", "CONSOLE-FLOOR", "B금형", "SINK", "리브 싱크", "두께 증대", "7/29", "", "", "중", "O", "OK", "개선 완", "O"],
    ["ASHA-9", "84611-BN000", "CONSOLE-FLOOR", "B금형", "기타", "캘린더 시인성", "캘린더 재적용", "7/29", "", "", "하", "", "", "개선 완", "-"],
    ["ASHA-9", "84611-BN000", "CONSOLE-FLOOR", "B금형", "기타", "-", "", "", "", "", "", "", "", "-", "-"],
]
MASTER_ROWS = [
    ["MOLD ISSUE LIST — ASAH-9", "", "", ""],
    ["NO", "Part No\n(엑셀탭 생성)", "PART NO\n(하이퍼링크)", "PART_NAME", "ITEM", "MOLD TYPE (FAREL NUMBER)", "KR 업체", "습합",
     "TOTAL", "Responsible", "LAST Date", "STATUS", "수정대상\n문제점 수", "T/O\n현황", ""],
    ["1", "", '=HYPERLINK("#")', "", "", "", "", "", "", "", "", "", "", "", ""],
    ["2", "86511-BN000", "86511-BN000", "COVER ASSY-FR BUMPER UPR", "BUMPER", "INJECTION", "A금형", "2", "2", "", "", "", "", "2nd", "2475g"],
    ["3", "86599-BN000", "86599-BN000", "BRKT-FR BUMPER", "BUMPER", "INJECTION", "A금형", "0", "0", "", "-", "-", "0", "1st", ""],
    ["15", "", "", "", "", "", "", "", "", "", "-", "", "", "", ""],
]


def png(color=(200, 60, 60), size=(640, 480)) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


def mkcfg(d: Path):
    cfg = load_config(d / "none.toml")
    cfg.update(db_path=str(d / "data" / "lm.db"), photo_dir=str(d / "data" / "photos"), export_dir=str(d / "data" / "export"))
    return cfg


class ValueTest(unittest.TestCase):
    def test_parse_date(self):
        self.assertEqual(L.parse_date("07월 03일", TODAY), "2026-07-03")
        self.assertEqual(L.parse_date("7/29", TODAY), "2026-07-29")
        self.assertEqual(L.parse_date("2026. 7. 18", TODAY), "2026-07-18")
        self.assertEqual(L.parse_date("2026-07-08 00:00:00", TODAY), "2026-07-08")
        self.assertEqual(L.parse_date("7/14 오전", TODAY), "2026-07-14")
        self.assertEqual(L.parse_date("12/20", date(2027, 1, 5)), "2026-12-20")   # 한 달 넘게 뒤면 작년
        self.assertEqual(L.parse_date("-", TODAY), "")
        self.assertEqual(L.parse_date("↑", TODAY), "")

    def test_map_status(self):
        self.assertEqual(L.map_status("검토 중"), "원인분석")
        self.assertEqual(L.map_status("개선 중", plan="재습합"), "대책수립")
        self.assertEqual(L.map_status("개선 중", progress="금형 수정 완료 (T/O 요청필요)"), "대책적용")
        self.assertEqual(L.map_status("개선 완"), "효과확인")             # T/O OK 가 없으면 검증 필요
        self.assertEqual(L.map_status("개선 완", to_result="OK"), "종결")
        self.assertEqual(L.map_status("개선 완", to_result="NG"), "대책수립")
        self.assertEqual(L.map_status("AQL 협의"), "효과확인")
        self.assertEqual(L.map_status("관망"), "보류")
        self.assertEqual(L.map_status("-"), "발생")
        self.assertEqual(L.map_status("대책적용"), "대책적용")

    def test_mold_status_and_category(self):
        self.assertEqual(L.mold_status(["종결", "대책적용", "원인분석"]), "원인분석")
        self.assertEqual(L.mold_status(["종결", "보류"]), "보류")
        self.assertEqual(L.mold_status([]), "-")
        self.assertEqual(L.norm_category("WELD LINE"), "WELD LINE")
        self.assertEqual(L.norm_category("weld"), "WELD LINE")
        self.assertEqual(L.norm_category("", "리브 싱크 발생"), "SINK")
        self.assertEqual(L.norm_category("", "알 수 없음"), "기타")
        self.assertEqual(L.fmt_part_no("847d2bn200"), "847D2-BN200")
        self.assertTrue(L.is_part_no("83370-BNAA0-INJ"))
        self.assertFalse(L.is_part_no('=HYPERLINK("#")'))
        self.assertEqual(L.vendor_from_name("BC4t CUV_CAR_NAPLAS_REV.1 (매크로).xlsx"), "NAPLAS")


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])
        L.ensure(self.c)

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def test_issue_list_import_is_idempotent_and_keeps_app_edits(self):
        st = L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        self.assertEqual((st["new"], st["skipped"]), (5, 1))
        rows = {r["problem"]: r for r in L.issues(self.c, "CUV")}
        self.assertEqual(rows["측면 BURR"]["status"], "대책적용")
        self.assertEqual(rows["측면 BURR 재발"]["status"], "대책수립")          # 수정 후 T/O NG
        self.assertEqual(rows["측면 BURR 재발"]["recur_of"], rows["측면 BURR"]["id"])
        self.assertEqual(rows["리브 싱크"]["status"], "종결")
        self.assertEqual(rows["캘린더 시인성"]["status"], "효과확인")
        self.assertEqual(rows["금형 내 스크래치"]["status"], "보류")
        self.assertEqual(rows["금형 내 스크래치"]["part_no"], "847D2-BN200")
        self.assertEqual(rows["측면 BURR"]["due"], "2026-08-30")
        self.assertEqual(rows["측면 BURR"]["src_status"], "개선 중")
        # 다시 가져오면 변경 없음, 앱에서 고친 건은 유지
        L.update_issue(self.c, rows["캘린더 시인성"]["id"], status="종결", to_result="OK", today=TODAY)
        st = L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        self.assertEqual((st["new"], st["same"], st["kept"]), (0, 4, 1))
        self.assertEqual(L.get_issue(self.c, rows["캘린더 시인성"]["id"])["status"], "종결")
        car = L.cars(self.c)[0]
        self.assertEqual((car["molds"], car["issues"], car["closed"]), (3, 5, 2))

    def test_master_import_matches_vendor_typo_and_reads_weight(self):
        L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        st = L.import_molds(self.c, "CUV", MASTER_ROWS)
        self.assertEqual((st["new"], st["updated"]), (1, 1))
        ms = {m["part_no"]: m for m in L.molds(self.c, "CUV", "ASHA-9")}
        self.assertEqual(set(ms), {"86511-BN000", "86599-BN000", "847D2-BN200", "84611-BN000"})
        m = ms["86511-BN000"]
        self.assertEqual((m["item"], m["mold_maker"], m["to_round"], m["weight"]), ("BUMPER", "A금형", "2nd", "2475g"))
        self.assertEqual((m["total"], m["counts"]["습합"], m["status"]), (2, 2, "대책수립"))
        self.assertEqual(ms["86599-BN000"]["status"], "-")
        self.assertRaises(ValueError, L.import_molds, self.c, "CUV", MASTER_ROWS[1:])   # 외주처를 알 수 없음

    def _workbook(self) -> bytes:
        import openpyxl
        from openpyxl.drawing.image import Image as XImage
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "MASTER"
        for r in MASTER_ROWS:
            ws.append(r)
        sh = wb.create_sheet("86511-BN000")
        sh.append(["86511-BN000  |  COVER ASSY-FR BUMPER UPR  |  BUMPER  |  INJECTION  |  A금형"])
        sh.append(["🔼 갑지로 돌아가기"])
        sh.append(["NO", "PROBLEM", "CATEGORY", "PART VISUALS (Before)", "MOLD IMPROVEMENT", "DATE", "PART VISUALS (After)",
                   "Remark", "RESULT", "금형수정 대상"])
        sh.append([1, "측면 BURR", "습합", "", "재습합", "2026-07-03", "", "", "개선 중", "O"])
        sh.append([2, "새 문제 (을지에만)", "취출", "", "랩핑", "2026-09-01", "", "", "검토 중", ""])
        for col, color in (("D4", (200, 40, 40)), ("G4", (40, 160, 60)), ("D5", (40, 40, 200))):
            img = XImage(io.BytesIO(png(color)))
            sh.add_image(img, col)
        b = io.BytesIO()
        wb.save(b)
        return b.getvalue()

    def test_vendor_workbook_with_photos(self):
        L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        data = self._workbook()
        st = L.import_any(self.c, self.cfg, "CUV", "CUV_CAR_ASHA-9_REV.1.xlsx", data, "ASHA-9", today=TODAY)
        self.assertEqual(st["kind"], "외주처 엑셀")
        self.assertEqual((st["sheets"], st["new"], st["photos"]), (1, 1, 3))
        a = next(r for r in L.issues(self.c, "CUV") if r["problem"] == "측면 BURR")
        self.assertEqual(a["status"], "대책적용")    # 을지에 진행 열이 없어도 단계가 거꾸로 가지 않음
        self.assertEqual(sorted(p["grp"] for p in L.photos(self.c, a["id"])), ["after", "before"])
        b = next(r for r in L.issues(self.c, "CUV") if r["problem"] == "새 문제 (을지에만)")
        self.assertEqual(([p["grp"] for p in L.photos(self.c, b["id"])], b["status"]), (["before"], "원인분석"))
        st = L.import_any(self.c, self.cfg, "CUV", "x.xlsx", data, "ASHA-9", today=TODAY)
        self.assertEqual((st["new"], st["photos"]), (0, 0))            # 같은 사진은 다시 넣지 않음

    def test_photos_marks_and_export(self):
        L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        iid = L.issues(self.c, "CUV", q="측면 BURR")[0]["id"]
        p1 = L.save_photo(self.c, self.cfg, iid, png(), "before")
        p2 = L.save_photo(self.c, self.cfg, iid, png((10, 10, 10)), "before")
        self.assertIsNone(L.save_photo(self.c, self.cfg, iid, png(), "before"))
        marks = [{"t": "ellipse", "a": {"x": .2, "y": .2}, "b": {"x": .4, "y": .4}, "c": "r"}, {"t": "bogus"}]
        L.set_marks(self.c, self.cfg, p1, marks, png((255, 255, 0)))
        r = self.c.execute("SELECT * FROM lm_photos WHERE id=?", (p1,)).fetchone()
        self.assertEqual(len(json.loads(r["marks"])), 1)
        self.assertTrue(Path(r["marked_path"]).is_file())
        L.move_photo(self.c, p2, -1)
        self.assertEqual([p["id"] for p in L.photos(self.c, iid, "before")], [p2, p1])
        L.set_marks(self.c, self.cfg, p1, [])
        self.assertFalse(Path(r["marked_path"]).exists())
        paths = L.export(self.c, self.cfg, "CUV", out_dir=self.d / "out")
        self.assertEqual(len(paths), 2)                                 # 통합 리스트 + 외주처 1곳
        import openpyxl
        wb = openpyxl.load_workbook(paths[1])
        self.assertEqual(wb.sheetnames[0], "MASTER")
        self.assertIn("86511-BN000", wb.sheetnames)
        self.assertEqual(len(wb["86511-BN000"]._images), 1)
        self.assertEqual(wb["86511-BN000"]["B4"].value, "측면 BURR")
        L.remove_photo(self.c, p2)
        self.assertEqual(len(L.photos(self.c, iid)), 1)

    def test_add_update_rules(self):
        mid, _ = L.upsert_mold(self.c, "CUV", "asha-9", "86511bn000", part_name="FR BUMPER")
        self.assertEqual(L.get_mold(self.c, mid)["part_no"], "86511-BN000")
        self.assertRaises(ValueError, L.add_issue, self.c, mid, problem="")
        iid = L.add_issue(self.c, mid, problem="보스 싱크 0.15mm", importance="상", due="2026-11-01", today=TODAY)
        r = L.get_issue(self.c, iid)
        self.assertEqual((r["category"], r["defect_type"], r["occ_date"]), ("SINK", "싱크", "2026-11-12"))
        self.assertEqual(L.delay_of(r, TODAY), "수정 11일 지연")
        L.update_issue(self.c, iid, status="대책적용", today=TODAY)
        self.assertEqual(L.wait_check(L.get_issue(self.c, iid)), "검증 T/O 필요")
        self.assertRaises(ValueError, L.update_issue, self.c, iid, status="종결", to_result="NG", today=TODAY)
        r = L.update_issue(self.c, iid, status="종결", to_result="OK", note="T3 OK", today=TODAY)
        self.assertEqual((r["closed_at"], r["edited"]), ("2026-11-12", 1))
        self.assertIn("T3 OK", r["note"])
        self.assertEqual([x["to_status"] for x in L.log(self.c, iid)], ["발생", "대책적용", "종결"])


class PhoneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])
        L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def _download(self, docs: dict) -> Path:
        """ArtifactData out_dir 모양 (uploads/<id>.json, '~' 는 '@') + Artifact read 로 받은 사진 (assets/<id>.jpg)."""
        src = self.d / "phone"
        (src / "uploads").mkdir(parents=True)
        (src / "assets").mkdir()
        for i, (doc_id, d) in enumerate(docs.items()):
            (src / "uploads" / f"{doc_id.replace('~', '@')}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            for k in ("asset", "flat"):
                if d.get(k):
                    (src / "assets" / f"{d[k]}.jpg").write_bytes(png((i * 40 % 255, 90, 30 + i)))
        return src

    def test_snapshot_keys_and_phone_import(self):
        snap = L.snapshot(self.c, "CUV")
        self.assertEqual(len(snap), 1)
        x = snap[0]
        self.assertEqual(len(x["molds"]), 3)
        self.assertEqual(len(x["issues"]), 3)                        # 진행 중만 (종결·보류 제외)
        key, lno = next((i[0], i[1]) for i in x["issues"] if i[6] == "측면 BURR")
        mark = [{"t": "ellipse", "a": {"x": .1, "y": .1}, "b": {"x": .2, "y": .2}, "c": "r"}]
        docs = {
            "u1": {"batch": "b1", "car": "CUV", "vendor": "ASHA-9", "part_no": "86511-BN000", "key": key, "l": 0, "grp": "after",
                   "asset": "a" * 32, "flat": "f" * 32, "marks": mark, "memo": "T3 사출품", "at": "2026-11-12T10:00:00Z", "synced": False},
            "u2": {"batch": "b2", "car": "CUV", "vendor": "ASHA-9", "part_no": "86599-BN000", "part_name": "BRKT-FR BUMPER", "key": "", "l": 0,
                   "problem": "보스 크랙", "category": "기타", "importance": "상", "grp": "before", "asset": "b" * 32,
                   "at": "2026-11-12T10:05:00Z", "synced": False},
            "u3": {"batch": "b2", "car": "CUV", "vendor": "ASHA-9", "part_no": "86599-BN000", "key": "", "l": 0, "problem": "보스 크랙",
                   "grp": "before", "asset": "c" * 32, "at": "2026-11-12T10:05:30Z", "synced": False},
            "old": {"car": "CUV", "part_no": "86511-BN000", "asset": "d" * 32, "synced": True},
        }
        ups, base = L.phone_uploads(self._download(docs))
        self.assertEqual([u["id"] for u in ups], ["u1", "u2", "u3"])   # 반영된 건은 빼고 시간순
        res = L.phone_import(self.c, self.cfg, ups, base, today=TODAY)
        self.assertEqual([r["status"] for r in res], ["added", "added", "added"])
        self.assertEqual(res[0]["l"], lno)
        self.assertEqual(res[1]["l"], res[2]["l"])                     # 같은 접수 묶음 = 문제점 1건
        self.assertTrue(res[1].get("new"))
        ph = L.photos(self.c, lno)
        self.assertEqual((ph[0]["grp"], ph[0]["source"], bool(ph[0]["marked_path"])), ("after", "phone", True))
        self.assertIn("폰] T3 사출품", L.get_issue(self.c, lno)["note"])
        n = L.get_issue(self.c, res[1]["l"])
        self.assertEqual((n["problem"], n["importance"], n["status"], n["occ_date"]), ("보스 크랙", "상", "발생", "2026-11-12"))
        self.assertEqual(len(L.photos(self.c, n["id"])), 2)
        self.assertEqual(len(L.molds(self.c, "CUV", "ASHA-9")), 4)      # 목록에 없던 금형은 등록
        again = L.phone_import(self.c, self.cfg, ups, base, today=TODAY)  # 다시 해도 중복 없음
        self.assertEqual([r["status"] for r in again], ["duplicate"] * 3)
        bad = L.phone_import(self.c, self.cfg, [{"id": "x", "car": "CUV", "part_no": "86511-BN000", "key": "", "l": 0, "file": "none.jpg"}],
                             base, today=TODAY)
        self.assertEqual(bad[0]["status"], "error")

    def test_app_issue_gets_portable_key(self):
        mid = L.molds(self.c, "CUV")[0]["id"]
        iid = L.add_issue(self.c, mid, problem="앱에서 등록", today=TODAY)
        self.assertTrue(L.get_issue(self.c, iid)["src_key"].startswith("app-"))
        self.c.execute("UPDATE lm_issues SET src_key=NULL WHERE id=?", (iid,))
        self.c.commit()
        keys = [i[0] for x in L.snapshot(self.c) for i in x["issues"]]
        self.assertTrue(all(keys))


class PriorityAndMoveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def test_priority_order_and_reasons(self):
        mid, _ = L.upsert_mold(self.c, "CUV", "ASHA-9", "86511-BN000")
        a = L.add_issue(self.c, mid, problem="게이트 웰드", importance="하", occ_date="2026-11-01", today=TODAY)
        b = L.add_issue(self.c, mid, problem="보스 싱크", importance="상", occ_date="2026-11-01", today=TODAY)
        c = L.add_issue(self.c, mid, problem="취출 긁힘", importance="중", due="2026-11-02", occ_date="2026-10-20", today=TODAY)
        d = L.add_issue(self.c, mid, problem="리브 BURR", importance="중", status="대책적용", occ_date="2026-11-01", today=TODAY)
        L.add_issue(self.c, mid, problem="끝난 건", importance="상", status="종결", to_result="OK", today=TODAY)
        top = L.priority(self.c, "CUV", today=TODAY)
        self.assertEqual([r["id"] for r in top], [c, b, d, a])       # 지연 > 중요도 상 > 검증 T/O > 나머지, 종결 제외
        self.assertEqual(top[0]["why"][0], "수정 10일 지연")
        self.assertIn("검증 T/O 필요", top[2]["why"])

    def test_vendor_names_are_matched(self):
        for v, pn in (("SAFE DEMO", "86511-BN001"), ("TEKNIKAPLAST", "86511-BN002"), ("ASHA-1", "86511-BN003"), ("ASHA-12", "86511-BN004")):
            L.upsert_mold(self.c, "CUV", v, pn)
        got = [L.match_vendor(self.c, "CUV", v) for v in ("SAFEDEMO", "TEKNIKA", "ASHA1", "ASHA-2", "NEW")]
        self.assertEqual(got, ["SAFE DEMO", "TEKNIKAPLAST", "ASHA-1", "ASHA-2", "NEW"])

    def test_move_from_mailhub_keeps_numbers_and_photos(self):
        import sqlite3
        old = self.d / "mailhub.db"
        src = sqlite3.connect(old)
        src.executescript(L.SCHEMA.split("CREATE TABLE IF NOT EXISTS lm_photos")[0])
        src.execute("CREATE TABLE eo_images (id INTEGER PRIMARY KEY, eo_id INTEGER, kind TEXT, path TEXT, source TEXT, caption TEXT, "
                    "sha1 TEXT, sort INTEGER, grp TEXT, marks TEXT, marked_path TEXT, w INTEGER, h INTEGER, created_at TEXT)")
        src.execute("INSERT INTO lm_molds (id, car, vendor, part_no, part_name) VALUES (7, 'CUV', 'ASHA-9', '86511-BN000', 'COVER')")
        src.execute("INSERT INTO lm_issues (id, mold_id, car, vendor, part_no, problem, status, src_key) "
                    "VALUES (41, 7, 'CUV', 'ASHA-9', '86511-BN000', '측면 BURR', '대책수립', 'k1')")
        src.execute("INSERT INTO lm_log (issue_id, at, from_status, to_status, note) VALUES (41, '2026-11-01T09:00:00', '', '발생', '등록')")
        jpg = self.d / "old" / "01_before.jpg"
        jpg.parent.mkdir()
        jpg.write_bytes(png())
        src.execute("INSERT INTO eo_images (id, eo_id, kind, path, source, grp, marks, marked_path, w, h) "
                    "VALUES (3, 41, 'lm', ?, 'phone', 'before', '[]', '', 640, 480)", (str(jpg),))
        src.execute("INSERT INTO eo_images (id, eo_id, kind, path) VALUES (4, 41, 'eo', 'x.jpg')")   # E.O 그림은 옮기지 않음
        src.commit()
        src.close()
        res = L.from_mailhub(self.c, self.cfg, old)
        self.assertEqual((res["금형"], res["문제점"], res["이력"], res["사진"]), (1, 1, 1, 1))
        r = L.get_issue(self.c, 41)
        self.assertEqual((r["problem"], r["mold_id"]), ("측면 BURR", 7))
        p = L.photos(self.c, 41)[0]
        self.assertEqual((p["source"], p["grp"]), ("phone", "before"))
        self.assertTrue(Path(p["path"]).is_file() and Path(self.cfg["photo_dir"]) in Path(p["path"]).parents)
        self.assertRaises(ValueError, L.from_mailhub, self.c, self.cfg, old)    # 두 번은 안 옮김


class MasterListTest(unittest.TestCase):
    """금형 마스터리스트 (표지 시트 + 'P/No · P/NAME · Prod. Supplier' 머리글, 묶음 품번, 같은 품번 여러 금형 줄). 가상 품번."""
    HEAD = ["No", "Group name", "OUT-LINE", "P/No", "P/NAME", "L/RHD", "% rate", "IN / OUT sourcing", "Prod. Supplier",
            "RISK LEVEL", "Mold type", "Finishing", "Q-ty\nmold", "CV mold", "M/C Ton\n(MOLD MAKER)", "Mold maker",
            "Mold maker [SUB]", "MOLD NUMBER", "material MS SPEC", "Remark", "ASSET NO MOLD", "MOLD Delivery"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def _book(self) -> bytes:
        import openpyxl
        wb = openpyxl.Workbook()
        wb.active.title = "소싱 현황"                          # 그림만 있는 표지 시트 (표 없음)
        wb.active["A1"] = "요약"
        ws = wb.create_sheet("PLANT")
        ws.append(["-"] * 5)
        ws.append([" ▣ ZZ9e - MANUFACTURING ITEM"])
        ws.append(["-"] * 5)
        ws.append(self.HEAD)
        ws.append(["no", "Group name", "OUT-LINE", "P/No", "P/NAME"] + ["-"] * 17)   # 머리글 두 번째 줄
        R = lambda no, grp, pn, name, sup, typ, maker, sub, asset, ton="-": [
            no, grp, "-", pn, name, "L/RHD", 1, "IN", sup, "B", typ, "-", 1, "1/1", ton, maker, sub, "-", "MS213", "-", asset, 2]
        ws.append(R(1, "DR TRIM", "12301/2-AB000", "FRT TRIM ASSY", "ALPHA PLANT", "ASSY", "-", "-", "-"))
        ws.append(R(2, "DR TRIM", "12370/80-AB010", "PNL-FR TRIM\n[INJ]", "BETA\nSUB", "INJ", "MAKER-A", "SUB-A", "A1", 900))
        ws.append(R(3, "DR TRIM", "12370/80-AB010", "PNL-FR TRIM [IMG]", "GAMMA", "IMG", "MAKER-B", "SUB-B", "A2"))
        ws.append(R(4, "DR TRIM", "12370/80-AB010", "PNL-FR TRIM [IMG]", "GAMMA", "TRIM", "MAKER-C", "MAKER-C", "A3"))
        ws.append(R(5, "CONSOLE", "14650-AB000/10/20", "COVER-CONSOLE UPR", "ALPHA PLANT", "INJ", "MAKER-D", "SUB-D", "A4"))
        ws.append(R(6, "CONSOLE", "15500/10-AB000", "BRKT-CONSOLE", "ALPHA PLANT", "INJ", "MAKER-D", "SUB-D", "A5"))
        ws.append(["-"] * 22)
        old = wb.create_sheet("old")                            # 숨긴 예전 시트 (고르지 않음)
        old.append(["P/No", "P/NAME", "Prod. Supplier", "Mold type"])
        for i in range(30):
            old.append([f"99{i:03d}-ZZ000", "OLD", "OLD PLANT", "INJ"])
        old.sheet_state = "hidden"
        b = io.BytesIO()
        wb.save(b)
        return b.getvalue()

    def test_expand_part_nos(self):
        E = L.expand_part_nos
        self.assertEqual(E("12370/80-AB000"), ["12370-AB000", "12380-AB000"])
        self.assertEqual(E("12301/2-AB000"), ["12301-AB000", "12302-AB000"])
        self.assertEqual(E("123C3/4-AB000"), ["123C3-AB000", "123C4-AB000"])
        self.assertEqual(E("14650-AB000/10/20"), ["14650-AB000", "14650-AB010", "14650-AB020"])
        self.assertEqual(E("18610-AB000/100"), ["18610-AB000", "18610-AB100"])
        self.assertEqual(E("16811/2-AB000/300"), ["16811-AB000", "16812-AB000", "16811-AB300", "16812-AB300"])
        self.assertEqual(E("15732-AB100\n15742-AB200"), ["15732-AB100", "15742-AB200"])
        self.assertEqual(E("P12710/20-AB000"), ["P12710-AB000", "P12720-AB000", "12710-AB000", "12720-AB000"])
        self.assertEqual(E("86511BNGA0"), ["86511-BNGA0"])
        self.assertEqual(E("-"), [])

    def test_car_from(self):
        self.assertEqual(L.car_from([["-"], [" ▣ ZZ9e - MANUFACTURING ITEM"]], "x.xlsx"), "ZZ9e")
        self.assertEqual(L.car_from(None, "AB1t CUV_CAR_ASHA-2_REV.1.xlsx"), "AB1t CUV")
        self.assertEqual(L.car_from([], "ZZ9e 금형 마스터리스트.xlsx"), "ZZ9e")
        self.assertEqual(L.car_from([], "마스터.xlsx"), "")

    def test_master_import(self):
        # 문제점 리스트로 먼저 생긴 금형 (마스터에서는 15500/10-AB000 으로 묶여 있음)
        pre, _ = L.upsert_mold(self.c, "ZZ9e", "ALPHA PLANT", "15510-AB000", part_name="BRKT")
        self.c.commit()
        data = self._book()
        r = L.import_any(self.c, self.cfg, "", "master.xlsx", data)
        self.assertEqual((r["kind"], r["car"], r["sheet"]), ("금형 리스트", "ZZ9e", "PLANT"))
        self.assertEqual((r["rows"], r["merged"], r["new"], r["updated"], r["vendors"]), (6, 1, 4, 1, 3))
        ms = {(m["vendor"], m["part_no"]): m for m in L.molds(self.c, "ZZ9e")}
        self.assertNotIn(("OLD PLANT", "99000-ZZ000"), ms)                     # 숨긴 시트는 읽지 않음
        g = ms[("GAMMA", "12370-AB010")]
        self.assertEqual((g["mold_type"], g["asset_no"], g["mold_maker"], g["pn_label"]),
                         ("IMG / TRIM", "A2 / A3", "MAKER-B / MAKER-C", "12370/80-AB010"))
        self.assertEqual(g["part_nos"], "12370-AB010,12380-AB010")
        b = ms[("BETA SUB", "12370-AB010")]                                    # 줄바꿈 외주처 · 품명 정리
        self.assertEqual((b["part_name"], b["ton"], b["item"], b["maker_sub"], b["lrhd"]), ("PNL-FR TRIM [INJ]", "900", "DR TRIM", "SUB-A", "L/RHD"))
        self.assertEqual(ms[("ALPHA PLANT", "12301-AB000")]["mold_maker"], "")   # '-' 는 빈 값
        self.assertEqual(ms[("ALPHA PLANT", "15510-AB000")]["id"], pre)          # 먼저 있던 금형에 정보만 채움
        self.assertEqual(ms[("ALPHA PLANT", "15510-AB000")]["pn_label"], "15500/10-AB000")
        again = L.import_any(self.c, self.cfg, "ZZ9e", "master.xlsx", data)       # 다시 올리면 변경 없음
        self.assertEqual((again["new"], again["updated"], again["same"]), (0, 0, 5))
        # 문제점 리스트의 RH · 사양 품번은 마스터 금형으로 연결
        rows = [["외주처", "품번", "품명", "카테고리", "발생 문제점", "발생일정"],
                ["GAMMA", "12380-AB010", "PNL", "습합", "RH 측 BURR", "11/20"],
                ["ALPHA PLANT", "14650-AB020", "COVER", "SINK", "보스 싱크", "11/21"],
                ["ALPHA PLANT", "12301/2-AB000", "TRIM", "기타", "조립 단차", "11/22"]]
        st = L.import_issues(self.c, "ZZ9e", rows, today=TODAY)
        self.assertEqual(st["new"], 3)
        by = {r["problem"]: r["mold_id"] for r in L.issues(self.c, "ZZ9e")}
        self.assertEqual(by["RH 측 BURR"], g["id"])
        self.assertEqual(by["보스 싱크"], ms[("ALPHA PLANT", "14650-AB000")]["id"])
        self.assertEqual(by["조립 단차"], ms[("ALPHA PLANT", "12301-AB000")]["id"])
        self.assertEqual(len(L.molds(self.c, "ZZ9e")), 5)                    # 문제점으로 금형이 늘지 않음


class WorkOrderTest(unittest.TestCase):
    """금형 수정 의뢰 (W번호): 등록 · 날짜로 단계 맞추기 · 문제점 연동 · 항목 체크 · 일정 표시 · 엑셀."""
    def setUp(self):
        from localmold import wo as W
        self.W = W
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])
        L.import_issues(self.c, "CUV", V4_ROWS, today=TODAY)
        self.iss = {r["problem"]: r for r in L.issues(self.c, "CUV")}
        self.mid = self.iss["측면 BURR 재발"]["mold_id"]

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def test_flow_and_issue_sync(self):
        W, c = self.W, self.c
        rec = self.iss["측면 BURR 재발"]                     # 대책수립 (T/O NG)
        self.assertEqual(rec["status"], "대책수립")
        wid = W.add(c, self.mid, [{"issue_id": rec["id"]}, {"area": "게이트", "method": "게이트 0.5 확대"}], today=TODAY,
                    plan_end="11/10", shop="현지 공장", doc_no="MR-01")
        w = W.get(c, wid)
        self.assertEqual((w["status"], w["req_date"], w["priority"], w["title"]), ("접수", "2026-11-12", "중", "파팅 보강"))
        self.assertEqual([x["area"] for x in W.items(c, wid)], ["측면 BURR 재발", "게이트"])
        self.assertEqual(W.delay_of(w, TODAY), "수정 2일 지연")
        w, _ = W.update(c, wid, start_date="11/11", today=TODAY)                    # 착수일 → 수정중
        self.assertEqual(w["status"], "수정중")
        w, ch = W.update(c, wid, end_date="11/12", plan_end="11/12", today=TODAY)   # 완료일 → 수정완료 + 문제점 대책적용
        self.assertEqual((w["status"], ch), ("수정완료", [rec["id"]]))
        self.assertEqual(L.get_issue(c, rec["id"])["status"], "대책적용")
        self.assertEqual(W.soon_of(w, TODAY), "확인 T/O 일정 필요")
        w, _ = W.update(c, wid, to_date="11/14", today=TODAY)
        self.assertEqual((w["status"], W.soon_of(w, TODAY)), ("T/O확인", "T/O D-2"))
        w, ch = W.update(c, wid, to_result="NG", today=TODAY)                       # NG → 재수정, 문제점 대책수립
        self.assertEqual((w["status"], L.get_issue(c, rec["id"])["status"], L.get_issue(c, rec["id"])["to_result"]), ("수정중", "대책수립", "NG"))
        self.assertRaises(ValueError, W.update, c, wid, status="완료", today=TODAY)
        w, ch = W.update(c, wid, end_date="11/13", to_result="OK", today=TODAY)       # OK → 완료, 문제점 효과확인 + OK
        i = L.get_issue(c, rec["id"])
        self.assertEqual((w["status"], i["status"], i["to_result"]), ("완료", "효과확인", "OK"))
        logs = [(x["from_status"], x["to_status"]) for x in W.log(c, wid)]
        self.assertIn(("T/O확인", "수정중"), logs)
        self.assertIn("W" + str(wid), L.get_issue(c, rec["id"])["note"])

    def test_items_listing_export_and_api(self):
        W, c = self.W, self.c
        a = W.add(c, self.mid, [{"area": "A", "method": "a"}, {"area": "B", "method": "b"}], today=TODAY, plan_end="11/14", priority="하")
        b = W.add(c, self.mid, [{"issue_id": self.iss["측면 BURR 재발"]["id"]}], today=TODAY, plan_end="11/01", priority="상")
        W.add(c, self.mid, [{"area": "C"}], today=TODAY, status="완료")
        its = W.items(c, a)
        W.set_item(c, a, its[1]["id"], done=True, today=TODAY)
        W.replace_items(c, a, [{"id": its[1]["id"], "area": "B", "method": "b", "done": True}, {"area": "N", "method": "new"}])
        self.assertEqual([(x["area"], x["done"]) for x in W.items(c, a)], [("B", 1), ("N", 0)])
        rows = W.listing(c, "CUV", today=TODAY)
        self.assertEqual([r["id"] for r in rows], [b, a])                     # 지연 먼저, 완료는 빠짐
        self.assertEqual((rows[1]["done"], rows[1]["total"], rows[1]["soon"]), (1, 2, "완료 D-2"))
        self.assertEqual(len(W.listing(c, "CUV", status="all", today=TODAY)), 3)
        self.assertEqual([r["id"] for r in W.listing(c, status="late", today=TODAY)], [b])
        self.assertEqual(W.listing(c, q="new", today=TODAY)[0]["id"], a)       # 항목 내용으로도 검색
        cnt = W.counts(c, today=TODAY)
        self.assertEqual((cnt["open"], cnt["late"], cnt["stages"]["완료"]), (2, 1, 1))
        L.save_photo(c, self.cfg, self.iss["측면 BURR 재발"]["id"], png(), "before")
        p = W.export(c, self.cfg, "CUV", status="all", today=TODAY)
        import openpyxl
        wb = openpyxl.load_workbook(p)
        self.assertEqual(wb.sheetnames, ["요약", "금형 수정 진행", "수정 항목"])
        ws = wb["금형 수정 진행"]
        self.assertEqual((ws.cell(4, 1).value, ws.cell(5, 1).value, ws.cell(5, 18).value), ("W번호", f"W{b}", "수정 11일 지연"))
        self.assertEqual(len(ws._images), 1)
        self.assertEqual(wb["수정 항목"].max_row, 1 + 2 + 1 + 1)
        self.assertEqual(len(W.for_issue(c, self.iss["측면 BURR 재발"]["id"])), 1)
        self.assertEqual(len(W.for_mold(c, self.mid)), 3)
        W.delete(c, a)
        self.assertIsNone(W.get(c, a))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM lm_wo_items WHERE wo_id=?", (a,)).fetchone()[0], 0)


class WorkOrderFilesTest(unittest.TestCase):
    """금형 수정 첨부 (개선 대책서 · 수정 지시서 · 수정 사항 캡처) + 진행 점검표(요약)."""
    def setUp(self):
        from localmold import wo as W
        self.W = W
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg = mkcfg(self.d)
        self.c = L.connect(self.cfg["db_path"])
        mid, _ = L.upsert_mold(self.c, "CUV", "ASHA-9", "86511-BN000", part_name="COVER")
        self.c.commit()
        self.mid = mid

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def test_files(self):
        W, c = self.W, self.c
        wid = W.add(c, self.mid, [{"area": "게이트", "method": "확대"}], today=TODAY)
        cap = W.add_file(c, self.cfg, wid, "지시서", "image.png", png((250, 250, 250), (3000, 2000)))
        jpg = io.BytesIO()
        from PIL import Image
        Image.new("RGB", (800, 600), (90, 90, 90)).save(jpg, "JPEG")
        pho = W.add_file(c, self.cfg, wid, "수정사항", "가공 후.jpg", jpg.getvalue())
        doc = W.add_file(c, self.cfg, wid, "대책서", "BURR 개선 대책서.pptx", b"PK\x03\x04 fake pptx")
        self.assertIsNone(W.add_file(c, self.cfg, wid, "대책서", "다른 이름.pptx", b"PK\x03\x04 fake pptx"))   # 같은 파일
        f = W.get_file(c, cap)
        self.assertEqual((f["is_image"], f["w"], f["h"], Path(f["path"]).suffix), (1, 2400, 1600, ".png"))   # 캡처는 PNG, 2400 까지
        self.assertEqual(Path(W.get_file(c, pho)["path"]).suffix, ".jpg")
        d = W.get_file(c, doc)
        self.assertEqual((d["is_image"], d["name"], Path(d["path"]).read_bytes()), (0, "BURR 개선 대책서.pptx", b"PK\x03\x04 fake pptx"))
        self.assertEqual(W.file_counts(c, wid), {"대책서": 1, "지시서": 1, "수정사항": 1})
        r = W.row_dict(c, W.get(c, wid), TODAY)
        self.assertEqual((r["files"]["지시서"], r["thumb"]["id"]), (1, cap))        # 문제점 사진이 없으면 캡처가 썸네일
        W.set_file_marks(c, self.cfg, cap, [{"t": "ellipse", "a": {"x": .1, "y": .1}, "b": {"x": .3, "y": .3}, "c": "r"}], png((255, 0, 0)))
        self.assertTrue(Path(W.get_file(c, cap)["marked_path"]).is_file())
        self.assertRaises(ValueError, W.set_file_marks, c, self.cfg, doc, [], None)
        W.set_file_kind(c, pho, "지시서")
        self.assertEqual(W.file_counts(c, wid)["지시서"], 2)
        self.assertEqual([x["kind"] for x in W.files(c, wid)], ["대책서", "지시서", "지시서"])
        self.assertIn("첨부", " ".join(x["note"] for x in W.log(c, wid)))
        W.remove_file(c, doc)
        self.assertFalse(Path(d["path"]).exists())
        paths = [Path(x["path"]) for x in W.files(c, wid)]
        W.delete(c, wid)
        self.assertFalse(any(p.exists() for p in paths))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM lm_wo_files").fetchone()[0], 0)
        self.assertRaises(ValueError, W.add_file, c, self.cfg, 999, "지시서", "a.png", png())

    def test_summary(self):
        W, c = self.W, self.c
        a = W.add(c, self.mid, [{"area": "A"}], today=TODAY, plan_end="11/10", title="게이트 확대 및 러너 밸런스 조정을 위한 코어 가공과 사상 · 랩핑 후 습합 재확인, 냉각 채널 버블러 추가 검토")
        b = W.add(c, self.mid, [{"area": "B"}, {"area": "B2"}], today=TODAY, status="수정완료", end_date="11/11")
        old = W.add(c, self.mid, [{"area": "C"}], today=TODAY, status="완료", end_date="10/01")
        new = W.add(c, self.mid, [{"area": "D"}], today=TODAY, status="완료", end_date="11/05")
        W.add_file(c, self.cfg, a, "대책서", "x.pdf", b"%PDF-1.4")
        ids = [r["id"] for r in W.listing(c, status="summary", today=TODAY)]
        self.assertEqual(set(ids), {a, b, new})                                   # 2주 넘은 완료는 빠짐
        cnt = W.counts(c, today=TODAY)
        self.assertEqual((cnt["to_wait"], cnt["done_recent"], cnt["late"]), (1, 1, 1))
        rows = {r["id"]: r for r in W.listing(c, status="summary", today=TODAY)}
        line = W.summary_line(rows[a])
        self.assertTrue(line.endswith("…") and len(line) == 46)
        self.assertEqual(W.summary_line(rows[b]), "B 외 1")
        import openpyxl
        wb = openpyxl.load_workbook(W.export(c, self.cfg, "CUV", today=TODAY))
        self.assertEqual(wb.sheetnames[0], "요약")
        ws = wb["요약"]
        self.assertTrue(ws["A1"].value.startswith("금형 수정 진행 점검표"))
        self.assertIn("확인 T/O 대기 1", ws["A2"].value)
        self.assertEqual([ws.cell(5 + i, 2).value for i in range(3)], [f"W{a}", f"W{b}", f"W{new}"])
        self.assertEqual((ws.cell(5, 15).value, ws.cell(5, 12).value), ("대", "수정 2일 지연"))
        self.assertTrue(ws.sheet_properties.pageSetUpPr.fitToPage and ws.page_setup.fitToHeight == 1)
        self.assertEqual(wb["금형 수정 진행"].cell(4, 24).value, "첨부")


class ShortcutTest(unittest.TestCase):
    def test_shortcut_command(self):
        import os
        from localmold import shortcut
        args, env = shortcut.command(Path("C:/work/stock"), start_menu=True)
        self.assertEqual(args[0], "powershell")
        script = base64.b64decode(args[-1]).decode("utf-16-le")
        self.assertIn("CreateShortcut", script)
        self.assertIn("GetFolderPath('Desktop')", script)
        self.assertEqual((env["LM_NAME"], env["LM_START"]), ("현지 금형 육성 관리", "1"))
        self.assertTrue(env["LM_BAT"].replace("\\", "/").endswith("scripts/localmold.bat"))
        self.assertTrue(env["LM_ICO"].endswith("localmold.ico") and Path(env["LM_ICO"]).is_file())
        self.assertTrue((shortcut.ROOT / "scripts" / "localmold.bat").is_file())
        if os.name != "nt":
            self.assertRaises(SystemExit, shortcut.make)

    def test_installer_bat_is_safe_for_cmd(self):
        from localmold import shortcut
        raw = (shortcut.ROOT / "scripts" / "현지금형_앱_설치.bat").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))                  # BOM 있으면 첫 줄이 깨짐
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))                    # CRLF 만
        text = raw.decode("utf-8")
        cmd, ps = text[:text.rfind("#PS-START")], text[text.rfind("#PS-START"):]
        self.assertTrue(cmd.isascii() and "exit /b" in cmd and "chcp 65001" in cmd)
        self.assertIn("LastIndexOf('#PS-START')", cmd)
        self.assertIn("-m localmold shortcut", ps)
        self.assertNotIn("Read-Host", ps)                 # 한글 입력 상태에서 Y 가 'ㅛ' 로 들어가 실패 → 예/아니오 창으로
        self.assertIn("MessageBox", ps)
        self.assertIsNone(re.search(r"\$[A-Za-z_]\w*[가-힣]", ps))  # "$cur에는" 처럼 변수 이름에 한글이 붙으면 안 됨

    def test_launcher_bat_is_crlf(self):
        from localmold import shortcut
        raw = (shortcut.ROOT / "scripts" / "localmold.bat").read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertIn(b"localmold_check.txt", raw)


class LocalApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = mkcfg(Path(cls.tmp.name))
        c = L.connect(cls.cfg["db_path"])
        c.close()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), None)
        port = cls.srv.server_address[1]
        cls.srv.RequestHandlerClass = make_handler(Data(cls.cfg), port)
        cls.base = f"http://127.0.0.1:{port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def get(self, path):
        return json.load(urllib.request.urlopen(self.base + "/api/" + path))

    def post(self, path, body):
        req = urllib.request.Request(self.base + "/api/" + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))

    def test_flow(self):
        self.assertEqual(self.get("board")["cars"], [])
        csv_text = "\n".join(",".join(f'"{x}"' for x in r) for r in V4_ROWS)
        r = self.post("import", {"car": "CUV", "name": "list.csv", "data": base64.b64encode(csv_text.encode()).decode()})
        self.assertEqual((r["kind"], r["new"]), ("문제점 리스트", 5))
        d = self.get("board?car=CUV")
        self.assertEqual((d["car"], len(d["molds"]), len(d["issues"])), ("CUV", 3, 5))
        mid = next(m["id"] for m in d["molds"] if m["part_no"] == "86511-BN000")
        iid = self.post("issue/add", {"mold_id": mid, "problem": "취출 긁힘", "category": "취출", "importance": "상"})["id"]
        url = "data:image/png;base64," + base64.b64encode(png()).decode()
        ph = self.post(f"issue/{iid}/photo", {"grp": "before", "data": url,
                                                    "marks": [{"t": "rect", "a": {"x": .1, "y": .1}, "b": {"x": .3, "y": .3}, "c": "b"}],
                                                    "flat": url})["photo"]
        self.assertTrue(ph["marked"] and ph["marks"][0]["c"] == "b")
        img = urllib.request.urlopen(self.base + ph["url"]).read()
        self.assertTrue(img.startswith(b"\xff\xd8"))                    # JPEG 로 저장
        self.post(f"photo/{ph['id']}", {"marks": []})
        self.assertEqual(self.get(f"issue/{iid}")["photos"][0]["marks"], [])
        r = self.post(f"issue/{iid}", {"status": "대책적용", "note": "랩핑 완료"})
        self.assertEqual((r["issue"]["status"], r["issue"]["wait"]), ("대책적용", "검증 T/O 필요"))
        m = self.get(f"mold/{mid}")
        self.assertEqual(len(m["issues"]), 3)
        self.assertEqual(len(next(x for x in m["issues"] if x["id"] == iid)["photo_list"]), 1)
        out = self.post("export", {"car": "CUV", "vendor": "ASHA-9"})
        self.assertTrue(out["path"].endswith(".xlsx"))
        self.post(f"issue/{iid}/del", {})
        self.assertEqual(len(self.get(f"mold/{mid}")["issues"]), 2)
        s = self.get("summary")
        self.assertEqual((s["total"]["issues"], s["cars"][0]["car"]), (5, "CUV"))
        self.assertTrue(s["top"] and s["top"][0]["why"])
        self.assertEqual(self.get("top?car=CUV&limit=3")["issues"][0]["id"], s["top"][0]["id"])
        self.assertEqual(self.get("find?q=" + urllib.parse.quote("싱크"))["issues"][0]["problem"], "리브 싱크")
        self.assertIn("localmold", self.get("ping")["app"])
        # 금형 수정 의뢰 API
        wid = self.post("wo/add", {"mold_id": mid, "items": [{"area": "게이트", "method": "확대"}], "plan_end": "2030-01-01", "shop": "현지"})["id"]
        lst = self.get("wo")
        self.assertEqual((lst["wos"][0]["id"], lst["counts"]["open"]), (wid, 1))
        d = self.get(f"wo/{wid}")
        self.assertEqual((d["wo"]["shop"], len(d["items"]), d["mold"]["id"]), ("현지", 1, mid))
        it = self.post(f"wo/{wid}/item", {"id": d["items"][0]["id"], "done": True})
        self.assertEqual((it["done"], it["total"]), (1, 1))
        r = self.post(f"wo/{wid}", {"start_date": "2029-12-20", "note": "착수", "items": [{"id": d["items"][0]["id"], "area": "게이트", "method": "확대", "done": True}, {"area": "냉각", "method": "버블러"}]})
        self.assertEqual((r["wo"]["status"], r["wo"]["total"]), ("수정중", 2))
        self.assertEqual(self.get(f"mold/{mid}")["wos"][0]["id"], wid)
        self.assertTrue(self.post("wo/export", {"status": "all"})["path"].endswith(".xlsx"))
        self.assertEqual(self.get("summary")["wo"]["open"], 1)
        fu = self.post(f"wo/{wid}/file", {"kind": "대책서", "name": "개선 대책서.pdf", "data": base64.b64encode(b"%PDF-1.4 test").decode()})["file"]
        self.assertEqual((fu["is_image"], fu["kind"]), (False, "대책서"))
        got = urllib.request.urlopen(self.base + fu["dl"])
        self.assertEqual((got.headers["Content-Type"], got.read()), ("application/pdf", b"%PDF-1.4 test"))
        self.assertIn("attachment", got.headers["Content-Disposition"])
        cap = self.post(f"wo/{wid}/file", {"kind": "지시서", "name": "image.png", "data": url})["file"]
        self.assertTrue(cap["is_image"] and urllib.request.urlopen(self.base + cap["url"]).read().startswith(b"\x89PNG"))
        self.assertEqual([f["kind"] for f in self.get(f"wo/{wid}")["files"]], ["대책서", "지시서"])
        self.assertEqual(self.get("wo")["wos"][0]["files"], {"대책서": 1, "지시서": 1, "수정사항": 0})
        self.assertFalse(self.post(f"wo/file/{fu['id']}/open", {})["opened"])           # Windows 가 아니면 화면이 내려받기로
        self.post(f"wo/file/{fu['id']}/del", {})
        self.assertEqual(len(self.get(f"wo/{wid}")["files"]), 1)
        self.assertEqual(len(self.get("wo?status=summary")["wos"]), 1)
        ico = urllib.request.urlopen(self.base + "/favicon.ico")
        self.assertEqual((ico.headers["Content-Type"], ico.read(4)), ("image/x-icon", b"\x00\x00\x01\x00"))


if __name__ == "__main__":
    unittest.main()
