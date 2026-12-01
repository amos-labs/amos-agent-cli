"""Real loopback callbacks with a fake issuer; no browser/account/token changes."""
import contextlib
import io
import threading
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import oauth


class PhoneReviewLoginTests(unittest.TestCase):
    def login(self, name, *, declined=False, wrong_state=False):
        responses, failures, threads = [], [], []
        profile = {"scopes": ["coding_jobs:read", "coding_jobs:write"],
                   "url": "https://issuer.example/mcp"}
        metadata = {"registration_endpoint": "https://issuer.example/register",
                    "authorization_endpoint": "https://issuer.example/authorize"}
        token = {"access_token": "PRIVATE_ACCESS_TOKEN", "refresh_token": "PRIVATE_REFRESH_TOKEN"}

        def open_browser(url):
            parameters = parse_qs(urlsplit(url).query)

            def callback():
                try:
                    redirect = parameters["redirect_uri"][0]
                    if wrong_state:
                        invalid = redirect + "?" + urlencode({"state": "wrong-state", "code": "PRIVATE_CODE"})
                        try:
                            urlopen(invalid, timeout=3)
                        except HTTPError as error:
                            responses.append((error.code, error.read().decode()))
                        else:
                            failures.append("An incorrect callback state was accepted")
                    query = {"state": parameters["state"][0]}
                    query.update({"error": "access_denied", "error_description": "PRIVATE_PROVIDER_DETAIL"}
                                 if declined else {"code": "PRIVATE_CODE"})
                    with urlopen(redirect + "?" + urlencode(query), timeout=3) as response:
                        responses.append((response.status, response.read().decode()))
                except Exception as error:
                    failures.append(type(error).__name__)

            thread = threading.Thread(target=callback, daemon=True)
            threads.append(thread)
            thread.start()
            return True

        # At most two real HTTP requests; a failed callback fixture cannot leave
        # the test waiting for the production three-minute sign-in deadline.
        clock = iter([0, 1, 2, 181])
        with (patch.object(oauth, "issuer_metadata", return_value=metadata),
              patch.object(oauth, "oauth_request", return_value=({"client_id": "test-client"}, {})) as registration,
              patch.object(oauth, "exchange", return_value=token) as exchange,
              patch.object(oauth, "store") as store,
              patch.object(oauth.webbrowser, "open", side_effect=open_browser),
              patch.object(oauth, "time", types.SimpleNamespace(monotonic=lambda: next(clock))),
              contextlib.redirect_stdout(io.StringIO()) as stdout,
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            try:
                if declined:
                    with self.assertRaisesRegex(ValueError, "declined or timed out"):
                        oauth.login(name, profile)
                else:
                    oauth.login(name, profile)
            finally:
                for thread in threads:
                    thread.join(timeout=4)
            self.assertFalse(failures, failures)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            if declined:
                exchange.assert_not_called()
                store.assert_not_called()
            else:
                store.assert_called_once_with(name, token, "test-client")
                self.assertEqual(exchange.call_args.args[1]["code"], "PRIVATE_CODE")
            visible = stdout.getvalue() + stderr.getvalue() + "".join(body for _, body in responses)
            for private in ("PRIVATE_ACCESS_TOKEN", "PRIVATE_REFRESH_TOKEN", "PRIVATE_CODE", "PRIVATE_PROVIDER_DETAIL"):
                self.assertNotIn(private, visible)
            return registration.call_args.args[2], responses

    def test_phone_review_success_returns_to_amos_without_claiming_token_exchange_finished(self):
        registration, responses = self.login("amos-coding-review")
        self.assertEqual(registration["client_name"], "AMOS Phone Review")
        self.assertEqual(responses, [(200, "Authorization received. Return to AMOS to finish connecting phone review.")])

    def test_phone_review_decline_returns_to_amos_without_storing_a_token(self):
        registration, responses = self.login("amos-coding-review", declined=True)
        self.assertEqual(registration["client_name"], "AMOS Phone Review")
        self.assertEqual(responses, [(200, "Sign-in was not completed. Return to AMOS to try phone-review setup again.")])

    def test_other_profiles_keep_their_existing_name_and_callback_response(self):
        for declined in (False, True):
            with self.subTest(declined=declined):
                registration, responses = self.login("amos", declined=declined)
                self.assertEqual(registration["client_name"], "Local coding harness")
                self.assertEqual(responses, [(200, "Authorization response received. Return to your terminal.")])

    def test_invalid_state_is_rejected_before_the_valid_phone_review_callback(self):
        _, responses = self.login("amos-coding-review", wrong_state=True)
        self.assertEqual([status for status, _ in responses], [400, 200])
        self.assertIn("Return to AMOS", responses[-1][1])


if __name__ == "__main__":
    unittest.main()
