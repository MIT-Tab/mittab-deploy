import time
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from celery.schedules import crontab
from tenacity import retry, stop_after_attempt, wait_fixed

from deployer.extensions import db, celery
from deployer.clients import email, digital_ocean
from deployer.models import App, AppBusyError

# Every step of a launch renews the lease, so it has to outlast the longest step
# and not the whole run. That is the wait for the server, 30 minutes by its own
# limit. A run of five attempts can take five hours, and a lease that long would
# block a relaunch for as long after a worker died.
LAUNCH_LEASE_MINUTES = 60
# The site was launched before, so another delivery of its task is a repeat.
LAUNCHED = ('Deployed', 'Deleted', 'Error while deleting')

logger = logging.getLogger(__name__)
handler = logging.StreamHandler(sys.stdout)
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)
logger.setLevel(logging.INFO)


class ServerNotReadyError(Exception):
    pass


class SetupFailedError(Exception):
    pass


class BackupFailedError(Exception):
    pass


@celery.on_after_configure.connect
def setup_periodic_tasks(sender, **kwargs):
    if os.environ.get('DEPLOYER_PROCESS') == 'celery':
        sender.add_periodic_task(
            crontab(hour=10, minute=30),
            delete_apps.s()
        )

@celery.task()
def deploy_tournament(app_id, password):
    app = App.query.get(app_id)
    if app.database_mode == 'shared' and (not app.active or app.status == 'Deployed'):
        return

    try:
        completed = deploy_app(app, password)
    finally:
        app.release()
    if completed is False:
        return
    email.send_confirmation(app, password)
    email.send_notification(app.name)


@retry(stop=stop_after_attempt(5), wait=wait_fixed(300))
def deploy_app(app, password):
    if app.database_mode == 'shared':
        return deploy_shared_app(app, password)
    # The first attempt takes the lease. It stays with this run until the end, so
    # a repeated delivery cannot step in between two attempts either.
    if not hold_launch(app):
        return False

    created_database = created_server = False
    try:
        next_step(app, 'Creating database', active=True, temporary_url=None)
        server, database = unfinished_launch(app)
        if server is None:
            if database is None:
                # Nothing had this name, so all that has it from here on is ours,
                # even if the answer to one of our requests gets lost.
                created_database = True
                database = digital_ocean.create_database(app.name)
            digital_ocean.prepare_database(database)

            time.sleep(5 * 60)

            next_step(app, 'Creating server')
            server = digital_ocean.create_app(
                app.name, password, database, app.repo_slug, app.branch)['app']
            created_server = True

        next_step(app, 'Waiting for server to deploy')
        temporary_url = digital_ocean.wait_for_app(server['id'])

        next_step(app, 'Deployed', temporary_url=temporary_url)
    except Exception as e:
        logger.error(f"Error deploying {app.name}: {e}", exc_info=True)
        if not hold_launch(app):
            return False
        app.set_status('An error occurred. Retrying up to 5 times')
        # Remove only what this attempt created. The next one picks up the rest.
        if created_database:
            digital_ocean.delete_app(f"mittab-{app.name}")
            app.active = False
            db.session.commit()
        elif created_server:
            digital_ocean.api_delete(f"apps/{server['id']}")
        raise e


def hold_launch(app):
    """Take or renew the lease, unless another run has it or finished the launch."""
    return app.hold(LAUNCH_LEASE_MINUTES, App.status.notin_(LAUNCHED))


def next_step(app, status, **fields):
    """Record a step and renew the lease, or stop a run that has lost its lease."""
    if not hold_launch(app):
        raise AppBusyError(f"Another run is launching {app.name}")
    for name, value in fields.items():
        setattr(app, name, value)
    app.set_status(status)


def unfinished_launch(app):
    """Return the server and database an earlier attempt for this booking left.

    A worker can die, or a cleanup fail, between creating and finishing them.
    Anything older than the booking, or under a name that another active booking
    has too, belongs to somebody else: fail without touching it.
    """
    try:
        server = digital_ocean.get_app(f"mittab-{app.name}")
    except digital_ocean.NoAppError:
        server = None
    database = digital_ocean.find_database(app.name)
    others = App.query.filter(
        App.name == app.name, App.id != app.id, App.active.is_(True)).count()
    # We store local time, DigitalOcean reports UTC.
    booked = app.created_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
    if others or any(item and item['created_at'] < booked for item in (server, database)):
        # Inactive, or the daily cleanup would delete the other site by its name.
        app.active = False
        db.session.commit()
        raise SetupFailedError(f"{app.name} is in use by another tournament")
    if server and not database:
        raise SetupFailedError(f"The server of {app.name} has lost its database")
    return server, database


def deploy_shared_app(app, password):
    from deployer.clients import shared_mysql
    now = datetime.utcnow()
    # A persisted lease prevents duplicate Celery deliveries from revoking a
    # tenant user's grants while another worker is starting the same app.
    acquired = App.query.filter(
        App.id == app.id, App.active.is_(True), App.status != 'Deployed',
        db.or_(App.provisioning_until.is_(None), App.provisioning_until < now),
    ).update({'provisioning_until': now + timedelta(minutes=20)}, synchronize_session=False)
    db.session.commit()
    if not acquired:
        return False
    try:
        resource = shared_mysql.find_app(app)
        if resource is None:
            app.set_status('Creating shared database')
            database = shared_mysql.ensure_database(app)
            app.set_status('Creating server')
            resource = digital_ocean.create_app(
                app.name, password, database, app.repo_slug, app.branch,
            )['app']
        app.cloud_app_id = resource['id']
        db.session.add(app)
        db.session.commit()
        shared_mysql.trust_app(app, resource)
        app.temporary_url = digital_ocean.wait_for_app(app.cloud_app_id, timeout=900)
        app.set_status('Deployed')
        return True
    except Exception:
        # An uncertain provider response is not permission to delete an app or
        # its data. Retries reconcile ownership and retain partial resources.
        app.set_status('An error occurred. Retrying up to 5 times')
        raise
    finally:
        app.provisioning_until = None
        db.session.add(app)
        db.session.commit()

@celery.task()
def delete_apps():
    apps = App.query.filter_by(active=True).all()
    current_date = datetime.now().date()
    logger.info("Checking {} apps for deletion".format(len(apps)))

    for app in apps:
        if app.deletion_date < current_date and app.warning_email_sent:
            try:
                app.deactivate()
                app.set_status('Deleted')
                logger.info("Successfully deleted {}".format(app.name))
            except AppBusyError:
                logger.info("Not deleting {}, it is being launched".format(app.name))
            except Exception as e:
                logger.error("Error deleting {}".format(app.name), exc_info=True)
                app.set_status('Error while deleting')
        elif (app.deletion_date - current_date).days <= 3 and \
                not app.warning_email_sent:
            logger.info("Sending warning email to {}".format(app.name))
            email.send_warning(app)
            app.warning_email_sent = True
            db.session.add(app)
            db.session.commit()
