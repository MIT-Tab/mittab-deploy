"""No payment before there is room to launch, and no failed launch in silence."""

from datetime import date, timedelta
import json
from unittest.mock import patch

import requests

from test_public import AppTestCase
from deployer import pricing, tasks
from deployer.clients import digital_ocean
from deployer.extensions import db, mail
from deployer.models import App

PASSWORD = "Synthetic12"
LIMIT = "account/resource_limits?resources=dbaas_cluster_count"


def respond(answer):
    """A number is a status, an exception is raised, the rest is the body."""
    if isinstance(answer, Exception):
        raise answer
    response = requests.Response()
    response.status_code = answer if isinstance(answer, int) else 200
    response._content = json.dumps(answer).encode()
    return response


class DedicatedCheckoutTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.flask_app.secret_key = "synthetic-checkout-secret"
        self.apps, self.databases = ["mittab-other"], ["mittab-db-other"]
        self.limit, self.broken = 10, {}
        for item in (
            patch.object(digital_ocean.requests, "get", side_effect=self.get),
            patch.object(digital_ocean.requests, "post", side_effect=AssertionError),
            patch.object(digital_ocean.requests, "delete", side_effect=AssertionError),
        ):
            item.start()
            self.addCleanup(item.stop)
        charge = patch("deployer.checkout.stripe.charge", return_value="ch_synthetic")
        self.charge = charge.start()
        self.addCleanup(charge.stop)
        queue = patch("deployer.checkout.deploy_tournament.delay")
        self.queue = queue.start()
        self.addCleanup(queue.stop)

    def get(self, url, **_options):
        path = url.split("/v2/")[1]
        return respond(self.broken[path] if path in self.broken else {
            "apps": {"apps": [{"spec": {"name": name}} for name in self.apps]},
            "databases": {"databases": [{"name": name} for name in self.databases]},
            LIMIT: {"resource_limits": [{
                "product": "dbaas", "resource": "dbaas_cluster_count",
                "limit": self.limit, "unit": "count",
            }]},
        }[path])

    def book(self, add_test=False, name="Fall-Open"):
        deletion = (pricing.today() + timedelta(days=5)).isoformat()
        client = self.flask_app.test_client()
        quote = client.get("/tournaments/quote", query_string={
            "deletion_date": deletion, "add_test": str(add_test).lower(),
        }).get_json()
        data = {
            "name": name, "password": PASSWORD, "email": "tab@example.com",
            "repo_options": "default", "deletion_date": deletion,
            "stripe_token": "tok_synthetic", "price_quote": quote["price_quote"],
        }
        if add_test:
            data["add_test"] = "y"
        return client.post("/tournaments/new", data=data)

    def assert_booked(self, sites=1, **options):
        self.charge.reset_mock()
        self.queue.reset_mock()
        response = self.book(**options)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.charge.call_count, 1)
        self.assertEqual(self.queue.call_count, sites)
        db.session.query(App).delete()
        db.session.commit()

    def assert_refused(self, **options):
        self.charge.reset_mock()
        self.queue.reset_mock()
        before = App.query.count()
        response = self.book(**options)
        self.charge.assert_not_called()
        self.queue.assert_not_called()
        self.assertEqual(App.query.count(), before)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no payment was taken", response.get_data(as_text=True))

    def test_books_when_there_is_room(self):
        self.assert_booked()
        self.assert_booked(add_test=True, sites=2)

    def test_no_payment_when_digitalocean_does_not_answer(self):
        for path in ("apps", "databases"):
            for problem in (requests.ConnectionError("down"), 401, 503):
                with self.subTest(path=path, problem=problem):
                    self.broken = {path: problem}
                    self.assert_refused()

    def test_no_payment_when_a_name_is_taken(self):
        for kind, name in (("apps", "mittab-fall-open"),
                           ("databases", "mittab-db-fall-open")):
            with self.subTest(name=name):
                getattr(self, kind).append(name)
                self.assert_refused()
                getattr(self, kind)[-1] += "-test"
                self.assert_refused(add_test=True)
                self.assert_booked()
                getattr(self, kind).pop()

    def test_a_name_with_our_prefix_is_looked_up_in_full(self):
        self.apps.append("mittab-mittab-open")
        self.assert_refused(name="mittab-open")

    def test_no_payment_when_the_database_limit_is_reached(self):
        self.limit = 1
        self.assert_refused()
        self.limit = 2
        self.assert_refused(add_test=True)
        self.assert_booked()

    def test_paid_bookings_that_wait_for_their_launch_need_room_too(self):
        for name, active, status, mode in (
            ("waiting", True, "Initializing", None),
            # These have their database already, or need none.
            ("launched", True, "Deployed", None),
            ("failed", False, "Initializing", None),
            ("shared", True, "Initializing", "shared"),
        ):
            app = App(name, "MIT-Tab/mit-tab", "master",
                      date.today() + timedelta(days=5), "other@example.com")
            app.active, app.status, app.database_mode = active, status, mode
            db.session.add(app)
        db.session.commit()
        self.limit = 2
        self.assert_refused()
        self.limit = 3
        self.assert_booked()

    def test_books_as_before_when_the_limit_cannot_be_read(self):
        for answer in (requests.Timeout("slow"), 401, 403, 404, 429, 500, {},
                       {"resource_limits": []}, {"resource_limits": [{
                           "resource": "dbaas_cluster_count", "limit": 0}]},
                       {"resource_limits": [{"resource": "dbaas_cluster_count"}]}):
            with self.subTest(answer=answer):
                self.broken = {LIMIT: answer}
                self.assert_booked()


class FailedLaunchTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.flask_app.config["MAIL_SUPPRESS_SEND"] = True
        self.failures = 5
        for item in (
            patch("time.sleep"),
            patch.multiple(digital_ocean.requests, get=self.get, post=self.post),
            patch("deployer.clients.shared_mysql.find_app",
                  side_effect=requests.HTTPError("503 Server Error")),
        ):
            item.start()
            self.addCleanup(item.stop)

    def get(self, url, **_options):
        return respond({
            "apps": {"apps": []},
            "databases": {"databases": []},
            "databases/db": {"database": {"status": "online"}},
            "apps/app": {"app": {
                "active_deployment": {"phase": "ACTIVE"},
                "default_ingress": "https://fall-open.example.test",
            }},
        }[url.split("/v2/")[1]])

    def post(self, url, **_options):
        path = url.split("/v2/")[1]
        if path == "databases" and self.failures:
            self.failures -= 1
            return respond(503)
        return respond({
            "app": {"id": "app"},
            "database": {"id": "db", "name": "mittab-db-fall-open",
                         "connection": {"user": "doadmin", "database": "defaultdb"}},
        })

    def launch(self, mode=None, **fields):
        app = App("fall-open", "MIT-Tab/mit-tab", "master",
                  date(2031, 3, 9), "tab@example.com")
        app.active, app.database_mode, app.amount_paid_cents = True, mode, 2150
        for name, value in fields.items():
            setattr(app, name, value)
        db.session.add(app)
        db.session.commit()
        with mail.record_messages() as sent:
            try:
                tasks.deploy_tournament.run(app.id, PASSWORD)
            except Exception as error:
                return app, sent, error
        return app, sent, None

    def test_tells_the_operator_and_the_organizer_once(self):
        for mode in (None, "shared"):
            with self.subTest(mode=mode):
                app, sent, error = self.launch(mode)
                self.assertEqual(len(sent), 2)
                self.assertIn("503", str(error))
                operator, organizer = sent
                self.assertEqual(operator.recipients, [operator.sender])
                self.assertEqual(organizer.recipients, ["tab@example.com"])
                for text in (operator.body, organizer.body, organizer.html):
                    self.assertIn("fall-open", text)
                    self.assertIn(str(app.id), text)
                    self.assertIn("03/09/2031", text)
                    self.assertIn("$21.50", text)
                    self.assertNotIn(PASSWORD, text)
                    self.assertNotIn("refund", text.lower())
                self.assertIn("tab@example.com", operator.body)
                self.assertIn("flask redeploy-tournament %s" % app.id, operator.body)
                # What went wrong inside is for the operator's log.
                self.assertNotIn("503", organizer.body + organizer.html)

    def test_no_amount_when_the_booking_has_none(self):
        _app, sent, _error = self.launch(amount_paid_cents=None)
        for message in sent:
            self.assertNotIn("$", message.body)

    def test_one_failed_email_does_not_stop_the_other(self):
        for broken in (0, 1):
            with self.subTest(broken=broken):
                self.failures = 5
                results = [None, None]
                results[broken] = OSError("mail is down")
                with patch.object(mail, "send", side_effect=results) as send:
                    _app, _sent, error = self.launch()
                self.assertEqual(send.call_count, 2)
                self.assertIn("503", str(error))

    def test_no_failure_email_when_a_later_attempt_works(self):
        self.failures = 4
        _app, sent, error = self.launch()
        self.assertIsNone(error)
        self.assertEqual([message.subject for message in sent], [
            "Your MIT-Tab Tournament Has Been Created!",
            "A tournament has been created",
        ])
