from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import os

from test_public import AppConfig
from deployer import create_app
from deployer.clients import shared_mysql, digital_ocean as cloud

CLUSTER = "b7f112b1-26f1-46d8-a0dd-cc151c6d208f"
TENANT = "nt" + "a" * 24


class OwnershipTest(TestCase):
    def setUp(self):
        self.context = create_app(AppConfig).app_context()
        self.context.push()
        self.app = SimpleNamespace(
            name="open",
            shared_cluster_id=CLUSTER,
            shared_tenant=TENANT,
            cloud_app_id="app-1",
        )
        self.cluster = {
            "id": CLUSTER,
            "name": "tournament-pool",
            "engine": "mysql",
            "status": "online",
        }

    def tearDown(self):
        self.context.pop()

    def resource(self, tenant=TENANT):
        return {
            "id": "app-1",
            "spec": {
                "databases": [
                    {
                        "cluster_name": "tournament-pool",
                        "db_name": tenant,
                        "db_user": tenant,
                    }
                ]
            },
        }

    @patch("deployer.clients.shared_mysql.untrust_app")
    @patch("deployer.clients.shared_mysql.cloud.api_delete")
    @patch("deployer.clients.shared_mysql.get_cluster")
    @patch("deployer.clients.shared_mysql.cloud.get_app")
    def test_cleanup_deletes_only_owned_app_schema_and_user(
        self, get_app, cluster, delete, untrust
    ):
        get_app.return_value = self.resource()
        cluster.return_value = self.cluster
        shared_mysql.delete_tournament(self.app)
        untrust.assert_called_once_with(self.app)
        paths = [c.args[0] for c in delete.call_args_list]
        self.assertEqual(
            paths,
            [
                "apps/app-1",
                "databases/" + CLUSTER + "/dbs/" + TENANT,
                "databases/" + CLUSTER + "/users/" + TENANT,
            ],
        )
        self.assertNotIn("databases/" + CLUSTER, paths)

    @patch("deployer.clients.shared_mysql.cloud.api_delete")
    @patch("deployer.clients.shared_mysql.get_cluster")
    @patch("deployer.clients.shared_mysql.cloud.get_app")
    def test_mismatched_app_binding_prevents_every_delete(
        self, get_app, cluster, delete
    ):
        get_app.return_value = self.resource("nt" + "b" * 24)
        cluster.return_value = self.cluster
        with self.assertRaises(ValueError):
            shared_mysql.delete_tournament(self.app)
        delete.assert_not_called()

    @patch("deployer.clients.shared_mysql.cloud.api_delete")
    def test_unsafe_names_fail_before_cloud_calls(self, delete):
        for name in ["defaultdb", "doadmin", "nt_abc", "nt%", "tenant;DROP DATABASE x"]:
            self.app.shared_tenant = name
            with self.assertRaises(ValueError):
                shared_mysql.delete_tournament(self.app)
        delete.assert_not_called()

    @patch("deployer.clients.shared_mysql.cloud.api_put")
    @patch("deployer.clients.shared_mysql.cloud.api_get")
    @patch("deployer.clients.shared_mysql.admin_connection")
    @patch("deployer.clients.shared_mysql.get_cluster")
    def test_adds_only_owned_app_and_preserves_existing_trusted_sources(
        self, get_cluster, connect, get, put
    ):
        resource = self.resource()
        resource["id"] = self.app.cloud_app_id = "afe5419c-48be-4d09-b5dd-2f62b627cdb2"
        get_cluster.return_value = self.cluster
        cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1,)
        existing = {"type": "app", "value": "another-app"}
        source = {"type": "app", "value": resource["id"]}
        path = "databases/" + CLUSTER + "/firewall"

        get.return_value = {"rules": [existing]}
        shared_mysql.trust_app(self.app, resource)
        put.assert_called_once_with(path, {"rules": [existing, source]})
        put.reset_mock()
        get.return_value = {"rules": [existing, source]}
        shared_mysql.trust_app(self.app, resource)
        put.assert_not_called()

        get.return_value = {"rules": []}
        with self.assertRaises(ValueError):
            shared_mysql.trust_app(self.app, resource)
        with self.assertRaises(ValueError):
            shared_mysql.trust_app(self.app, self.resource())
        put.assert_not_called()

    @patch("deployer.clients.shared_mysql.cloud.api_put")
    @patch("deployer.clients.shared_mysql.cloud.api_get")
    @patch("deployer.clients.shared_mysql.admin_connection")
    @patch("deployer.clients.shared_mysql.get_cluster")
    def test_untrust_removes_only_the_deleted_app_and_keeps_the_rest(
        self, get_cluster, connect, get, put
    ):
        self.app.cloud_app_id = "afe5419c-48be-4d09-b5dd-2f62b627cdb2"
        get_cluster.return_value = self.cluster
        cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1,)
        deployer_rule = {"type": "app", "value": "deployer-app"}
        source = {"type": "app", "value": self.app.cloud_app_id}
        path = "databases/" + CLUSTER + "/firewall"

        get.return_value = {"rules": [deployer_rule, source]}
        shared_mysql.untrust_app(self.app)
        put.assert_called_once_with(path, {"rules": [deployer_rule]})

        put.reset_mock()
        get.return_value = {"rules": [deployer_rule]}
        shared_mysql.untrust_app(self.app)
        get.return_value = {"rules": [source]}
        shared_mysql.untrust_app(self.app)
        put.assert_not_called()

        connect.reset_mock()
        self.app.cloud_app_id = None
        shared_mysql.untrust_app(self.app)
        connect.assert_not_called()

    def test_grant_audit_rejects_global_privileges_roles_and_other_schemas(self):
        valid = [
            ("GRANT USAGE ON *.* TO `u`@`%`",),
            ("GRANT SELECT, INSERT ON `" + TENANT + "`.* TO `u`@`%`",),
        ]
        shared_mysql._verify_grants(valid, TENANT)
        for grant in [
            "GRANT SELECT ON *.* TO `u`@`%`",
            "GRANT `doadmin`@`%` TO `u`@`%`",
            "GRANT SELECT ON `defaultdb`.* TO `u`@`%`",
            "GRANT SELECT ON `" + TENANT + "`.* TO `u`@`%` WITH GRANT OPTION",
        ]:
            with self.assertRaises(ValueError):
                shared_mysql._verify_grants(valid + [(grant,)], TENANT)

    def test_grant_audit_accepts_only_the_own_schema_with_ansi_quotes(self):
        valid = [
            ('GRANT USAGE ON *.* TO "u"@"%"',),
            (f'GRANT SELECT, INSERT ON "{TENANT}".* TO "u"@"%"',),
        ]
        shared_mysql._verify_grants(valid, TENANT)
        for grant in [
            'GRANT SELECT ON "defaultdb".* TO "u"@"%"',
            f'GRANT SELECT ON "{TENANT}%".* TO "u"@"%"',
            f'GRANT SELECT ON "{TENANT}".* TO "u"@"%" WITH GRANT OPTION',
        ]:
            with self.subTest(grant=grant), self.assertRaises(ValueError):
                shared_mysql._verify_grants(valid + [(grant,)], TENANT)

    def test_restrict_user_retries_without_revoking_an_exact_schema_grant(self):
        scoped_grants = [
            ('GRANT USAGE ON *.* TO "u"@"%"',),
            (f'GRANT {shared_mysql.PRIVILEGES} ON "{TENANT}".* TO "u"@"%"',),
        ]
        for previous_grants in [scoped_grants, [("GRANT SELECT ON *.* TO u@%",)]]:
            with self.subTest(previous_grants=previous_grants):
                cursor = Mock()
                cursor.fetchall.side_effect = [[], previous_grants, scoped_grants]
                shared_mysql.restrict_user(cursor, TENANT)
                statements = [call.args[0] for call in cursor.execute.call_args_list]
                self.assertEqual(
                    any(sql.startswith("REVOKE ALL ") for sql in statements),
                    previous_grants != scoped_grants,
                )
                self.assertIn(
                    "ALTER USER %s@%s REQUIRE SSL WITH MAX_USER_CONNECTIONS %s",
                    statements,
                )

    @patch(
        "deployer.clients.shared_mysql.cloud.api_get",
        return_value={
            "ca": {
                "certificate": "-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----"
            }
        },
    )
    @patch("deployer.clients.shared_mysql.mysql.connector.connect")
    def test_admin_connection_verifies_tls_and_removes_temporary_ca(
        self, connect, _get
    ):
        cluster = {
            "id": CLUSTER,
            "connection": {
                "host": "db.example.test",
                "port": 25060,
                "user": "doadmin",
                "password": "synthetic-admin-only",
            },
        }
        with shared_mysql.admin_connection(cluster):
            options = connect.call_args.kwargs
            self.assertTrue(options["ssl_verify_cert"])
            self.assertTrue(options["ssl_verify_identity"])
            self.assertTrue(os.path.exists(options["ssl_ca"]))
        self.assertFalse(os.path.exists(options["ssl_ca"]))
        connect.return_value.close.assert_called_once()

    @patch("deployer.clients.digital_ocean.__delete")
    @patch("deployer.clients.digital_ocean.get_app")
    def test_legacy_cleanup_cannot_delete_a_shared_bound_app(self, get_app, delete):
        get_app.return_value = self.resource()
        with self.assertRaises(ValueError):
            cloud.delete_app("open")
        delete.assert_not_called()

    @patch("deployer.clients.digital_ocean.__delete")
    @patch("deployer.clients.digital_ocean.__get")
    @patch("deployer.clients.digital_ocean.get_app")
    def test_legacy_cleanup_protects_pool_id_even_if_pool_has_legacy_style_name(
        self, get_app, get, delete
    ):
        get_app.return_value = {
            "id": "legacy-app",
            "spec": {
                "databases": [
                    {"cluster_name": "mittab-db-open", "db_name": "defaultdb"}
                ]
            },
        }
        get.return_value = {"databases": [{"name": "mittab-db-open", "id": CLUSTER}]}
        with patch.dict("os.environ", {"SHARED_MYSQL_CLUSTER_ID": CLUSTER}):
            with self.assertRaises(ValueError):
                cloud.delete_app("open")
        delete.assert_not_called()
