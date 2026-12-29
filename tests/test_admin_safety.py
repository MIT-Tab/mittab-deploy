from datetime import date, timedelta
from unittest.mock import patch

from test_public import AppTestCase, _app
from deployer.extensions import db
from deployer.tasks import delete_apps


class DeleteResourceCommandTest(AppTestCase):

    def test_app_deletion_requires_explicit_database_flag(self):
        runner = self.flask_app.test_cli_runner()
        with patch("deployer.commands.digital_ocean.get_app"), \
                patch("deployer.commands.digital_ocean.delete_app") as delete_app:
            refused = runner.invoke(
                args=["delete-digitalocean-resource", "--type", "app", "mittab-fall-open"]
            )
            delete_app.assert_not_called()
            deleted = runner.invoke(args=[
                "delete-digitalocean-resource", "--type", "app", "--delete-database",
                "mittab-fall-open",
            ])

        self.assertNotEqual(refused.exit_code, 0)
        self.assertIn("mittab-db-fall-open", refused.output)
        self.assertIn("--delete-database", refused.output)
        self.assertEqual(deleted.exit_code, 0, deleted.output)
        delete_app.assert_called_once_with("mittab-fall-open")
        self.assertIn("and its database mittab-db-fall-open", deleted.output)


class DailyCleanupTest(AppTestCase):

    def test_failing_warning_email_does_not_stop_other_tournaments(self):
        today = date.today()
        broken = _app("broken-mail")
        broken.deletion_date = today + timedelta(days=2)
        warned = _app("warned")
        warned.deletion_date = today + timedelta(days=1)
        expired = _app("expired")
        expired.deletion_date = today - timedelta(days=1)
        expired.warning_email_sent = True
        db.session.add_all([broken, warned, expired])
        db.session.commit()

        def send_warning(app):
            if app.name == "broken-mail":
                raise OSError("recipient refused")

        with patch("deployer.tasks.email.send_warning", side_effect=send_warning), \
                patch("deployer.models.delete_app") as delete_app:
            delete_apps.run()

        for app in (broken, warned, expired):
            db.session.refresh(app)
        self.assertFalse(broken.warning_email_sent)
        self.assertTrue(broken.active)
        self.assertTrue(warned.warning_email_sent)
        self.assertFalse(expired.active)
        self.assertEqual(expired.status, "Deleted")
        delete_app.assert_called_once_with("expired")


class ExtendPageTest(AppTestCase):

    def test_unknown_tournament_returns_404(self):
        client = self.flask_app.test_client()
        self.assertEqual(client.get("/tournaments/999/extend").status_code, 404)
        self.assertEqual(client.get("/tournaments/abc/extend").status_code, 404)
