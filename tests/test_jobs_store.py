"""The job store: old job records and events leave through wb gc (never a pinned, ledger-linked or unfinished
family's), a listing reads its envelopes in a fixed number of queries and gives what envelope() gives, a dispatch
pass reads the database and sizes jobs outside the scheduler's lock, and two submits racing on one idempotency key
get one job."""

import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb_core import retention  # noqa: E402

DAY = 86400.0


def until(predicate, timeout=60.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def insert(db, job: str, state: str, settled: float | None, parent: str | None = None):
    db.execute("INSERT INTO job (id, command, module, params, state, machine, path_style, fresh, source, submitted, "
               "settled, parent, envelope) VALUES (?, 'selftest.echo', 'selftest', '{}', ?, 'container', 'posix', 0, "
               "'api', ?, ?, ?, '{}')", (job, state, (settled or time.time()) - 5, settled, parent))
    for seq in (1, 2, 3):
        db.execute("INSERT INTO job_event VALUES (?, ?, ?, 'log', ?)", (job, seq, settled or time.time(),
                                                                       '{"msg":"' + "x" * 50 + '"}'))


class Records(unittest.TestCase):
    def setUp(self):
        self.d = Daemon("[core.retention]\ndays = 30\nrecords = 180\n")
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench
        self.db = self.wb.db
        now = time.time()
        old, mid = now - 200 * DAY, now - 40 * DAY
        insert(self.db, "j_OLD", "settled", old)
        insert(self.db, "j_OLDCANCELLED", "cancelled", old + 1)
        insert(self.db, "j_MID", "settled", mid)
        insert(self.db, "j_NEW", "settled", now - DAY)
        insert(self.db, "j_PINNED", "settled", old)
        self.db.execute("INSERT INTO artifact (job, name, sha256, bytes, path, pinned) VALUES "
                        "('j_PINNED', 'a.txt', 'ab', 1, '/x', 1)")
        insert(self.db, "j_LEDGER", "settled", old)
        self.db.execute("INSERT INTO ledger_run (id, label, date, job) VALUES (1, 'r1', '2026-01-01', NULL)")
        self.db.execute("INSERT INTO ledger_run_job VALUES (1, 'j_LEDGER')")
        insert(self.db, "j_PARENT", "settled", old)       # a parent whose child still runs
        insert(self.db, "j_CHILD", "queued", None, parent="j_PARENT")
        insert(self.db, "j_RUNNINGPARENT", "running", None)
        insert(self.db, "j_OLDCHILD", "settled", old, parent="j_RUNNINGPARENT")

    def listed(self):
        return {i["cls"]: i for i in self.wb.gc_list()["items"] if i["cls"].startswith("jobs.")
                and i["path"].startswith("db:")}, self.wb.gc_list()["items"]

    def jobs(self):
        return {r["id"] for r in self.db.query("SELECT id FROM job")}

    def test_old_records_and_events_are_listed_by_day_and_roots_are_not(self):
        _, items = self.listed()
        records = [i for i in items if i["cls"] == "jobs.records"]
        events = [i for i in items if i["cls"] == "jobs.events"]
        self.assertEqual(len(records), 1, records)
        self.assertIn("2 job record(s)", records[0]["why"])  # j_OLD and j_OLDCANCELLED, nothing kept
        self.assertTrue(records[0]["path"].startswith("db:jobs.records/"))
        self.assertEqual(len(events), 1, events)              # j_MID's events; j_NEW is too young
        self.assertIn("of 1 job(s)", events[0]["why"])

    def test_removal_drops_exactly_the_listed_rows(self):
        answer = self.wb.gc_list()
        wanted = [i for i in answer["items"] if i["path"].startswith("db:")]
        done = self.wb.gc_remove(wanted)
        self.assertEqual(done["refused"], [])
        self.assertEqual(self.jobs(), {"j_MID", "j_NEW", "j_PINNED", "j_LEDGER", "j_PARENT", "j_CHILD",
                                       "j_RUNNINGPARENT", "j_OLDCHILD"})
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM job_event WHERE job = 'j_MID'")["n"], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM job_event WHERE job = 'j_NEW'")["n"], 3)
        self.assertEqual(self.wb.envelope("j_MID")["state"], "settled")  # the record and envelope stay
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM artifact WHERE job = 'j_PINNED'")["n"], 1)
        self.assertEqual([i for i in self.wb.gc_list()["items"] if i["path"].startswith("db:")], [])

    def test_a_day_that_changed_is_refused_and_nothing_is_removed(self):
        wanted = [i for i in self.wb.gc_list()["items"] if i["cls"] == "jobs.records"]
        insert(self.db, "j_LATE", "settled", time.time() - 200 * DAY + 2)  # the same day, one more job
        done = self.wb.gc_remove(wanted)
        self.assertEqual(done["removed"], [])
        self.assertIn("j_OLD", self.jobs())

    def test_a_database_item_is_refused_without_a_remover(self):
        items = [retention.item_from(i) for i in self.wb.gc_list()["items"]]
        self.assertTrue(retention.remove_listed(items, items)["refused"])

    def test_records_are_never_kept_shorter_than_the_events(self):
        now = time.time()
        short = retention.daemon_items(self.wb.state, self.db, 30, now, records_days=10)
        held = retention.daemon_items(self.wb.state, self.db, 30, now, records_days=30)
        self.assertEqual([i.key() for i in short], [i.key() for i in held])
        self.assertEqual(len([i for i in held if i.cls == "jobs.records"]), 2)  # the old day and j_MID's
        self.assertEqual([i for i in held if i.cls == "jobs.events"], [])       # their records go whole


class Spending(unittest.TestCase):
    """The owner's rule: a spending job's quotes and approvals are kept forever; other records go as designed."""

    def setUp(self):
        self.d = Daemon("[core.retention]\ndays = 30\nrecords = 180\n")
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench
        self.db = self.wb.db
        old = time.time() - 200 * DAY
        insert(self.db, "j_SPENT", "settled", old)
        insert(self.db, "j_PLAIN", "settled", old)
        self.db.execute("INSERT INTO quote (id, job, created, expires, data, status) VALUES "
                        "('q1', 'j_SPENT', ?, ?, '{}', 'approved')", (old - 9, old + 9))
        self.db.execute("INSERT INTO approval (job, quote, via, ts) VALUES ('j_SPENT', 'q1', 'app', ?)", (old - 8,))

    def count(self, table, job):
        return self.db.one(f"SELECT COUNT(*) AS n FROM {table} WHERE job = ?", (job,))["n"]

    def test_a_spending_job_keeps_its_quote_and_approval_and_a_plain_one_is_pruned(self):
        items = [i for i in self.wb.gc_list()["items"] if i["path"].startswith("db:")]
        done = self.wb.gc_remove(items)
        self.assertEqual(done["refused"], [])
        self.assertEqual(self.count("quote", "j_SPENT"), 1)
        self.assertEqual(self.count("approval", "j_SPENT"), 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM job WHERE id = 'j_SPENT'")["n"], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM job WHERE id = 'j_PLAIN'")["n"], 0)
        self.assertEqual(self.count("job_event", "j_SPENT"), 0)  # its events still go, after days

    def test_a_spending_job_is_not_in_a_records_item(self):
        records = [i for i in self.wb.gc_list()["items"] if i["cls"] == "jobs.records"]
        self.assertEqual(len(records), 1)
        self.assertIn("1 job record(s)", records[0]["why"])


class RemovalRaces(unittest.TestCase):
    def setUp(self):
        self.d = Daemon("[core.retention]\ndays = 30\nrecords = 180\n")
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench
        self.db = self.wb.db
        self.old = time.time() - 200 * DAY
        insert(self.db, "j_A", "settled", self.old)
        insert(self.db, "j_B", "settled", self.old + 1)

    def window(self, action):
        """Runs ``action`` just before the removal's transaction begins: what a commit between the read and the
        BEGIN would be, were anything read outside it."""
        transaction = self.db.transaction

        def late():
            self.db.transaction = transaction
            action()
            return transaction()
        self.db.transaction = late

    def removal(self):
        items = [retention.item_from(i) for i in self.wb.gc_list()["items"] if i["cls"] == "jobs.records"]
        retention.remove_records(self.db, items, 30, 180, time.time())
        return {r["id"] for r in self.db.query("SELECT id FROM job")}

    def test_a_pin_made_after_the_list_stops_that_jobs_removal(self):
        self.window(lambda: self.db.execute(
            "INSERT INTO artifact (job, name, sha256, bytes, path, pinned) VALUES ('j_A', 'a.txt', 'ab', 1, '/x', 1)"))
        self.assertEqual(self.removal(), {"j_A"})

    def test_a_ledger_link_made_after_the_list_stops_that_jobs_removal(self):
        def link():
            self.db.execute("INSERT INTO ledger_run (id, label, date, job) VALUES (1, 'r1', '2026-01-01', NULL)")
            self.db.execute("INSERT INTO ledger_run_job VALUES (1, 'j_B')")
        self.window(link)
        self.assertEqual(self.removal(), {"j_B"})

    def test_removal_with_many_days_reads_the_jobs_once(self):
        # 400 days of 10 jobs each: with the kept set and the old jobs read per day this took minutes at 60k jobs.
        now = time.time()
        with self.db.transaction() as connection:
            for n in range(4000):
                settled = now - (200 + n // 10) * DAY
                connection.execute("INSERT INTO job (id, command, module, params, state, machine, path_style, fresh, "
                                   "source, submitted, settled, envelope) VALUES (?, 'selftest.echo', 'selftest', "
                                   "'{}', 'settled', 'container', 'posix', 0, 'api', ?, ?, '{}')",
                                   (f"j_M{n:05d}", settled - 5, settled))
        items = [retention.item_from(i) for i in self.wb.gc_list()["items"] if i["cls"] == "jobs.records"]
        self.assertGreater(len(items), 300)
        reads = []
        original = retention._kept_jobs
        retention._kept_jobs = lambda db: reads.append(1) or original(db)
        try:
            started = time.time()
            retention.remove_records(self.db, items, 30, 180, now)
            took = time.time() - started
        finally:
            retention._kept_jobs = original
        self.assertEqual(len(reads), 1)
        self.assertLess(took, 20.0)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM job")["n"], 0)


class Orphans(unittest.TestCase):
    def setUp(self):
        self.d = Daemon("[core.retention]\ndays = 30\nrecords = 180\n")
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench

    def folder(self, name, age_days):
        path = self.wb.state / "jobs" / name
        path.mkdir(parents=True)
        (path / "out.txt").write_text("x")
        stamp = time.time() - age_days * DAY
        os.utime(path / "out.txt", (stamp, stamp))
        os.utime(path, (stamp, stamp))
        return path

    def test_an_old_folder_no_record_names_is_listed_and_removed_and_a_young_one_is_not(self):
        old, young = self.folder("j_GONE", 90), self.folder("j_JUSTNOW", 0)
        listed = [i for i in self.wb.gc_list()["items"] if i["cls"] == "jobs.scratch"]
        self.assertEqual([i["path"] for i in listed], [str(old)])
        self.assertEqual(self.wb.gc_remove(listed)["refused"], [])
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())


class Listing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.c = cls.d.client
        cls.jobs = [cls.c.submit("selftest.echo", {"text": f"n{n}"}) for n in range(12)]
        for job in cls.jobs:
            job.result(timeout=60)
        from wb.client import ApprovalRequired
        spend = cls.c.submit("selftest.spend", {})
        try:
            spend.result(timeout=60)
        except ApprovalRequired as asked:
            spend.approve(asked.quote["id"])
        spend.result(timeout=60)

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_a_listing_is_what_envelope_gives_for_each_job(self):
        wb = self.d.workbench
        listed = wb.list_jobs(limit=100)
        self.assertGreaterEqual(len(listed), 13)
        for item in listed:
            self.assertEqual(item, wb.envelope(item["job"]))
        self.assertTrue(any(i["approval"] and i["approval"]["approved"] for i in listed))

    def test_a_listing_takes_a_fixed_number_of_queries(self):
        wb = self.d.workbench
        calls = []
        query, one = wb.db.query, wb.db.one
        wb.db.query = lambda sql, params=(): calls.append(sql) or query(sql, params)
        wb.db.one = lambda sql, params=(): calls.append(sql) or one(sql, params)
        try:
            calls.clear()
            wb.list_jobs(limit=3)
            few = len(calls)
            calls.clear()
            wb.list_jobs(limit=100)
            many = len(calls)
        finally:
            wb.db.query, wb.db.one = query, one
        self.assertEqual(few, many)
        self.assertLessEqual(many, 4)

    def test_the_indexes_are_there(self):
        names = {r["name"] for r in self.d.workbench.db.query("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertLessEqual({"job_state", "job_parent", "job_submitted", "job_settled", "quote_job", "cache_job"},
                             names)


class Plans(unittest.TestCase):
    def test_the_dispatcher_query_uses_an_index(self):
        d = Daemon()
        self.addCleanup(d.stop)
        plan = " ".join(r["detail"] for r in d.workbench.db.query(
            "EXPLAIN QUERY PLAN SELECT id, command, machine, params, submitted, locks FROM job "
            "WHERE state = 'queued'"))
        self.assertIn("USING INDEX job_state", plan.replace("COVERING ", ""))


class Idempotency(unittest.TestCase):
    def setUp(self):
        self.d = Daemon()
        self.addCleanup(self.d.stop)
        self.wb = self.d.workbench

    def test_a_submit_that_loses_the_race_answers_with_the_winners_job(self):
        first = self.wb.submit("selftest.echo", {"text": "a"}, idempotency_key="k1")
        one = self.wb.db.one
        # As if the other submit inserted between this one's check and its insert.
        self.wb.db.one = lambda sql, params=(): None if "idempotency_key" in sql and not hasattr(self, "_seen") \
            and not setattr(self, "_seen", True) else one(sql, params)
        try:
            second = self.wb.submit("selftest.echo", {"text": "a"}, idempotency_key="k1")
        finally:
            self.wb.db.one = one
        self.assertEqual(second["job"], first["job"])
        self.assertEqual(self.wb.db.one("SELECT COUNT(*) AS n FROM job WHERE idempotency_key = 'k1'")["n"], 1)

    def test_concurrent_submits_with_one_key_make_one_job(self):
        answers, barrier = [], threading.Barrier(8)

        def submit():
            barrier.wait()
            answers.append(self.wb.submit("selftest.echo", {"text": "b"}, idempotency_key="k2")["job"])
        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(answers), 8)
        self.assertEqual(len(set(answers)), 1)
        self.assertEqual(self.wb.db.one("SELECT COUNT(*) AS n FROM job WHERE idempotency_key = 'k2'")["n"], 1)


class DispatchOutsideTheLock(unittest.TestCase):
    def setUp(self):
        self.d = Daemon()  # not started: the test drives the dispatch passes itself
        self.wb = self.d.workbench
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for item in list(self.wb.running.values()):
            if item.thread:
                item.thread.join(30)
        self.d.stop()

    def test_a_pass_reads_the_queue_and_sizes_jobs_without_the_lock(self):
        wb = self.wb
        entry = wb.registry["selftest.echo"]
        entry.command.resources["mem_from"] = "wb_selftest.none:none"
        self.addCleanup(entry.command.resources.pop, "mem_from")
        sized_under_lock, reads_under_lock = [], []
        wb._size = lambda job, entry, params: (sized_under_lock.append(wb.cond._is_owned()),
                                               wb.sized.__setitem__(job, 0.25))[-1] or 0.25
        parent = wb.submit("selftest.echo", {"text": "parent"})["job"]
        jobs = [wb.submit("selftest.echo", {"text": f"q{n}"}, parent=parent)["job"] for n in range(3)]
        wb.db.execute("UPDATE job SET state = 'settled', settled = ? WHERE id = ?", (time.time(), parent))
        wb.sized.clear()  # as after a restart: the dispatcher sizes them again
        sized_under_lock.clear()
        query, one = wb.db.query, wb.db.one

        def watched(real):
            def call(sql, params=()):
                if wb.cond._is_owned():
                    reads_under_lock.append(sql)
                return real(sql, params)
            return call
        wb.db.query, wb.db.one = watched(query), watched(one)
        try:
            snapshot = wb._snapshot()
            with wb.cond:
                wb._dispatch_once(snapshot)
        finally:
            wb.db.query, wb.db.one = query, one
        self.assertEqual(sized_under_lock, [False, False, False])
        self.assertEqual(snapshot["lineage"][jobs[0]], [parent])
        # Under the lock only the check that a job about to start is still queued, and event numbering.
        self.assertTrue(all(sql == "SELECT state FROM job WHERE id = ?" or "job_event" in sql
                            for sql in reads_under_lock), reads_under_lock)
        self.assertLessEqual(set(jobs), set(wb.running))

    def test_a_job_cancelled_after_the_snapshot_does_not_start(self):
        wb = self.wb
        job = wb.submit("selftest.echo", {"text": "late"})["job"]
        snapshot = wb._snapshot()
        wb.cancel(job)
        with wb.cond:
            wb._dispatch_once(snapshot)
        self.assertNotIn(job, wb.running)
        self.assertEqual(wb.envelope(job)["state"], "cancelled")

    def test_wait_reasons_come_from_the_snapshot_as_before(self):
        from wb_core.service import Running
        wb = self.wb
        wb.running["j_HOLDER"] = Running("j_HOLDER", "container", 1.0, 0.5, set(), False, {"set"})
        try:
            job = wb.submit("selftest.echo", {"text": "locked"}, locks=["set"])["job"]
            with wb.cond:
                wb._dispatch_once(wb._snapshot())
            self.assertEqual(wb.envelope(job)["waiting"]["reason"],
                             "lock set held by j_HOLDER (it takes set, all or none; asked at submit: set)")
            self.assertNotIn(job, wb.running)
        finally:
            wb.running.pop("j_HOLDER", None)


if __name__ == "__main__":
    unittest.main()
