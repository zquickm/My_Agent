"""使用临时数据库和模拟请求验证模型参数与会话隔离。"""
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from test_subagents import Fixture, real_stream
from app import llm, models, store
from app.agents import AgentSpec
from app.main import app


class Models(Fixture, unittest.TestCase):
    def test_inheritance(self):
        parent = AgentSpec("主").resolve("deepseek-flash", "max")
        self.assertEqual(AgentSpec("子").inherit(parent).reasoning_effort, "max")
        self.assertEqual(AgentSpec("子", reasoning_effort="off").inherit(parent).reasoning_effort, "off")
        self.assertEqual(AgentSpec("子", model="deepseek-v4-pro").inherit(parent).reasoning_effort, "high")

    def test_catalog_and_requests(self):
        self.configure()
        requests = []

        async def chunks():
            delta = SimpleNamespace(content="完成", tool_calls=[], reasoning_content="内部字段")
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason="stop")])

        async def create(**kwargs):
            requests.append(kwargs)
            return chunks()

        with TestClient(app) as client, patch.object(llm, "stream_completion", real_stream), \
                patch.object(llm.client.chat.completions, "create", create):
            catalog = client.get("/api/models").json()
            self.assertEqual(catalog["default_model"], "deepseek-flash")
            self.assertNotIn("api_key", str(catalog))
            sid = client.post("/api/sessions", json={"project_id": 1}).json()["session_id"]

            def send(name, effort):
                return client.post("/api/chat", json=dict(
                    session_id=sid, content="测试", model=name, reasoning_effort=effort,
                ))

            self.assertEqual(send("invalid", "low").status_code, 422)
            self.assertEqual(send("deepseek-flash", "invalid").status_code, 422)
            self.assertEqual(send("local-1", "high").status_code, 422)
            self.assertEqual(requests, [])
            for model, effort in [("deepseek-flash", "max"), ("deepseek-v4-pro", "low"),
                                  ("deepseek-flash", "off"), ("local-1", None)]:
                response = send(model, effort)
                self.assertNotIn("内部字段", response.text)
                self.assertEqual(requests[-1]["model"], model)
                self.assertEqual(requests[-1].get("reasoning_effort"), None if effort == "off" else effort)
                self.assertNotIn("内部字段", str(requests[-1]["messages"]))
                self.assertNotIn("_context_scope", str(requests[-1]))
            self.assertEqual(requests[2]["extra_body"]["thinking"]["type"], "disabled")
            self.assertNotIn("extra_body", requests[3])
            history = client.get(f"/api/sessions/{sid}/events").json()
            starts = [e["payload"] for e in history if e["type"] == "agent_start"]
            self.assertEqual([p["reasoning_effort"] for p in starts], ["max", "low", "off", None])
            self.assertNotIn("内部字段", json.dumps(history, ensure_ascii=False))

    def test_init_does_not_rebuild_sessions(self):
        self.configure()
        with TestClient(app):
            with sqlite3.connect(store.DB_PATH) as db:
                db.execute("INSERT INTO events(session_id,seq,type,agent,payload,ts) VALUES(?,?,?,?,?,?)",
                           ("orphan", 1, "user_message", "user", "{}", 0))
            db.close()
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/sessions").json(), [])
