import os
import logging
import sys
from time import time, sleep
from urllib.parse import urlsplit

import requests

__access_key = os.environ['DIGITALOCEAN_ACCESS_KEY_ID']
__secret_key = os.environ['DIGITALOCEAN_ACCESS_KEY_SECRET']
__token = os.environ['DIGITALOCEAN_TOKEN']

logger = logging.getLogger(__name__)
handler = logging.StreamHandler(sys.stdout)
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)
logger.setLevel(logging.INFO)


class NoDropletError(Exception):
    def __init__(self, name, *args):
        message = "No droplet found with name '{}'".format(name)
        super(NoDropletError, self).__init__(message, args)


class NoRecordError(Exception):
    def __init__(self, name, *args):
        message = "No domain record found with name '{}'".format(name)
        super(NoRecordError, self).__init__(message, args)


class NoAppError(ValueError):
    pass


def api_get(path):
    return __get(path)


def api_post(path, data):
    return __post(path, data)


def api_put(path, data):
    response = requests.put(
        "https://api.digitalocean.com/v2/" + path.lstrip("/"),
        json=data,
        timeout=30,
        headers={"Authorization": f"Bearer {__token}"},
    )
    response.raise_for_status()


def api_delete(path):
    return __delete(path)


############################
# Apps
############################

def create_app(name, tab_password, database, repo_slug, branch):
    """
    Create the main App. DB must be created first.
    """
    return __post("apps",
            {"spec": __build_app_spec(name, tab_password, database, repo_slug, branch)})


def wait_for_app(app_id, timeout=1800):
    """Return the default ingress once deployed, without waiting for custom DNS."""
    for _ in range(0, timeout, 30):
        app = __get(f"apps/{app_id}")["app"]
        active = app.get("active_deployment") or {}
        if active.get("phase") == "ACTIVE" and app.get("default_ingress"):
            return app["default_ingress"]

        deployment = app.get("in_progress_deployment") or active
        if deployment.get("phase") in ("ERROR", "CANCELED"):
            raise ValueError(f"Deployment for app {app_id} failed")
        sleep(30)

    raise ValueError(f"Timed out waiting for app {app_id} to deploy")


def __build_app_spec(name, tab_password, database, repo_slug, branch):
    """
    Build the appspec object for digitalocean. Ideally we could use a yaml file on the
    branch of the deployment, but it gets a bit tricky with databases and secrets, which
    cannot be easily managed through that file.

    Reference: https://docs.digitalocean.com/products/app-platform/references/app-specification-reference/
    """
    def env_var(key, value, is_secret=False, scope="RUN_AND_BUILD_TIME"):
        return {
            "key": key,
            "value": value,
            "type": "SECRET" if is_secret else "GENERAL",
            "scope": scope,
        }

    github_config = {
        "repo": repo_slug,
        "branch": branch,
        "deploy_on_push": False,
    }

    base_config = {
        "name": f"mittab-{name}",
        "region": "nyc",
        "services": [{
            "name": "web",
            "instance_count": 1,
            "instance_size_slug": "professional-xs",
            "dockerfile_path": "Dockerfile",
            "http_port": 8000,
            "github": github_config,
            "routes": [{ "path": "/" }],
        }],
        "static_sites": [{
            "name": "django-static",
            "output_dir": "/var/www/tab/staticfiles",
            "dockerfile_path": "Dockerfile.static",
            "github": github_config,
            "routes": [{ "path": "/static" }]
        },
        {
            "name": "webpack-static",
            "output_dir": "/var/www/tab/assets/webpack_bundles",
            "dockerfile_path": "Dockerfile.static",
            "github": github_config,
            "routes": [{ "path": "/static/webpack_bundles" }]
        }
        ],
        "envs": [
            env_var("TAB_PASSWORD", tab_password, True),
            env_var("MYSQL_DATABASE", "${%s.DATABASE}" % database["name"]),
            env_var("MYSQL_PASSWORD", "${%s.PASSWORD}" % database["name"]),
            env_var("MYSQL_USER", "${%s.USERNAME}" % database["name"]),
            env_var("MYSQL_HOST", "${%s.HOSTNAME}" % database["name"]),
            env_var("MYSQL_PORT", "${%s.PORT}" % database["name"]),
            env_var("BACKUP_STORAGE", "S3"),
            env_var("BACKUP_BUCKET", "mittab-backups"),
            env_var("BACKUP_PREFIX", f"backups/{name}/{int(time())}"),
            env_var("BACKUP_S3_ENDPOINT", "https://nyc3.digitaloceanspaces.com"),
            env_var("AWS_ACCESS_KEY_ID", __access_key, True),
            env_var("AWS_SECRET_ACCESS_KEY", __secret_key, True),
            env_var("AWS_DEFAULT_REGION", "nyc3"),
            env_var("SENTRY_DSN", os.environ.get("MITTAB_SENTRY_DSN", ""), True),
            env_var("TOURNAMENT_NAME", name),
            env_var("DISCORD_BOT_TOKEN", os.environ.get("DISCORD_BOT_TOKEN", ""), True),
            env_var("MITTAB_ENV", "test-deployment" if name.endswith("-test") else "production"),
        ],
        "databases": [{
            "name": database["name"],
            "production": True,
            "engine": "MYSQL",
            "db_name": database["connection"]["database"],
            "db_user": database["connection"]["user"],
            "cluster_name": database["name"],
        }],
        "domains": []
    }

    assistant_account = os.environ.get("MITTAB_ASSISTANT_ACCOUNT_ID")
    assistant_token = os.environ.get("MITTAB_ASSISTANT_API_TOKEN")
    if repo_slug.lower() == "mit-tab/mit-tab" and assistant_account and assistant_token:
        assistant_enabled = os.environ.get("MITTAB_ASSISTANT_ENABLED") == "1"
        base_config["services"][0]["envs"] = [
            env_var("MITTAB_ASSISTANT_ENABLED", "1" if assistant_enabled else "0", scope="RUN_TIME"),
            env_var("MITTAB_ASSISTANT_ACCOUNT_ID", assistant_account, scope="RUN_TIME"),
            env_var("MITTAB_ASSISTANT_API_TOKEN", assistant_token, True, scope="RUN_TIME"),
            env_var("MITTAB_SOURCE_REVISION", "${_self.COMMIT_HASH}", scope="RUN_TIME"),
        ]

    board_password = os.environ.get("BOARD_PASSWORD")
    if board_password:
        base_config["envs"].append(env_var("BOARD_PASSWORD", board_password, True))
    else:
        logger.warning("BOARD_PASSWORD is not set; tournament deployment will not include BOARD_PASSWORD")

    black_rod_api_base_url = os.environ.get("BLACK_ROD_API_BASE_URL")
    black_rod_private_api_token = os.environ.get("BLACK_ROD_PRIVATE_API_TOKEN")
    if black_rod_api_base_url:
        base_config["envs"].append(
            env_var("BLACK_ROD_API_BASE_URL", black_rod_api_base_url)
        )
    if black_rod_private_api_token:
        base_config["envs"].append(
            env_var("BLACK_ROD_PRIVATE_API_TOKEN", black_rod_private_api_token, True)
        )

    aws_ses_access_key_id = os.environ.get("AWS_SES_ACCESS_KEY_ID")
    aws_ses_secret_access_key = os.environ.get("AWS_SES_SECRET_ACCESS_KEY")
    if aws_ses_access_key_id and aws_ses_secret_access_key:
        base_config["envs"].extend([
            env_var("AWS_SES_ACCESS_KEY_ID", aws_ses_access_key_id, True),
            env_var("AWS_SES_SECRET_ACCESS_KEY", aws_ses_secret_access_key, True),
            env_var(
                "AWS_SES_REGION",
                os.environ.get("AWS_SES_REGION", "us-east-1"),
            ),
        ])
    else:
        logger.warning(
            "AWS SES credentials are not set; tournament deployment will not "
            "include AWS_SES_ACCESS_KEY_ID or AWS_SES_SECRET_ACCESS_KEY"
        )

    for key in (
        "AWS_SES_CONFIGURATION_SET",
        "AWS_MAILMANAGER_ADDRESS_LIST",
        "EMAIL_FROM_ADDRESS",
        "EMAIL_FROM_NAME",
        "EMAIL_REPLY_TO",
    ):
        value = os.environ.get(key)
        if value:
            base_config["envs"].append(env_var(key, value))

    if os.environ.get("NU_TAB_DOMAIN"):
        base_config["domains"].append(
            {
                "domain": f"{name}.{os.environ['NU_TAB_DOMAIN']}",
                "type": "PRIMARY",
                "zone": os.environ["NU_TAB_DOMAIN"],
                "wildcard": False,
            }
        )
    if database.get('shared'):
        from deployer.clients.shared_mysql import connection_budget
        base_config['envs'].append(env_var('MYSQL_SHARED_CLUSTER', 'true'))
        # Leave two tenant connections for backup/restore CLI processes.
        # Bound admitted HTTP work so overload queues instead of breaking SQL.
        base_config['envs'].extend([
            env_var('GUNICORN_WORKERS', '2'),
            env_var('GUNICORN_CONNECTIONS', str((connection_budget() - 2) // 2)),
        ])
    return base_config


def get_app(app_name):
    if not app_name.startswith("mittab-"):
        app_name = f"mittab-{app_name}"

    path = 'apps'
    while path:
        result = __get(path)
        for app in result['apps']:
            if app['spec']['name'] == app_name:
                return app
        next_page = result.get('links', {}).get('pages', {}).get('next')
        if next_page:
            url = urlsplit(next_page)
            if url.scheme != 'https' or url.netloc != 'api.digitalocean.com':
                raise ValueError('Unexpected application pagination URL')
            path = url.path.removeprefix('/v2/') if hasattr(url.path, 'removeprefix') else url.path[4:]
            if url.query:
                path += '?' + url.query
        else:
            path = None
    raise NoAppError(f"App {app_name} not found")



def delete_app(app_name):
    bare_name = app_name[len('mittab-'):] if app_name.startswith('mittab-') else app_name
    owned_cluster_name = 'mittab-db-' + bare_name
    try:
        app = get_app(app_name)
        bindings = app.get('spec', {}).get('databases', [])
        if len(bindings) != 1 or bindings[0].get('cluster_name') != owned_cluster_name:
            raise ValueError('Legacy cleanup cannot delete a shared or unowned database')
        if bindings[0].get('db_name', 'defaultdb') != 'defaultdb':
            raise ValueError('Legacy cleanup cannot delete a tenant database')
        # Check a configured protected ID before deleting even the app.
        for database in __get('databases')['databases']:
            if (database['name'] == owned_cluster_name and
                    database['id'] == os.environ.get('SHARED_MYSQL_CLUSTER_ID')):
                raise ValueError('Legacy cleanup cannot remove an app bound to the shared cluster')
        __delete(f"apps/{app['id']}")
        delete_database(owned_cluster_name)
    except NoAppError:
        logger.info(f"App {app_name} doesnt exist, no need to delete")
        try:
            delete_database(owned_cluster_name)
        except ValueError:
            logger.info(f"DB {f'mittab-db-{app_name}'} doesnt exist, no need to delete")


############################
# Databases
############################

def create_database(name, timeout=600):
    data = __post("databases",
            {
                "name": f"mittab-db-{name}",
                "engine": "mysql",
                "version": "8.4",
                "size": "db-s-1vcpu-1gb",
                "region": "nyc3",
                "num_nodes": 1,
            })["database"]


    seconds_elapsed = 0
    while seconds_elapsed < timeout:
        if is_database_ready(data["id"]):
            break
        seconds_elapsed += 30
        sleep(30)

    if not is_database_ready(data["id"]):
        raise ValueError('Timeout exceeded')

    # necessary for python's mysql client
    path = f"databases/{data['id']}/users/{data['connection']['user']}/reset_auth"
    __post(path, {"mysql_settings": {"auth_plugin": "mysql_native_password"}})
    logger.info(f"sleeping after setting auth plugin for {data['id']}")

    seconds_elapsed = 0
    while seconds_elapsed < timeout:
        if is_database_ready(data["id"]):
            break
        seconds_elapsed += 30
        sleep(30)

    if not is_database_ready(data["id"]):
        raise ValueError('Timeout exceeded')

    return data


def delete_database(name):
    if not name.startswith('mittab-db-'):
        raise ValueError('Only an owned per-tournament cluster can be destroyed')
    for db in __get("databases")["databases"]:
        if db["name"] != name:
            continue
        if db['id'] == os.environ.get('SHARED_MYSQL_CLUSTER_ID'):
            raise ValueError('Refusing to destroy the shared MySQL cluster')
        __delete(f"databases/{db['id']}")
        return
    raise ValueError(f"DB {name} not found")


def is_database_ready(db_id):
    status = __get(f"databases/{db_id}")["database"]["status"]
    if status != "online":
        logger.info(f"Got non-online status: {status} for {db_id}")
        return False
    return True


def check_room(names, waiting=0):
    """Raise unless each of these tournaments can get a server and a database."""
    for name in names:
        try:
            get_app(f"mittab-{name}")
        except NoAppError:
            continue
        raise ValueError(f"App mittab-{name} already exists")

    databases = [db["name"] for db in __get("databases")["databases"]]
    for name in names:
        if f"mittab-db-{name}" in databases:
            raise ValueError(f"DB mittab-db-{name} already exists")

    limit = database_limit()
    needed = len(databases) + waiting + len(names)
    if limit is not None and needed > limit:
        raise ValueError(f"{needed} database clusters needed, {limit} allowed")


def database_limit():
    """How many clusters the account may have. None if that cannot be read.

    It needs a token with the limits:read scope. Bookings must work without it.
    """
    try:
        limits = __get("account/resource_limits?resources=dbaas_cluster_count")
        for item in limits["resource_limits"]:
            if item["resource"] == "dbaas_cluster_count" and int(item["limit"]) > 0:
                return int(item["limit"])
    except Exception:
        logger.warning("Could not read the database cluster limit, booking without it")
    return None


def __post(path, data):
    if not path.startswith("/"):
        path = f"/{path}"

    resp = requests.post(f"https://api.digitalocean.com/v2{path}",
            json=data,
            timeout=30,
            headers={"Authorization": f"Bearer {__token}"})
    try:
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"Error posting {path}: {e}", exc_info=True)
        if path != "/apps":
            logger.info(resp.json())
        raise e


def __delete(path):
    if not path.startswith("/"):
        path = f"/{path}"

    resp = requests.delete(f"https://api.digitalocean.com/v2{path}",
            timeout=30,
            headers={"Authorization": f"Bearer {__token}"})
    try:
        resp.raise_for_status()
        return
    except Exception as e:
        logger.error(f"Error deleting {path}: {e}", exc_info=True)
        logger.debug(resp.json())
        raise e


def __get(path):
    if not path.startswith("/"):
        path = f"/{path}"

    resp = requests.get(f"https://api.digitalocean.com/v2{path}",
            timeout=30,
            headers={"Authorization": f"Bearer {__token}"})
    try:
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"Error getting {path}: {e}", exc_info=True)
        logger.debug(resp.json())
        raise e
