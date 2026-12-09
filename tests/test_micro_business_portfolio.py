"""Tests for AMOS micro-business portfolio commands, OAuth tenant switching, and inbox sync."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import company_brain
import oauth


class MicroBusinessPortfolioTest(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self._env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)})
        self._env.start()
        self.profile = {
            "issuer": "https://platform.custom.amoslabs.com",
            "url": "https://platform.custom.amoslabs.com/mcp",
            "token_env": "AMOS_TEST_ACCESS_TOKEN_UNUSED",
        }
        oauth.store(
            "amos",
            {
                "access_token": "amos_at_initial",
                "refresh_token": "amos_rt_keep",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
            "client-abc",
        )

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def test_providers_json_includes_micro_business_write_scopes(self):
        cfg = json.loads((Path(__file__).resolve().parent.parent / "providers.json").read_text())
        scopes = set(cfg["mcp"]["amos"]["scopes"])
        for required in (
            "app:read",
            "data:read",
            "data:write",
            "receipts:read",
            "sites:read",
            "sites:write",
            "merchant:read",
            "merchant:write",
            "domains:read",
            "domains:write",
            "marketing:read",
            "marketing:write",
            "email:read",
            "email:manage",
        ):
            self.assertIn(required, scopes)
        self.assertNotIn("email:write", scopes)

    def test_switch_tenant_rotates_token_and_preserves_client_id_and_refresh_token(self):
        fake_switched = {
            "access_token": "amos_at_biz2",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        with patch.object(oauth, "oauth_request", return_value=(fake_switched, {})) as req:
            result = oauth.switch_tenant("amos", self.profile, "tenant-biz-2")

        self.assertEqual(result["access_token"], "amos_at_biz2")
        req.assert_called_once_with(
            "switch tenant",
            "https://platform.custom.amoslabs.com/oauth/switch-tenant",
            {"tenant_id": "tenant-biz-2"},
            {"Authorization": "Bearer amos_at_initial"},
        )
        stored = json.loads(oauth.token_file("amos").read_text())
        self.assertEqual(stored["client_id"], "client-abc")
        self.assertEqual(stored["token"]["access_token"], "amos_at_biz2")
        self.assertEqual(stored["token"]["refresh_token"], "amos_rt_keep")

    def test_create_tenant_posts_and_switches_active_oauth_token(self):
        created_resp = {
            "tenant_id": "tenant-new-99",
            "tenant_slug": "acme-widgets",
            "access_token": "jwt_ignored_for_oauth",
        }
        switched_resp = {
            "access_token": "amos_at_new_99",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        with patch.object(
            oauth,
            "oauth_request",
            side_effect=[(created_resp, {}), (switched_resp, {})],
        ) as req:
            out = oauth.create_tenant("amos", self.profile, "Acme Widgets", slug="acme-widgets", switch=True)

        self.assertEqual(out["tenant_id"], "tenant-new-99")
        self.assertEqual(req.call_count, 2)
        self.assertEqual(req.call_args_list[0].args[1], "https://platform.custom.amoslabs.com/api/v1/auth/tenants")
        self.assertEqual(
            req.call_args_list[0].args[2],
            {"organization_name": "Acme Widgets", "slug": "acme-widgets"},
        )
        self.assertEqual(req.call_args_list[1].args[1], "https://platform.custom.amoslabs.com/oauth/switch-tenant")
        self.assertEqual(req.call_args_list[1].args[2], {"tenant_id": "tenant-new-99"})
        stored = json.loads(oauth.token_file("amos").read_text())
        self.assertEqual(stored["token"]["access_token"], "amos_at_new_99")

    def test_portfolio_inbox_sync_and_formatting_deduplicates_approvals(self):
        portfolio = {
            "total_businesses": 2,
            "total_pending_approvals": 1,
            "total_revenue_30d_cents": 12900,
            "businesses": [
                {
                    "tenant_id": "t-1",
                    "tenant_name": "Alpha Studio",
                    "slug": "alpha-studio",
                    "role": "owner",
                    "pending_approvals_count": 1,
                    "pending_approvals": [
                        {"id": "op-1", "verb": "publish_site", "requested_at": "2026-12-09T01:00:00Z"}
                    ],
                    "revenue_30d_cents": 9900,
                    "conversions_30d": 3,
                    "published_sites_count": 1,
                },
                {
                    "tenant_id": "t-2",
                    "tenant_name": "Beta Micro",
                    "slug": "beta-micro",
                    "role": "owner",
                    "pending_approvals_count": 0,
                    "pending_approvals": [],
                    "revenue_30d_cents": 3000,
                    "conversions_30d": 1,
                    "published_sites_count": 2,
                },
            ],
        }
        with patch.object(oauth, "oauth_request", return_value=(portfolio, {})) as req:
            fetched = oauth.portfolio_inbox("amos", self.profile)
        req.assert_called_once_with(
            "portfolio inbox",
            "https://platform.custom.amoslabs.com/api/v1/auth/portfolio/inbox",
            None,
            {"Authorization": "Bearer amos_at_initial"},
        )

        brain = company_brain.CompanyBrain(self.root / "brain.sqlite3")
        self.assertEqual(brain.sync_portfolio_inbox(fetched), 1)
        # Re-syncing the same pending operation deduplicates cleanly.
        self.assertEqual(brain.sync_portfolio_inbox(fetched), 0)

        items = brain.list_inbox(status="open")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["priority"], "urgent")
        self.assertIn("Alpha Studio", items[0]["title"])
        self.assertIn("publish_site", items[0]["title"])

        summary = company_brain.format_portfolio_summary(fetched)
        self.assertIn("2 businesses", summary)
        self.assertIn("$129.00 30d", summary)
        self.assertIn("Alpha Studio", summary)
        self.assertIn("Beta Micro", summary)


if __name__ == "__main__":
    unittest.main()
