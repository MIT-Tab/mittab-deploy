from datetime import datetime, timedelta
import os

from deployer.extensions import db
from deployer.clients.digital_ocean import *


class AppBusyError(RuntimeError):
    """Another launch or cleanup of the same booking is running."""


class App(db.Model):
    __tablename__ = 'apps'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)
    status = db.Column(db.String, nullable=True)
    temporary_url = db.Column(db.String(512), nullable=True)
    active = db.Column(db.Boolean, default=False)
    confirmed = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, nullable=False)
    repo_slug = db.Column(db.String, nullable=True)
    branch = db.Column(db.String, nullable=True)
    deletion_date = db.Column(db.Date, nullable=False)
    email = db.Column(db.String, nullable=False)
    warning_email_sent = db.Column(db.Boolean, default=False)
    # NULL means legacy/dedicated. Migration never reassigns existing resources.
    database_mode = db.Column(db.String(16), nullable=True)
    shared_cluster_id = db.Column(db.String(36), nullable=True)
    shared_tenant = db.Column(db.String(26), nullable=True, unique=True)
    cloud_app_id = db.Column(db.String(36), nullable=True)
    tournament_start_date = db.Column(db.Date, nullable=True)
    pricing_version = db.Column(db.String(32), nullable=True)
    amount_paid_cents = db.Column(db.Integer, nullable=True)
    checkout_key = db.Column(db.String(32), nullable=True, unique=True)
    stripe_charge_id = db.Column(db.String(64), nullable=True)
    parent_id = db.Column(db.Integer, db.ForeignKey('apps.id'), nullable=True)
    provisioning_until = db.Column(db.DateTime, nullable=True)
    # The lease this process wrote, which tells its own lease from another one's.
    _lease = None

    def __init__(self, name, repo_slug, branch, deletion_date, email):
        self.name = name.lower()
        self.created_at = datetime.now()
        self.repo_slug = repo_slug
        self.branch = branch
        self.deletion_date = deletion_date
        self.email = email
        self.status = 'Initializing'

    @property
    def url(self):
        domain = os.environ.get("NU_TAB_DOMAIN", "nu-tab.com")
        return f"https://{self.name}.{domain}"

    @property
    def is_test(self):
        return self.name.endswith('-test')

    def is_ready(self):
        try:
            app = get_app(self.name)
        except ValueError:
            return False

        return app.get('active_deployment', {}).get('phase') == 'ACTIVE'

    def set_status(self, status):
        self.status = status
        db.session.add(self)
        return db.session.commit()

    def hold(self, minutes, *conditions):
        """Take the lease on this booking, or renew the one this process has.

        A single UPDATE decides, so only one of two workers can get it. Returns
        False if another one has it or a condition no longer applies.
        """
        db.session.rollback()  # a failed commit would block every later query
        now = datetime.utcnow().replace(microsecond=0)  # as MySQL stores it
        until = now + timedelta(minutes=minutes)
        held = App.query.filter(
            App.id == self.id,
            db.or_(App.provisioning_until.is_(None), App.provisioning_until < now,
                   App.provisioning_until == self._lease),
            *conditions,
        ).update({'provisioning_until': until}, synchronize_session=False)
        db.session.commit()
        if held:
            self._lease = until
        return bool(held)

    def release(self):
        """Give up our own lease. Leaves another one's alone."""
        if self._lease is None:
            return
        db.session.rollback()
        App.query.filter_by(id=self.id, provisioning_until=self._lease).update(
            {'provisioning_until': None}, synchronize_session=False)
        db.session.commit()
        self._lease = None

    def deactivate(self):
        # Use the same lease as provisioning, so daily cleanup cannot drop
        # the database while a worker is still migrating/starting the app.
        if not self.hold(20):
            raise AppBusyError('Tournament provisioning/cleanup is already in progress')
        try:
            if self.database_mode == 'shared':
                from deployer.clients import shared_mysql
                shared_mysql.delete_tournament(self)
            else:
                delete_app(self.name)
            self.active = False
            db.session.commit()
        finally:
            self.release()
