"""收带公报的领域规则、抑制策略、幂等与并发契约。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.codec import encode
from service.domain import intake, workflow
from service.errors import ServiceError


class IntakeCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "intake.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        # 每个测试方法独立批次，避免同库内的用例互相串数据；标识须符合 48 字符限制。
        self.batch = "batch-" + self.id().rsplit(".", 1)[-1][:40]

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)

    def by_station(self, result):
        return {entry["station"]: entry for entry in result["stations"]}

    def register(self, station, language, tapes, issue=1, batch=None):
        body = [{"station": station, "language": language, "tape": tape} for tape in tapes]
        return self.call("register-tape-intake",
                         {"batch": batch or self.batch, "issue": issue, "tapes": body})[0]

    def publish(self, stations, issue=1, batch=None, request_id=None):
        return self.call("publish-intake-gazette",
                         {"batch": batch or self.batch, "issue": issue,
                          "stations": list(stations)}, request_id)[0]


class SuppressionRuleTests(unittest.TestCase):
    def test_language_below_three_is_suppressed(self):
        published, hidden, total_hidden = intake.suppress({"zh": 2, "es": 8})
        self.assertEqual(published, {"es": 8})
        self.assertEqual(hidden, ["zh"])
        self.assertTrue(total_hidden)

    def test_two_suppressed_languages_keep_total_publishable(self):
        # 两个被抑制单元：任一语种仍有至少两种可能盘数，总数可刊。
        published, hidden, total_hidden = intake.suppress({"zh": 2, "es": 1, "en": 9})
        self.assertEqual(published, {"en": 9})
        self.assertEqual(hidden, ["es", "zh"])
        self.assertFalse(total_hidden)

    def test_threshold_is_inclusive(self):
        published, hidden, total_hidden = intake.suppress({"zh": 3, "es": 4})
        self.assertEqual(published, {"es": 4, "zh": 3})
        self.assertEqual(hidden, [])
        self.assertFalse(total_hidden)

    def test_zero_count_language_is_also_a_small_cell(self):
        published, hidden, total_hidden = intake.suppress({"zh": 0, "es": 0})
        self.assertEqual(published, {})
        self.assertEqual(hidden, ["es", "zh"])
        self.assertFalse(total_hidden)


class IntakeWorkflowTests(IntakeCase):
    def seed_issue_one(self):
        # shore-fm：zh 5 盘、es 2 盘（单小单元，总数须抑制）
        self.register("shore-fm", "zh", [f"zh-{n}" for n in range(5)])
        self.register("shore-fm", "es", [f"es-{n}" for n in range(2)])
        # pier-am：en 4 盘、fr 1 盘、ko 2 盘（两个小单元，总数可刊）
        self.register("pier-am", "en", [f"en-{n}" for n in range(4)])
        self.register("pier-am", "fr", ["fr-0"])
        self.register("pier-am", "ko", ["ko-0", "ko-1"])
        # hill-fm：全部达标，无抑制
        self.register("hill-fm", "zh", [f"h-zh-{n}" for n in range(6)])
        self.register("hill-fm", "es", [f"h-es-{n}" for n in range(3)])

    def test_internal_readback_keeps_actual_counts(self):
        self.seed_issue_one()
        result = self.call("read-tape-intake-totals", {
            "batch": self.batch, "issue": 1,
            "stations": ["shore-fm", "pier-am", "hill-fm"]})[0]
        self.assertTrue(result["internal"])
        stations = self.by_station(result)
        shore, pier, hill = stations["shore-fm"], stations["pier-am"], stations["hill-fm"]
        self.assertEqual(shore["total"], 7)
        self.assertEqual(shore["language_counts"], {"es": 2, "zh": 5})
        self.assertEqual(pier["total"], 7)
        self.assertEqual(pier["language_counts"], {"en": 4, "fr": 1, "ko": 2})
        self.assertEqual(hill["total"], 9)
        self.assertEqual(hill["language_counts"], {"es": 3, "zh": 6})

    def test_gazette_suppresses_single_small_language_and_its_total(self):
        self.seed_issue_one()
        result = self.publish(["shore-fm"])
        entry, = result["stations"]
        self.assertEqual(result["created"], 1)
        self.assertIsNone(entry["total"])
        self.assertTrue(entry["total_suppressed"])
        self.assertEqual(entry["language_counts"], {"zh": 5})
        self.assertEqual(entry["suppressed_languages"], ["es"])

    def test_gazette_keeps_total_when_two_languages_are_suppressed(self):
        self.seed_issue_one()
        entry, = self.publish(["pier-am"])["stations"]
        self.assertEqual(entry["total"], 7)
        self.assertFalse(entry["total_suppressed"])
        self.assertEqual(entry["language_counts"], {"en": 4})
        self.assertEqual(entry["suppressed_languages"], ["fr", "ko"])

    def test_gazette_without_small_cells_publishes_everything(self):
        self.seed_issue_one()
        entry, = self.publish(["hill-fm"])["stations"]
        self.assertEqual(entry["total"], 9)
        self.assertEqual(entry["language_counts"], {"es": 3, "zh": 6})
        self.assertEqual(entry["suppressed_languages"], [])

    def test_batch_request_returns_independent_entries_per_station(self):
        self.seed_issue_one()
        result = self.publish(["shore-fm", "pier-am", "hill-fm"])
        self.assertEqual([entry["station"] for entry in result["stations"]],
                         ["hill-fm", "pier-am", "shore-fm"])
        self.assertEqual(result["created"], 3)
        self.assertEqual(result["replayed"], 0)

    def test_duplicate_tape_registration_counts_once(self):
        first = self.register("shore-fm", "zh", ["a", "b"])
        self.assertEqual((first["accepted"], first["duplicates"]), (2, 0))
        again = self.register("shore-fm", "zh", ["b", "c"])
        self.assertEqual((again["accepted"], again["duplicates"]), (1, 1))
        self.assertEqual(again["registered"], 2)
        totals = self.call("read-tape-intake-totals", {
            "batch": self.batch, "issue": 1, "stations": ["shore-fm"]})[0]
        self.assertEqual(totals["stations"][0]["total"], 3)

    def test_register_retry_with_same_request_id_replays_receipt(self):
        payload = {"batch": self.batch, "issue": 1,
                   "tapes": [{"station": "shore-fm", "language": "zh", "tape": "a"},
                             {"station": "shore-fm", "language": "zh", "tape": "b"}]}
        first, replayed = self.call("register-tape-intake", payload, "intake-key-1")
        self.assertFalse(replayed)
        second, replayed = self.call("register-tape-intake", payload, "intake-key-1")
        self.assertTrue(replayed)
        self.assertEqual(second, first)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tape_intakes").fetchone()[0], 2)
        # 同一申请号搭配不同载荷按请求冲突拒绝。
        with self.assertRaises(ServiceError) as caught:
            self.call("register-tape-intake", payload | {"issue": 2}, "intake-key-1")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "request_conflict"))

    def test_repeated_gazette_request_does_not_open_a_second_order(self):
        self.seed_issue_one()
        payload = {"batch": self.batch, "issue": 1, "stations": ["shore-fm"]}
        first = self.call("publish-intake-gazette", payload)[0]
        self.assertEqual((first["created"], first["replayed"]), (1, 0))
        second = self.call("publish-intake-gazette", payload)[0]
        # 无 Idempotency-Key 时动作仍会重跑，但领域层复用已开单的公报。
        self.assertEqual((second["created"], second["replayed"]), (0, 1))
        self.assertEqual(second["stations"], first["stations"])
        with self.app.storage.connection() as db:
            orders = db.execute("SELECT count(*) FROM intake_gazettes").fetchone()[0]
        self.assertEqual(orders, 1)
        # 带同一 Idempotency-Key 重试时，应用层直接回放回执，动作不再执行。
        keyed = {"batch": self.batch, "issue": 1, "stations": ["pier-am"]}
        self.call("publish-intake-gazette", keyed, "retry-key")
        _, replayed = self.call("publish-intake-gazette", keyed, "retry-key")
        self.assertTrue(replayed)

    def test_idempotency_key_retry_applies_gazette_once(self):
        self.seed_issue_one()
        payload = {"batch": self.batch, "issue": 1, "stations": ["shore-fm", "pier-am"]}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: self.call("publish-intake-gazette", payload, "gazette-run-1"), range(8)))
        self.assertEqual(sum(not replayed for _, replayed in results), 1)
        self.assertEqual({body["created"] for body, _ in results}, {2})
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM intake_gazettes").fetchone()[0], 2)

    def test_overlapping_station_selections_share_the_same_order(self):
        self.seed_issue_one()
        first = self.publish(["shore-fm"])
        self.assertEqual((first["created"], first["replayed"]), (1, 0))
        # 另一位编辑圈了更大的台站集：已开单的台站复用，新台站才开单。
        second = self.publish(["shore-fm", "pier-am"])
        self.assertEqual((second["created"], second["replayed"]), (1, 1))
        self.assertEqual(
            next(entry for entry in second["stations"] if entry["station"] == "shore-fm"),
            first["stations"][0])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM intake_gazettes WHERE station='shore-fm'").fetchone()[0], 1)

    def test_same_idempotency_key_with_different_payload_conflicts(self):
        self.seed_issue_one()
        self.call("publish-intake-gazette",
                  {"batch": self.batch, "issue": 1, "stations": ["shore-fm"]}, "edit-1")
        with self.assertRaises(ServiceError) as caught:
            self.call("publish-intake-gazette",
                      {"batch": self.batch, "issue": 1, "stations": ["pier-am"]}, "edit-1")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "request_conflict"))

    def test_published_gazette_is_stable_when_more_tapes_arrive(self):
        self.register("shore-fm", "es", ["es-0", "es-1"])
        first = self.publish(["shore-fm"])["stations"][0]
        self.assertTrue(first["total_suppressed"])
        # 后续补登记让 es 达到 3 盘；已刊出公报不被改写。
        self.register("shore-fm", "es", ["es-2"])
        reread = self.call("read-intake-gazette", {
            "batch": self.batch, "issue": 1, "stations": ["shore-fm"]})[0]
        self.assertEqual(reread["stations"][0], first)
        actual = self.call("read-tape-intake-totals", {
            "batch": self.batch, "issue": 1, "stations": ["shore-fm"]})[0]
        self.assertEqual(actual["stations"][0]["language_counts"], {"es": 3})

    def test_read_gazette_requires_publication(self):
        self.seed_issue_one()
        with self.assertRaises(ServiceError) as caught:
            self.call("read-intake-gazette",
                      {"batch": self.batch, "issue": 1, "stations": ["shore-fm"]})
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "gazette_unknown"))

    def test_batch_issues_must_advance_in_order(self):
        self.register("shore-fm", "zh", ["a"], issue=1)
        with self.assertRaises(ServiceError) as caught:
            self.register("shore-fm", "zh", ["b"], issue=3)
        self.assertEqual(caught.exception.status, 422)
        self.register("shore-fm", "zh", ["b"], issue=2)
        self.register("shore-fm", "zh", ["c"], issue=3)
        totals = self.call("read-tape-intake-totals", {
            "batch": self.batch, "issue": 3, "stations": ["shore-fm"]})[0]
        self.assertEqual(totals["stations"][0]["total"], 1)

    def test_cross_issue_comparison_keeps_actual_and_published_side_by_side(self):
        # 第一期：es 仅 2 盘，单小单元，总数抑制。
        self.register("shore-fm", "zh", [f"zh-{n}" for n in range(5)], issue=1)
        self.register("shore-fm", "es", ["es-0", "es-1"], issue=1)
        self.publish(["shore-fm"], issue=1)
        # 第二期：es 收够 3 盘、zh 4 盘，全部达标可刊。
        self.register("shore-fm", "zh", [f"zh2-{n}" for n in range(4)], issue=2)
        self.register("shore-fm", "es", ["es2-0", "es2-1", "es2-2"], issue=2)
        self.publish(["shore-fm"], issue=2)
        report = self.call("compare-intake-batch-issues",
                           {"batch": self.batch, "stations": ["shore-fm"]})[0]
        self.assertTrue(report["internal"])
        self.assertEqual([period["issue"] for period in report["periods"]], [1, 2])
        first, second = (period["stations"][0] for period in report["periods"])
        self.assertEqual(first["actual_language_counts"], {"es": 2, "zh": 5})
        self.assertEqual(first["actual_total"], 7)
        self.assertIsNone(first["published"]["total"])
        self.assertEqual(first["would_suppress_languages"], ["es"])
        self.assertEqual(second["actual_language_counts"], {"es": 3, "zh": 4})
        self.assertEqual(second["published"]["total"], 7)
        self.assertEqual(second["published"]["language_counts"], {"es": 3, "zh": 4})

    def test_comparison_unknown_batch_is_rejected(self):
        with self.assertRaises(ServiceError) as caught:
            self.call("compare-intake-batch-issues", {"batch": "missing-batch"})
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "batch_unknown"))

    def test_invalid_inputs_are_rejected(self):
        cases = [
            ("register-tape-intake", {"batch": self.batch, "issue": 1, "tapes": []}),
            ("register-tape-intake", {"batch": self.batch, "issue": 1,
                                      "tapes": [{"station": "shore-fm", "language": "zh"}]}),
            ("publish-intake-gazette", {"batch": self.batch, "issue": 1, "stations": []}),
            ("publish-intake-gazette", {"batch": self.batch, "issue": 1,
                                        "stations": ["shore-fm", "shore-fm"]}),
            ("read-tape-intake-totals", {"batch": self.batch, "issue": 0, "stations": ["shore-fm"]}),
        ]
        for action, payload in cases:
            with self.subTest(action=action):
                with self.assertRaises(ServiceError) as caught:
                    self.call(action, payload)
                self.assertEqual(caught.exception.status, 422)

    def test_four_editors_publishing_concurrently_leave_consistent_orders(self):
        self.seed_issue_one()
        stations = ["shore-fm", "pier-am", "hill-fm"]
        payload = {"batch": self.batch, "issue": 1, "stations": stations}

        def publish(editor):
            # 各编辑带自己的出刊申请号；去重由领域层的 (批次,期,台站) 订单保证。
            return self.call("publish-intake-gazette", payload, f"editor-{editor}")[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(publish, range(4)))
        self.assertEqual(sum(body["created"] for body in results), 3)
        self.assertEqual(sum(body["replayed"] for body in results), 9)
        # 四位编辑拿到的每站公报内容完全一致。
        self.assertEqual({encode(body["stations"]) for body in results},
                         {encode(results[0]["stations"])})
        with self.app.storage.connection() as db:
            rows = db.execute(
                "SELECT station, count(*) FROM intake_gazettes GROUP BY station ORDER BY station").fetchall()
        self.assertEqual([tuple(row) for row in rows],
                         [("hill-fm", 1), ("pier-am", 1), ("shore-fm", 1)])

    def test_four_editors_sharing_one_request_key_collapse_to_a_single_receipt(self):
        self.seed_issue_one()
        stations = ["shore-fm", "pier-am", "hill-fm"]
        payload = {"batch": self.batch, "issue": 1, "stations": stations}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: self.call("publish-intake-gazette", payload, "shared-gazette-key"), range(4)))
        self.assertEqual(sum(not replayed for _, replayed in results), 1)
        self.assertEqual({body["created"] for body, _ in results}, {3})


class IntakePerformanceTests(IntakeCase):
    def test_readback_p95_under_150ms_with_four_concurrent_editors(self):
        stations = [f"station-{n:02d}" for n in range(12)]
        languages = ["zh", "es", "en", "fr"]
        for station in stations:
            for language in languages:
                self.register(station, language,
                              [f"{station}-{language}-{n}" for n in range(4)])
        payload = {"batch": self.batch, "issue": 1, "stations": stations}

        def readback(_):
            start = time.perf_counter()
            result = self.call("read-tape-intake-totals", payload)[0]
            return time.perf_counter() - start, result

        with ThreadPoolExecutor(max_workers=4) as pool:
            measured = list(pool.map(readback, range(40)))
        durations = sorted(duration for duration, _ in measured)
        p95 = durations[int(0.95 * len(durations)) - 1]
        self.assertEqual(len({sum(s["total"] for s in result["stations"])
                              for _, result in measured}), 1)
        self.assertLess(p95, 0.150, f"readback p95 was {p95 * 1000:.1f} ms")
