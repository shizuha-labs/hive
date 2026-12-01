"""HIVE-671 P1 #2 (hive producer leg) — the outbound signed envelope EXACTLY
matches what the Admin/Connect receivers verify.

The connect + admin production-order suites prove the RECEIVER half of the
signed contract. This proves the PRODUCER half with zero mocks: the real
`_signed_service_headers` output is re-verified with the receivers' identical
HMAC algorithm (`method\npath\nts\nnonce\nsha256(raw_body)`, keyed by the shared
service token), the wire bytes match the hashed body, the nonce is unique and
retained for replay defence, tampering any signed field breaks the signature,
and a missing token fails closed. If the producer and receivers ever drift, this
red-lights before a real cross-service call can.
"""
from __future__ import annotations

import hashlib
import hmac

from django.test import SimpleTestCase, override_settings

from fleet.personal_agents import (
    PersonalAgentConnectivityError,
    _signed_service_headers,
    _OUTBOUND_NONCES,
)


TOKEN = "hive-shared-svc-token"


def _receiver_expected_sig(token, *, method, path, ts, nonce, body_sha):
    """Recompute the signature the way Admin's HiveSignedInternalPermission and
    Connect's _verify_hive_signed_envelope both do — the contract under test."""
    signing_input = "\n".join([method.upper(), path, str(ts), nonce, body_sha])
    return hmac.new(token.encode(), signing_input.encode(), hashlib.sha256).hexdigest()


@override_settings(ADMIN_INTERNAL_SERVICE_TOKEN=TOKEN)
class SignedEnvelopeProducerContractTests(SimpleTestCase):
    def setUp(self):
        _OUTBOUND_NONCES.clear()

    def test_signature_and_body_hash_verify_with_receiver_algorithm(self):
        path = "/api/internal/agent-connection/provision/"
        body = {"owner_user_id": 7, "agent_user_id": 10_600_001, "org_id": 7, "operation_id": "op-1"}
        headers, body_bytes = _signed_service_headers(method="POST", path=path, body=body)
        # Wire bytes are the compact, key-sorted JSON both receivers re-hash.
        import json
        self.assertEqual(
            body_bytes,
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        )
        # X-Hive-Body-SHA256 is sha256 of the exact wire bytes.
        self.assertEqual(hashlib.sha256(body_bytes).hexdigest(), headers["X-Hive-Body-SHA256"])
        # The signature verifies under the receivers' identical algorithm.
        expected = _receiver_expected_sig(
            TOKEN, method="POST", path=path,
            ts=headers["X-Hive-Timestamp"], nonce=headers["X-Hive-Nonce"],
            body_sha=headers["X-Hive-Body-SHA256"],
        )
        self.assertEqual(headers["X-Hive-Signature"], expected)

    def test_headers_declare_hive_service_identity(self):
        headers, _ = _signed_service_headers(method="POST", path="/x/", body={"operation_id": "o"})
        self.assertEqual(headers["X-Internal-Service"], "shizuha-hive")
        self.assertEqual(headers["X-Hive-Auth-Version"], "v1")
        self.assertEqual(headers["X-Internal-Service-Token"], TOKEN)

    def test_nonce_is_unique_and_retained_for_replay_defence(self):
        h1, _ = _signed_service_headers(method="POST", path="/x/", body={"operation_id": "o"})
        h2, _ = _signed_service_headers(method="POST", path="/x/", body={"operation_id": "o"})
        self.assertNotEqual(h1["X-Hive-Nonce"], h2["X-Hive-Nonce"])
        self.assertIn(h1["X-Hive-Nonce"], _OUTBOUND_NONCES)
        self.assertIn(h2["X-Hive-Nonce"], _OUTBOUND_NONCES)

    def test_tampering_any_signed_field_breaks_verification(self):
        path = "/api/internal/agent-connection/provision/"
        body = {"operation_id": "op-1", "agent_user_id": 5}
        headers, _ = _signed_service_headers(method="POST", path=path, body=body)
        base = dict(
            method="POST", path=path, ts=headers["X-Hive-Timestamp"],
            nonce=headers["X-Hive-Nonce"], body_sha=headers["X-Hive-Body-SHA256"],
        )
        sig = headers["X-Hive-Signature"]
        self.assertNotEqual(sig, _receiver_expected_sig(TOKEN, **{**base, "method": "DELETE"}))
        self.assertNotEqual(sig, _receiver_expected_sig(TOKEN, **{**base, "path": "/other/"}))
        self.assertNotEqual(sig, _receiver_expected_sig(TOKEN, **{**base, "nonce": "deadbeef"}))
        self.assertNotEqual(sig, _receiver_expected_sig(TOKEN, **{**base, "body_sha": "0" * 64}))
        self.assertNotEqual(sig, _receiver_expected_sig("WRONG-TOKEN", **base))

    def test_distinct_bodies_produce_distinct_body_hash_and_signature(self):
        h1, _ = _signed_service_headers(method="POST", path="/x/", body={"operation_id": "a"})
        h2, _ = _signed_service_headers(method="POST", path="/x/", body={"operation_id": "b"})
        self.assertNotEqual(h1["X-Hive-Body-SHA256"], h2["X-Hive-Body-SHA256"])
        self.assertNotEqual(h1["X-Hive-Signature"], h2["X-Hive-Signature"])

    def test_empty_body_hashes_empty_bytes(self):
        headers, body_bytes = _signed_service_headers(method="GET", path="/x/", body=None)
        self.assertEqual(body_bytes, b"")
        self.assertEqual(headers["X-Hive-Body-SHA256"], hashlib.sha256(b"").hexdigest())


DEDICATED = "hive-dedicated-signing-key"


class HiveSigningKeyCutoverTests(SimpleTestCase):
    """HIVE-671 P1 #3 — the producer signs with the DEDICATED Hive-only key only
    under the cutover flag; otherwise (and whenever the key is absent) it signs
    with the shared token exactly as before. The switch ripples to BOTH the
    HMAC signature and the X-Internal-Service-Token header, so the flag stays
    off until every verifier dual-accepts the dedicated key."""

    def setUp(self):
        _OUTBOUND_NONCES.clear()

    def _sig(self, headers, path, key):
        return _receiver_expected_sig(
            key, method="POST", path=path,
            ts=headers["X-Hive-Timestamp"], nonce=headers["X-Hive-Nonce"],
            body_sha=headers["X-Hive-Body-SHA256"],
        )

    @override_settings(ADMIN_INTERNAL_SERVICE_TOKEN=TOKEN,
                       HIVE_WORKLOAD_SIGNING_KEY=DEDICATED, HIVE_SIGNING_KEY_CUTOVER=False)
    def test_cutover_off_signs_with_shared_token_even_when_dedicated_present(self):
        path = "/x/"
        headers, _ = _signed_service_headers(method="POST", path=path, body={"operation_id": "o"})
        # No premature switch: signature + token header still use the shared token.
        self.assertEqual(headers["X-Hive-Signature"], self._sig(headers, path, TOKEN))
        self.assertNotEqual(headers["X-Hive-Signature"], self._sig(headers, path, DEDICATED))
        self.assertEqual(headers["X-Internal-Service-Token"], TOKEN)

    @override_settings(ADMIN_INTERNAL_SERVICE_TOKEN=TOKEN,
                       HIVE_WORKLOAD_SIGNING_KEY=DEDICATED, HIVE_SIGNING_KEY_CUTOVER=True)
    def test_cutover_on_with_key_signs_with_dedicated_key(self):
        path = "/x/"
        headers, _ = _signed_service_headers(method="POST", path=path, body={"operation_id": "o"})
        # Under cutover the dedicated key drives both the signature and the token header.
        self.assertEqual(headers["X-Hive-Signature"], self._sig(headers, path, DEDICATED))
        self.assertNotEqual(headers["X-Hive-Signature"], self._sig(headers, path, TOKEN))
        self.assertEqual(headers["X-Internal-Service-Token"], DEDICATED)

    @override_settings(ADMIN_INTERNAL_SERVICE_TOKEN=TOKEN,
                       HIVE_WORKLOAD_SIGNING_KEY="", HIVE_SIGNING_KEY_CUTOVER=True)
    def test_cutover_on_but_key_absent_falls_back_to_shared_token(self):
        path = "/x/"
        headers, _ = _signed_service_headers(method="POST", path=path, body={"operation_id": "o"})
        # Graceful fallback: the flag prefers the dedicated key but never breaks
        # when it is not yet provisioned.
        self.assertEqual(headers["X-Hive-Signature"], self._sig(headers, path, TOKEN))
        self.assertEqual(headers["X-Internal-Service-Token"], TOKEN)


class SignedEnvelopeFailClosedTests(SimpleTestCase):
    def setUp(self):
        _OUTBOUND_NONCES.clear()

    @override_settings(ADMIN_INTERNAL_SERVICE_TOKEN="", INTERNAL_SERVICE_TOKEN="")
    def test_missing_service_token_fails_closed(self):
        with self.assertRaises(PersonalAgentConnectivityError) as ctx:
            _signed_service_headers(method="POST", path="/x/", body={"operation_id": "o"})
        self.assertEqual(ctx.exception.code, "missing_service_token")
        self.assertEqual(ctx.exception.http_status, 503)
