"""One booking is launched once, however often Celery delivers it."""

from datetime import date, datetime, timedelta
import json
import os
import time
from unittest.mock import patch

from click.testing import CliRunner
import requests

from test_public import AppTestCase
from deployer import tasks
from deployer.clients import digital_ocean
from deployer.commands import redeploy_tournament
from deployer.extensions import db
from deployer.models import App

STEPS = [
    "Creating database",
    "Creating server",
    "Waiting for server to deploy",
]


class FakeDigitalOcean:
    """The parts of the API a launch uses. Names are unique, as on the real one."""

    def __init__(self):
        self.apps, self.databases = {}, {}
        self.deleted, self.count = [], 0
        self.fail = lambda method, path: None
        self.on_wait = lambda: None

    def answer(self, status, body=None):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body or {}).encode()
        return response

    def add(self, kind, key, created_at=None, **fields):
        self.count += 1
        created_at = created_at or datetime.utcnow() + timedelta(seconds=1)
        item = dict(fields, id="%s-%s" % (kind, self.count),
                    created_at=created_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        getattr(self, kind)[key] = item
        return item

    def add_database(self, name, **fields):
        return self.add(
            "databases", name, name=name, status="online",
            connection={"user": "doadmin", "database": "defaultdb"}, **fields,
        )

    def add_app(self, name, **fields):
        return self.add(
            "apps", name, active_deployment={"phase": "ACTIVE"},
            default_ingress="https://%s.example.test" % name,
            spec={"name": name, "databases": [{
                "cluster_name": name.replace("mittab-", "mittab-db-", 1),
                "db_name": "defaultdb",
            }]}, **fields,
        )

    def call(self, method, url, json=None):
        path = url.split("/v2/")[1]
        failure = self.fail(method, path)
        if failure:
            return self.answer(failure)
        kind, _, identifier = path.partition("/")
        items = getattr(self, kind)
        if identifier.endswith("/reset_auth"):
            return self.answer(200)
        if identifier:
            name = next((n for n, i in items.items() if i["id"] == identifier), None)
            if name is None:
                return self.answer(404)
            if method == "DELETE":
                self.deleted.append(name)
                del items[name]
                return self.answer(204)
            if kind == "apps":
                self.on_wait()
            return self.answer(200, {kind[:-1]: items[name]})
        if method == "GET":
            return self.answer(200, {kind: list(items.values())})
        name = json["spec"]["name"] if kind == "apps" else json["name"]
        if name in items:
            return self.answer(409 if kind == "apps" else 422)
        add = self.add_app if kind == "apps" else self.add_database
        return self.answer(200, {kind[:-1]: add(name)})

    def get(self, url, **_options):
        return self.call("GET", url)

    def post(self, url, json=None, **_options):
        return self.call("POST", url, json)

    def delete(self, url, **_options):
        return self.call("DELETE", url)


class LaunchTestCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.cloud = FakeDigitalOcean()
        self.pause = lambda _seconds: None
        for item in (
            patch.multiple(digital_ocean.requests, get=self.cloud.get,
                           post=self.cloud.post, delete=self.cloud.delete),
            patch.object(digital_ocean, "sleep"),
            patch("time.sleep", side_effect=lambda seconds: self.pause(seconds)),
        ):
            item.start()
            self.addCleanup(item.stop)
        confirmation = patch("deployer.tasks.email.send_confirmation")
        self.confirmation = confirmation.start()
        self.addCleanup(confirmation.stop)
        notification = patch("deployer.tasks.email.send_notification")
        notification.start()
        self.addCleanup(notification.stop)
        self.app = self.booking("fall-open")

    def booking(self, name, **fields):
        app = App(name, "MIT-Tab/mit-tab", "master",
                  date.today() + timedelta(days=5), "tab@example.com")
        app.active = True
        for key, value in fields.items():
            setattr(app, key, value)
        db.session.add(app)
        db.session.commit()
        return app

    def deliver(self, app=None):
        """Run the task as a worker would, with its own database session."""
        app_id = (app or self.app).id
        with self.flask_app.app_context():
            tasks.deploy_tournament.run(app_id, "Synthetic12")

    def reload(self, app=None):
        db.session.commit()
        db.session.refresh(app or self.app)
        return app or self.app

    def status(self):
        """Read the row itself. Fakes run inside the task's own session."""
        return db.session.query(App.status).filter_by(id=self.app.id).scalar()

    def assert_launched_once(self):
        app = self.reload()
        self.assertEqual(app.status, "Deployed")
        self.assertTrue(app.active)
        self.assertEqual(app.temporary_url, "https://mittab-fall-open.example.test")
        self.assertIsNone(app.provisioning_until)
        self.assertEqual(list(self.cloud.apps), ["mittab-fall-open"])
        self.assertEqual(list(self.cloud.databases), ["mittab-db-fall-open"])
        self.assertEqual(self.confirmation.call_count, 1)


class SingleLaunchTest(LaunchTestCase):
    def test_second_delivery_after_success_changes_nothing(self):
        self.deliver()
        self.deliver()
        self.assertEqual(self.cloud.deleted, [])
        self.assert_launched_once()

    def test_second_delivery_during_any_step_changes_nothing(self):
        seen = []

        def deliver_again(*_args):
            status = self.status()
            if status not in seen:
                seen.append(status)
                self.deliver()

        # "Creating server" has no pause of its own. Deliver just before its call.
        self.cloud.fail = lambda method, path: (
            deliver_again() if (method, path) == ("POST", "apps") else None
        )
        self.pause = self.cloud.on_wait = deliver_again
        self.deliver()
        self.assertEqual(seen, STEPS)
        self.assertEqual(self.cloud.deleted, [])
        self.assert_launched_once()

    def test_second_delivery_between_two_attempts_changes_nothing(self):
        waits = []

        def fail_first(method, path):
            return 500 if (method, path) == ("POST", "apps") and not waits else None

        def pause(seconds):
            if self.status().startswith("An error occurred"):
                waits.append(seconds)
                self.deliver()

        self.cloud.fail, self.pause = fail_first, pause
        self.deliver()
        self.assertEqual(waits, [300])
        self.assert_launched_once()

    def test_delivery_after_a_failed_launch_starts_over(self):
        self.cloud.fail = lambda method, path: (
            500 if (method, path) == ("POST", "apps") else None
        )
        with self.assertRaises(Exception):
            self.deliver()
        # Every attempt removed the database it had created itself.
        self.assertEqual(self.cloud.deleted, ["mittab-db-fall-open"] * 5)
        self.assertEqual((self.cloud.apps, self.cloud.databases), ({}, {}))
        self.assertFalse(self.reload().active)
        self.confirmation.assert_not_called()

        self.cloud.fail = lambda method, path: None
        self.deliver()
        self.assert_launched_once()

    def test_failed_attempt_keeps_the_database_of_an_earlier_one(self):
        self.cloud.add_database("mittab-db-fall-open")
        failed = []

        def fail_first(method, path):
            if method == "GET" and path.startswith("apps/") and not failed:
                failed.append(path)
                return 500

        self.cloud.fail = fail_first
        self.deliver()
        self.assertEqual(self.cloud.deleted, ["mittab-fall-open"])
        self.assert_launched_once()

    def test_failed_attempt_removes_a_database_whose_answer_got_lost(self):
        created = []

        def lose_first(method, path):
            if (method, path) == ("POST", "databases") and not created:
                created.append(self.cloud.add_database("mittab-db-fall-open"))
                return 504

        self.cloud.fail = lose_first
        self.deliver()
        self.assertEqual(self.cloud.deleted, ["mittab-db-fall-open"])
        self.assert_launched_once()

    def test_next_attempt_finishes_what_a_failed_cleanup_left(self):
        failed = []

        def fail_first(method, path):
            if (method, path) == ("POST", "apps") and not failed:
                failed.append(method)
                return 500
            if method == "DELETE" and failed == ["POST"]:
                failed.append(method)
                return 500

        self.cloud.fail = fail_first
        self.deliver()
        self.assertEqual(failed, ["POST", "DELETE"])
        self.assertEqual(self.cloud.deleted, [])
        self.assert_launched_once()

    def test_failed_attempt_leaves_a_site_it_did_not_create(self):
        booked_before = self.app.created_at - timedelta(days=30)
        self.cloud.add_database("mittab-db-fall-open", created_at=booked_before)
        self.cloud.add_app("mittab-fall-open", created_at=booked_before)
        with self.assertRaises(Exception):
            self.deliver()
        self.assertEqual(self.cloud.deleted, [])
        # The daily cleanup deletes by name, so this booking must not reach it.
        self.assertFalse(self.reload().active)

    def test_age_of_a_site_does_not_depend_on_the_time_zone(self):
        self.addCleanup(time.tzset)
        now = datetime.utcnow()
        for zone, created_at, ours in (
            ("America/New_York", now - timedelta(hours=1), False),
            ("Asia/Tokyo", now + timedelta(seconds=2), True),
        ):
            with self.subTest(zone=zone), patch.dict(os.environ, TZ=zone):
                time.tzset()
                self.app.active = False
                self.app = self.booking("fall-open")
                self.cloud.databases, self.cloud.apps = {}, {}
                self.cloud.add_database("mittab-db-fall-open", created_at=created_at)
                if ours:
                    self.deliver()
                    self.assert_launched_once()
                else:
                    with self.assertRaises(Exception):
                        self.deliver()
                self.assertEqual(self.cloud.deleted, [])

    def test_booking_never_takes_over_a_site_of_another_active_booking(self):
        self.booking("fall-open", status="Deployed")
        self.cloud.add_database("mittab-db-fall-open")
        self.cloud.add_app("mittab-fall-open")
        with self.assertRaises(Exception):
            self.deliver()
        self.assertEqual(self.cloud.deleted, [])
        self.confirmation.assert_not_called()

    def test_failed_attempt_is_not_confused_by_a_prefixed_name(self):
        other = self.booking("mittab-fall-open")
        self.deliver()
        self.cloud.fail = lambda method, path: (
            500 if (method, path) == ("POST", "apps") else None
        )
        with self.assertRaises(Exception):
            self.deliver(other)
        self.assertNotIn("mittab-db-fall-open", self.cloud.deleted)
        self.assert_launched_once()

    def test_delivery_after_a_worker_died_finishes_the_launch(self):
        for step in STEPS:
            with self.subTest(step=step):
                self.app.active = False
                self.app = self.booking("fall-open", status=step)
                self.confirmation.reset_mock()
                self.cloud.deleted = []
                # A killed worker leaves its lease and whatever it had created.
                self.cloud.databases, self.cloud.apps = {}, {}
                self.cloud.add_database("mittab-db-fall-open")
                if step == STEPS[-1]:
                    self.cloud.add_app("mittab-fall-open")
                self.app.provisioning_until = datetime.utcnow() + timedelta(minutes=30)
                db.session.commit()

                self.deliver()
                self.assertEqual(self.reload().status, step)
                self.confirmation.assert_not_called()

                self.app.provisioning_until = datetime.utcnow() - timedelta(minutes=1)
                db.session.commit()
                self.deliver()
                self.assertEqual(self.cloud.deleted, [])
                self.assert_launched_once()

    def test_run_that_lost_its_lease_neither_deletes_nor_confirms(self):
        def taken_over():
            App.query.filter_by(id=self.app.id).update({
                "provisioning_until": datetime.utcnow() + timedelta(minutes=59),
            })
            db.session.commit()

        for fails in (False, True):
            with self.subTest(fails=fails):
                self.app.active = False
                self.app = self.booking("fall-open")
                self.cloud.databases, self.cloud.apps = {}, {}
                self.cloud.on_wait = taken_over
                if fails:
                    self.cloud.fail = lambda method, path: (
                        500 if path.startswith("apps/") and not taken_over() else None
                    )
                self.deliver()
                self.assertEqual(self.cloud.deleted, [])
                self.confirmation.assert_not_called()
                # The other run still has its lease.
                self.assertIsNotNone(self.reload().provisioning_until)

    def test_run_that_was_overtaken_leaves_the_finished_site_alone(self):
        # This run stalled for longer than its lease. Another one then finished the
        # launch and gave its own lease back, so nothing holds the booking any more.
        def finished_by_another_run():
            App.query.filter_by(id=self.app.id).update(
                {"status": "Deployed", "provisioning_until": None})
            db.session.commit()

        for fails in (False, True):
            with self.subTest(fails=fails):
                self.app.active = False
                self.app = self.booking("fall-open")
                self.cloud.databases, self.cloud.apps = {}, {}
                self.cloud.deleted = []
                self.cloud.on_wait = finished_by_another_run
                if fails:
                    self.cloud.fail = lambda method, path: (
                        500 if (method, path[:5]) == ("GET", "apps/")
                        and not finished_by_another_run() else None
                    )
                self.deliver()
                self.assertEqual(self.cloud.deleted, [])
                self.assertEqual(self.reload().status, "Deployed")
                self.confirmation.assert_not_called()

    def test_late_delivery_does_not_bring_back_a_deleted_site(self):
        self.app.active, self.app.status = False, "Deleted"
        db.session.commit()
        self.deliver()
        self.assertEqual(self.cloud.count, 0)
        self.confirmation.assert_not_called()


class DailyCleanupTest(LaunchTestCase):
    def setUp(self):
        super().setUp()
        self.app.deletion_date = date.today() - timedelta(days=2)
        self.app.warning_email_sent = True
        db.session.commit()

    def clean_up(self):
        with self.flask_app.app_context():
            tasks.delete_apps.run()

    def test_removes_an_expired_site(self):
        self.deliver()
        self.clean_up()
        self.assertEqual(sorted(self.cloud.deleted),
                         ["mittab-db-fall-open", "mittab-fall-open"])
        self.assertEqual(self.reload().status, "Deleted")
        self.assertFalse(self.app.active)
        self.assertIsNone(self.app.provisioning_until)

    def test_leaves_a_site_that_is_being_launched(self):
        seen = []

        def clean_up(*_args):
            before = self.status()
            self.clean_up()
            self.assertEqual(self.status(), before)
            seen.append(before)

        self.pause = self.cloud.on_wait = clean_up
        self.deliver()
        self.assertEqual(seen, [STEPS[0], STEPS[2]])
        self.assertEqual(self.cloud.deleted, [])
        self.assert_launched_once()

    def test_removes_what_a_dead_worker_left(self):
        self.cloud.add_database("mittab-db-fall-open")
        self.app.status = "Creating server"
        self.app.provisioning_until = datetime.utcnow() - timedelta(minutes=1)
        db.session.commit()
        self.clean_up()
        self.assertEqual(self.cloud.deleted, ["mittab-db-fall-open"])
        self.assertEqual(self.reload().status, "Deleted")


class RedeployCommandTest(LaunchTestCase):
    def redeploy(self):
        with patch("deployer.commands.deploy_tournament.delay") as queue:
            result = CliRunner().invoke(
                redeploy_tournament, [str(self.app.id), "--password", "Synthetic12"],
                obj=None, standalone_mode=True,
            )
        return result, queue

    def test_relaunches_a_failed_or_deleted_booking(self):
        for status in ("An error occurred. Retrying up to 5 times", "Deleted"):
            with self.subTest(status=status):
                self.app.active, self.app.status = False, status
                db.session.commit()
                result, queue = self.redeploy()
                self.assertEqual(result.exit_code, 0, result.output)
                queue.assert_called_once_with(self.app.id, "Synthetic12")
                self.assertEqual(self.reload().status, "Initializing")

    def test_refuses_while_a_launch_may_be_running(self):
        self.app.provisioning_until = datetime.utcnow() + timedelta(minutes=30)
        db.session.commit()
        result, queue = self.redeploy()
        self.assertIn("may still be launching", result.output)
        queue.assert_not_called()

    def test_refuses_while_the_old_site_exists(self):
        self.deliver()
        result, queue = self.redeploy()
        self.assertIn("--type app fall-open", result.output)
        queue.assert_not_called()
        self.assertEqual(self.reload().status, "Deployed")
        self.cloud.apps = {}
        result, queue = self.redeploy()
        self.assertIn("delete-digitalocean-resource mittab-db-fall-open", result.output)
        queue.assert_not_called()
