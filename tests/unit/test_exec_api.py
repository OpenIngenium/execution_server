"""Tests for the ``exec_api`` authorization decorator and the HTTP handlers.

The real Tornado handler classes run in Tornado's test server. The state manager
(normally Redis) and the worker pool (normally subprocesses) are replaced with
in-memory fakes, and RS256 keys are generated in-process, so no real I/O occurs.
"""

import asyncio
import json
import time

import jwt
import pytest
import tornado.web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from tornado.testing import AsyncHTTPTestCase

import execution_server as es
from ingenium_embedded import ingenium_library


def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


PRIVATE_PEM, PUBLIC_PEM = _keypair()
VENUE_PRIVATE_PEM, _ = _keypair()
OTHER_PRIVATE_PEM, _ = _keypair()


def token(private_pem=PRIVATE_PEM, **claims):
    now = int(time.time())
    payload = {"username": "tc", "iat": now, "exp": now + 600}
    payload.update(claims)
    return jwt.encode(payload, private_pem, algorithm="RS256")


def obj(scope, group=""):
    return {"scope": scope, "venue_group_id": group}


TC_G1 = token(scopes=[obj("basic"), obj("execute:wsts", "G1")])
TC_G2 = token(scopes=[obj("basic"), obj("execute:wsts", "G2")])
# The seeded Admin role: execute scopes without a venue group
ADMIN = token(username="admin", scopes=[obj("admin"), obj("basic"), obj("execute:wsts")])
SCRIPT = token(username="script", scopes=["basic", "execute:wsts", "admin"])
SIT_G1 = token(scopes=[obj("execute:sit", "G1")])


class FakeState:
    def __init__(self):
        self.data = {}
        self.fail = False

    def set_config_value(self, execution_id, key, value):
        self.data.setdefault(execution_id, {})[key] = value

    def get_config_value(self, execution_id, key):
        if self.fail and key not in ("venue_type",):
            raise RuntimeError("redis connection refused (redis-internal:6379)")
        return self.data.get(execution_id, {}).get(key)

    def get_variable_value(self, execution_id, name):
        return self.data.get(execution_id, {}).get("var:" + name)

    def delete_execution(self, execution_id):
        if self.fail:
            raise RuntimeError("redis connection refused (redis-internal:6379)")
        self.data.pop(execution_id, None)


class FakePool:
    def __init__(self):
        self.submitted = []
        self.halted = []

    def submit_func(self, func, step, execution_id, elem_id, user_name, run_mode):
        self.submitted.append(execution_id)
        future = asyncio.get_event_loop().create_future()
        future.set_result({"execution": {"meta_data": {"status": "PASS"}}})
        return future

    def cancel_run(self, execution_id):
        self.halted.append(execution_id)
        return False, None

    def switch_execution(self, execution_id, target_execution_id):
        pass


class ExecApiTestCase(AsyncHTTPTestCase):
    def setUp(self):
        self._saved = (es.public_pem, es.exec_venue_private_pem, ingenium_library.get_current_step_cache)
        es.public_pem = PUBLIC_PEM
        es.exec_venue_private_pem = VENUE_PRIVATE_PEM
        ingenium_library.get_current_step_cache = lambda execution_id: {}
        super().setUp()
        state = self._app.state_manager
        # As registered by core
        state.data["ex-wsts"] = {"venue_type": "WSTS", "answer": "42"}
        state.data["ex-atlo"] = {"venue_type": "ATLO", "answer": "42"}

    def tearDown(self):
        super().tearDown()
        es.public_pem, es.exec_venue_private_pem, ingenium_library.get_current_step_cache = self._saved

    def get_app(self):
        app = tornado.web.Application([
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)", es.ExecutionHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/run", es.RunHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/config_value", es.ConfigHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/variable_value", es.VariableHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/copy_state", es.CopyStateHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/switch", es.SwitchHandler),
            (r"/api/v4/executions/([0-9a-zA-Z\-]+)/halt", es.HaltHandler),
            (r"/api/v4/logging", es.LoggingHandler),
            (r"/api/v4/health", es.HealthHandler),
        ])
        app.state_manager = FakeState()
        app.worker_pool = FakePool()
        return app

    def call(self, method, path, tok=None, body=None):
        headers = {"Authorization": f"Bearer {tok}"} if tok else {}
        if method in ("POST", "PUT"):
            body = json.dumps(body or {})
        response = self.fetch("/api/v4" + path, method=method, headers=headers, body=body)
        text = response.body.decode("utf-8") if response.body else ""
        return response.code, (json.loads(text) if text else {}), text

    def run_on(self, execution_id, tok):
        return self.call("POST", f"/executions/{execution_id}/run", tok)


class TestRun(ExecApiTestCase):
    def test_execute_scope_runs(self):
        code, _, _ = self.run_on("ex-wsts", TC_G1)
        assert code == 200
        assert self._app.worker_pool.submitted == ["ex-wsts"]


class TestHalt(ExecApiTestCase):
    def test_test_conductor_reaches_halt(self):
        code, _, _ = self.call("POST", "/executions/ex-wsts/halt", TC_G1)
        assert code == 404  # the fake pool has no running step, as for a closed execution
        assert self._app.worker_pool.halted == ["ex-wsts"]

    def test_halt_error_reply_is_generic(self):
        ingenium_library.get_current_step_cache = lambda execution_id: 1 / 0
        code, body, text = self.call("POST", "/executions/ex-wsts/halt", TC_G1)
        assert code == 500
        assert body["message"].startswith("Could not halt the execution.")
        assert "Traceback" not in text and "ZeroDivisionError" not in text
        assert body["reference"] in body["message"]


class TestReads(ExecApiTestCase):
    def test_config_value_and_variable_value_are_read(self):
        code, body, _ = self.call("GET", "/executions/ex-wsts/config_value?parameter_name=answer", TC_G1)
        assert (code, body) == (200, {"name": "answer", "value": 42})
        self._app.state_manager.data["ex-wsts"]["var:x"] = 7
        code, body, _ = self.call("GET", "/executions/ex-wsts/variable_value?variable_name=x", TC_G1)
        assert (code, body) == (200, {"name": "x", "value": 7})

    def test_config_value_error_reply_is_generic(self):
        self._app.state_manager.fail = True
        code, body, text = self.call("GET", "/executions/ex-wsts/config_value?parameter_name=answer", TC_G1)
        assert code == 400
        assert body["message"].startswith("Could not read the configuration value.")
        assert "redis-internal" not in text and "Traceback" not in text

    def test_variable_value_error_reply_is_generic(self):
        self._app.state_manager.get_variable_value = lambda execution_id, name: 1 / 0
        code, body, text = self.call("GET", "/executions/ex-wsts/variable_value?variable_name=x", TC_G1)
        assert code == 400
        assert body["message"].startswith("Could not read the variable value.")
        assert "Traceback" not in text


class TestTokenChecks(ExecApiTestCase):
    def test_missing_scope_is_403(self):
        code, body, _ = self.run_on("ex-wsts", token(scopes=[obj("basic")]))
        assert code == 403
        assert body["message"] == "JWT scope requirement was not met."

    def test_token_without_scopes_claim_is_403_not_a_traceback(self):
        code, _, text = self.run_on("ex-wsts", token())
        assert code == 403
        assert "Traceback" not in text

    def test_invalid_token_is_401_with_a_generic_message(self):
        for bad in ("not.a.token", token(private_pem=OTHER_PRIVATE_PEM, scopes=[obj("execute:wsts", "G1")]),
                    token(scopes=[obj("execute:wsts", "G1")], exp=int(time.time()) - 60)):
            code, body, text = self.run_on("ex-wsts", bad)
            assert code == 401
            assert body == {"message": "Invalid or expired token"}
            assert "Traceback" not in text

    def test_missing_or_malformed_header_is_401(self):
        assert self.call("POST", "/executions/ex-wsts/run")[0] == 401
        response = self.fetch("/api/v4/executions/ex-wsts/run", method="POST", body="{}",
                              headers={"Authorization": "Basic abc"})
        assert response.code == 401

    def test_logging_stays_admin_only(self):
        assert self.call("GET", "/logging", ADMIN)[0] == 200
        assert self.call("GET", "/logging", TC_G1)[0] == 403

    def test_health_is_public(self):
        assert self.call("GET", "/health")[0] == 200


class TestServiceEndpointsUnchanged(ExecApiTestCase):
    def test_register_accepts_any_execute_scope(self):
        code, _, _ = self.call("PUT", "/executions/ex-new", TC_G1,
                               {"type": "ATLO", "name": "a9", "venue_id": "v9",
                                "ampcs_address": "http://ampcs", "sse_address": "http://sse"})
        assert code == 204
        assert self._app.state_manager.data["ex-new"]["venue_type"] == "ATLO"

    def test_register_error_reply_is_generic(self):
        self._app.state_manager.set_config_value = lambda *a: 1 / 0
        code, body, text = self.call("PUT", "/executions/ex-new", TC_G1, {"type": "WSTS"})
        assert code == 400
        assert body["message"].startswith("Could not register the execution.")
        assert body["error_type"] == "INGENIUM_SERVICE_ERROR"
        assert body["details"] == []
        assert "Traceback" not in text

    def test_unregister_and_its_error_reply(self):
        assert self.call("DELETE", "/executions/ex-wsts", TC_G2)[0] == 204
        self._app.state_manager.fail = True
        code, body, text = self.call("DELETE", "/executions/ex-atlo", TC_G2)
        assert code == 400
        assert body["message"].startswith("Could not unregister the execution.")
        assert "redis-internal" not in text

    def test_copy_state_and_switch_accept_any_execute_scope(self):
        assert self.call("POST", "/executions/ex-atlo/switch?target_execution_id=ex-wsts", TC_G2)[0] == 204
        ingenium_library_copy = ingenium_library.copy_execution_state
        ingenium_library.copy_execution_state = lambda source, target: {"copied": True}
        try:
            code, body, _ = self.call("POST", "/executions/ex-atlo/copy_state?target_execution_id=ex-wsts", TC_G2)
        finally:
            ingenium_library.copy_execution_state = ingenium_library_copy
        assert (code, body) == (200, {"copied": True})

    def test_copy_state_and_switch_error_replies_are_generic(self):
        self._app.worker_pool.switch_execution = lambda a, b: 1 / 0
        code, body, text = self.call("POST", "/executions/ex-wsts/switch?target_execution_id=x", TC_G1)
        assert code == 400 and body["message"].startswith("Could not switch the execution.")
        assert "Traceback" not in text
        ingenium_library_copy = ingenium_library.copy_execution_state
        ingenium_library.copy_execution_state = lambda source, target: 1 / 0
        try:
            code, body, text = self.call("POST", "/executions/ex-wsts/copy_state?target_execution_id=x", TC_G1)
        finally:
            ingenium_library.copy_execution_state = ingenium_library_copy
        assert code == 400 and body["message"].startswith("Could not copy the execution state.")
        assert "Traceback" not in text

    def test_logging_update_error_reply_is_generic(self):
        response = self.fetch("/api/v4/logging", method="POST", body="not json",
                              headers={"Authorization": f"Bearer {ADMIN}"})
        body = json.loads(response.body)
        assert response.code == 400
        assert body["message"].startswith("Could not update the logging configuration.")


class TestHelpers:
    def test_scope_names(self):
        assert es.scope_names([obj("basic"), "admin"]) == ["basic", "admin"]
        assert es.scope_names(None) == []
        assert es.scope_names("basic") == []
